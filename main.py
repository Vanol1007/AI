#!/usr/bin/env python3
import pathlib
import asyncio
import json
import re
import time
import sys
import argparse
from urllib.parse import urlparse
from parsers import process_url, format_cost_rub, format_cost_usd, get_usd_to_rub_rate_sync
from caches import init_db, save_to_db, get_from_db, clear_expired, get_cache_stats
from models import ScrapeResult
from typing import Dict, Any, Optional

VALID_CONFIG_KEYS = {
    'default_source': str,
    'default_type': str,
    'save_to_file': bool,
    'use_cache': bool,
    'output_dir': str
}

def safe_filename(url: str, source: str) -> str:
    """Создание безопасного имени файла"""
    domain = urlparse(url).netloc.replace(".", "_")
    base = re.sub(r"[^a-zA-Z0-9]", "_", source or "unknown")
    return f"{base}_{domain}.json"

def get_user_input(prompt: str, default: Optional[str] = None, required: bool = False) -> str:
    """Получение ввода пользователя с подсказкой"""
    while True:
        if default:
            display_prompt = f"{prompt} [{default}]: "
        else:
            display_prompt = f"{prompt}: "
        
        value = input(display_prompt).strip()
        
        if not value and default:
            return default
        
        if not value and required:
            print("❌ Это поле обязательно!")
            continue
        
        return value

class ScraperCLI:
    def __init__(self):
        self.profiles: Dict[str, Dict[str, Any]] = {}
        self.current_profile: str = "default"
        self.output_dir: str = "./output"
        
        print("📦 Инициализация базы данных...")
        init_db()
        
        self.load_profiles()
        
        self.session_source: Optional[str] = None
        self.session_type: Optional[str] = None
        self.total_cost_usd: float = 0.0
        self.total_cost_rub: float = 0.0
        self.total_tokens: int = 0
        self.total_requests: int = 0
        self.ai_requests: int = 0
        self.total_ai_cost_rub: float = 0.0

    def load_profiles(self):
        """Загрузка профилей из БД"""
        import sqlite3
        from caches import get_conn
        
        conn = get_conn()
        try:
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='profiles'"
            )
            if cur.fetchone() is None:
                conn.execute("""
                    CREATE TABLE profiles (
                        name TEXT PRIMARY KEY,
                        data TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.commit()
            
            cur = conn.execute("SELECT name, data FROM profiles")
            for name, data in cur.fetchall():
                self.profiles[name] = json.loads(data)
        except Exception as e:
            print(f"⚠️ Ошибка загрузки профилей: {e}")
        finally:
            conn.close()

    def save_profile(self, name: str):
        """Сохранение профиля в БД"""
        import sqlite3
        from caches import get_conn
        
        conn = get_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO profiles (name, data) VALUES (?, ?)",
                (name, json.dumps(self.profiles[name]))
            )
            conn.commit()
        except Exception as e:
            print(f"❌ Ошибка сохранения профиля: {e}")
        finally:
            conn.close()

    def add_profile(self, name: str):
        """Добавление нового профиля"""
        if name in self.profiles:
            print(f"⚠️ Профиль '{name}' уже существует")
            return
        
        self.profiles[name] = {
            "default_source": "Unknown",
            "default_type": "unknown",
            "save_to_file": True,
            "use_cache": True,
            "output_dir": self.output_dir
        }
        self.save_profile(name)
        print(f"✅ Профиль '{name}' создан")

    def switch_profile(self, name: str):
        """Переключение профиля"""
        if name not in self.profiles:
            print(f"❌ Профиль '{name}' не найден")
            return False
        
        self.current_profile = name
        print(f"🔀 Переключено на профиль '{name}'")
        return True

    def show_profiles(self):
        """Показ всех профилей"""
        if not self.profiles:
            print("❌ Нет сохраненных профилей")
            return
        
        print("\n📋 Доступные профили:")
        for name, data in self.profiles.items():
            marker = "⭐" if name == self.current_profile else "  "
            print(f"{marker} {name}: {data.get('default_source', 'Unknown')} (тип: {data.get('default_type', 'unknown')})")

    def show_stats(self):
        """Показ статистики"""
        try:
            stats = get_cache_stats()
            print(f"\n📊 Статистика кэша:")
            print(f"  Всего записей: {stats['total']}")
            print(f"  Успешных: {stats['success']}")
            print(f"  Ошибок: {stats['failed']}")
            
            if stats['avg_time']:
                print(f"  Среднее время парсинга: {stats['avg_time']:.2f} сек")
            
            from caches import get_recent_cache
            recent = get_recent_cache(5)
            print("\n  Последние 5 записей:")
            for url, success, updated, error in recent:
                status = "✅" if success else "❌"
                error_str = f" - {error[:30]}..." if error else ""
                print(f"    {status} {url[:50]}... ({updated}){error_str}")
                
        except Exception as e:
            print(f"❌ Ошибка получения статистики: {e}")

    def show_total_cost(self):
        """Показать общую стоимость сессии"""
        print(f"\n💰 ОБЩАЯ СТОИМОСТЬ СЕССИИ:")
        print(f"   Всего запросов: {self.total_requests}")
        print(f"   Запросов с ИИ: {self.ai_requests}")
        print(f"   Всего токенов: {self.total_tokens}")
        print(f"   Стоимость ИИ запросов: {format_cost_rub(self.total_ai_cost_rub)}")
        print(f"   Общая стоимость: {format_cost_rub(self.total_cost_rub)} ({format_cost_usd(self.total_cost_usd)})")
        if self.total_requests > 0:
            avg_cost = self.total_cost_rub / self.total_requests
            print(f"   Средняя стоимость запроса: {format_cost_rub(avg_cost)}")
        if self.ai_requests > 0:
            avg_ai_cost = self.total_ai_cost_rub / self.ai_requests
            print(f"   Средняя стоимость ИИ запроса: {format_cost_rub(avg_ai_cost)}")

    async def scrape_url(self, url: str, source: str = None, p_type: str = None, 
                         force: bool = False, show_full: bool = False):
        """Скрапинг URL"""
        profile = self.profiles.get(self.current_profile, {})
        source = source or self.session_source or profile.get("default_source", "Unknown")
        p_type = p_type or self.session_type or profile.get("default_type", "unknown")
        
        print(f"\n{'='*60}")
        print(f"🔗 URL: {url}")
        print(f"📰 Источник: {source}")
        print(f"👤 Тип: {p_type}")
        print(f"{'='*60}")
        
        if not force and profile.get("use_cache", True):
            try:
                cached = await get_from_db(url)
                if cached:
                    print("📂 Результат из кэша")
                    if isinstance(cached, dict):
                        self.print_result(cached, show_full=show_full)
                        return cached
            except Exception as e:
                print(f"⚠️ Ошибка чтения кэша: {e}")
        
        print("⏳ Выполняется парсинг...")
        start_time = time.time()
        
        try:
            result = await process_url(url, source, p_type)
            parse_time = time.time() - start_time
            
            # Извлекаем информацию о стоимости из raw
            raw_data = result.get("raw", {})
            cost_rub = raw_data.get("cost_rub", 0.0)
            cost_usd = raw_data.get("cost_usd", 0.0)
            tokens = raw_data.get("tokens", {"input": 0, "output": 0})
            used_ai = raw_data.get("used_ai", False)
            cost_formatted = raw_data.get("cost_formatted", "0 ₽")
            cost_usd_formatted = raw_data.get("cost_usd_formatted", "$0.0000")
            model = raw_data.get("model", "gpt-4o-mini")
            usd_rate = raw_data.get("usd_rate", 90.0)
            
            self.total_requests += 1
            if used_ai:
                self.ai_requests += 1
                self.total_ai_cost_rub += cost_rub
            self.total_cost_usd += cost_usd
            self.total_cost_rub += cost_rub
            self.total_tokens += tokens.get("total", 0)
            
            if result.get("ok"):
                await save_to_db(url, result, parse_time=parse_time)
                print(f"✅ Парсинг успешно завершен (время: {parse_time:.2f} сек)")
                
                # Вывод стоимости
                if used_ai:
                    print(f"💰 Стоимость запроса: {cost_formatted} ({cost_usd_formatted})")
                    print(f"   Модель: {model}, Курс: {usd_rate:.2f} ₽/$")
                    print(f"   Токены: {tokens.get('input', 0)} входящие, {tokens.get('output', 0)} исходящие, всего {tokens.get('total', 0)}")
                else:
                    print(f"💰 Стоимость запроса: 0 ₽ (данные извлечены без ИИ)")
            else:
                error_msg = result.get("error", {}).get("message", "Unknown error") if isinstance(result.get("error"), dict) else str(result.get("error", "Unknown error"))
                error_code = result.get("error", {}).get("code", "UNKNOWN") if isinstance(result.get("error"), dict) else "UNKNOWN"
                await save_to_db(url, {}, error=error_msg, parse_time=parse_time)
                print(f"❌ Ошибка: {error_code} - {error_msg}")
            
            self.print_result(result, show_full=show_full)
            
            if result.get("ok") and profile.get("save_to_file", True):
                output_dir = pathlib.Path(profile.get("output_dir", self.output_dir))
                output_dir.mkdir(exist_ok=True)
                fname = safe_filename(url, source)
                filepath = output_dir / fname
                filepath.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
                print(f"💾 Результат сохранен: {filepath}")
            
            self.show_total_cost()
            return result
            
        except Exception as e:
            print(f"❌ Критическая ошибка: {e}")
            import traceback
            traceback.print_exc()
            return {"ok": False, "error": {"message": str(e)}}

    def print_result(self, result: Dict[str, Any], show_full: bool = True):
        """Печать результата"""
        if show_full:
            print("\n📄 Полный результат:")
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return
        
        if result.get("ok"):
            entity = result.get("entity", {})
            summary = result.get("summary", {})
            conf = result.get("confidence", {})
            
            # Выводим информацию о стоимости
            raw_data = result.get("raw", {})
            cost_formatted = raw_data.get("cost_formatted", "0 ₽")
            used_ai = raw_data.get("used_ai", False)
            
            print("\n📊 Извлеченные данные:")
            if entity.get('name'):
                print(f"  🏷️ Имя: {entity.get('name')}")
            if entity.get('birth_date'):
                print(f"  📅 Дата рождения: {entity.get('birth_date')} (возраст: {entity.get('age', 'N/A')})")
            if entity.get('position'):
                print(f"  🎯 Позиция: {entity.get('position')}")
            if entity.get('current_team'):
                print(f"  ⚽ Текущая команда: {entity.get('current_team')}")
            if entity.get('city'):
                print(f"  🏙️ Город: {entity.get('city')}")
            
            if summary:
                print("\n  📈 Статистика:")
                if summary.get('matches'):
                    print(f"    Матчи: {summary.get('matches')}")
                if summary.get('goals'):
                    print(f"    Голы: {summary.get('goals')}")
                if summary.get('assists'):
                    print(f"    Ассисты: {summary.get('assists')}")
                if summary.get('wins') or summary.get('draws') or summary.get('losses'):
                    print(f"    В/Н/П: {summary.get('wins', 0)}/{summary.get('draws', 0)}/{summary.get('losses', 0)}")
                if summary.get('goals_for') or summary.get('goals_against'):
                    print(f"    Забито/Пропущено: {summary.get('goals_for', 0)}/{summary.get('goals_against', 0)}")
            
            if conf:
                print(f"\n  📊 Уверенность: {conf.get('overall', 0)*100:.1f}%")
            
            print(f"\n  💰 Стоимость: {cost_formatted} {'(с использованием ИИ)' if used_ai else '(без ИИ)'}")
        else:
            error = result.get('error', {})
            if isinstance(error, dict):
                print(f"\n❌ Ошибка: {error.get('code', 'UNKNOWN')}")
                print(f"   {error.get('message', 'Unknown error')}")
            else:
                print(f"\n❌ Ошибка: {error}")

    async def interactive_mode(self):
        """Упрощенный интерактивный режим"""
        print("\n" + "="*60)
        print("⚽ УНИВЕРСАЛЬНЫЙ ПАРСЕР ФУТБОЛЬНОЙ СТАТИСТИКИ")
        print("="*60)
        print(f"📁 Текущий профиль: {self.current_profile}")
        print("\n💡 Парсер пытается извлечь данные любыми доступными способами")
        print("   Команды: /help для справки, /exit для выхода")
        print("="*60)
        
        if not self.session_source:
            self.session_source = "Unknown"
        if not self.session_type:
            self.session_type = "unknown"
        
        while True:
            try:
                print("\n" + "-"*60)
                self.show_total_cost()
                
                url = get_user_input("🔗 Введите URL", required=True)
                
                if url.lower() in ['exit', 'q', 'quit', '/exit']:
                    print("\n" + "="*60)
                    print("📊 ИТОГОВАЯ СТАТИСТИКА СЕССИИ")
                    self.show_total_cost()
                    print("="*60)
                    print("👋 До свидания!")
                    break
                
                if url.startswith('/'):
                    await self.handle_command(url)
                    continue
                
                source = get_user_input("📰 Источник", default=self.session_source)
                if source and source != self.session_source:
                    self.session_source = source                
                print("👤 Тип страницы:")
                print("   1 - Игрок (player)")
                print("   2 - Команда (team)")
                print("   3 - Определить автоматически (unknown)")
                type_choice = get_user_input("Выберите (1-3)", default="3")
                
                if type_choice == "1":
                    p_type = "player"
                elif type_choice == "2":
                    p_type = "team"
                else:
                    p_type = "unknown"
                
                if p_type != "unknown":
                    self.session_type = p_type
                
                show_full = get_user_input("Показать полный JSON? (y/n)", default="n").lower() in ['y', 'yes', '1']
                force = get_user_input("Игнорировать кэш? (y/n)", default="n").lower() in ['y', 'yes', '1']
                
                await self.scrape_url(url, source, p_type, force=force, show_full=show_full)
                
            except KeyboardInterrupt:
                print("\n" + "="*60)
                print("📊 ИТОГОВАЯ СТАТИСТИКА СЕССИИ")
                self.show_total_cost()
                print("="*60)
                print("\n👋 До свидания!")
                break
            except EOFError:
                print("\n👋 До свидания!")
                break
            except Exception as e:
                print(f"❌ Ошибка: {e}")
                import traceback
                traceback.print_exc()

    async def handle_command(self, cmd: str):
        """Обработка команд"""
        parts = cmd.split()
        command = parts[0].lower()
        
        if command in ['/help', '/h']:
            print("""
📚 Команды:
  /help, /h          - эта справка
  /profiles          - показать все профили
  /profile <name>    - переключиться на профиль
  /add <name>        - создать новый профиль
  /delete <name>     - удалить профиль
  /stats             - показать статистику кэша
  /clear             - очистить кэш
  /source <name>     - установить источник по умолчанию
  /type <type>       - установить тип по умолчанию (player/team/unknown)
  /config [key] [value] - показать/изменить настройки профиля
  /cost              - показать общую стоимость сессии
  /reset             - сбросить статистику стоимости
  /rate              - показать текущий курс USD/RUB
  /exit, /q          - выход
            """)
            
        elif command == '/profiles':
            self.show_profiles()
            
        elif command == '/profile' and len(parts) > 1:
            self.switch_profile(parts[1])
            
        elif command == '/add' and len(parts) > 1:
            self.add_profile(parts[1])
            
        elif command == '/delete' and len(parts) > 1:
            if parts[1] in self.profiles:
                del self.profiles[parts[1]]
                import sqlite3
                from caches import get_conn
                conn = get_conn()
                try:
                    conn.execute("DELETE FROM profiles WHERE name = ?", (parts[1],))
                    conn.commit()
                finally:
                    conn.close()
                print(f"🗑️ Профиль '{parts[1]}' удален")
            else:
                print(f"❌ Профиль '{parts[1]}' не найден")
                
        elif command == '/stats':
            self.show_stats()
            
        elif command == '/clear':
            deleted = await clear_expired()
            print(f"🧹 Удалено {deleted} устаревших записей")
            
        elif command == '/source' and len(parts) > 1:
            self.session_source = ' '.join(parts[1:])
            print(f"✅ Источник по умолчанию: {self.session_source}")
            
        elif command == '/type' and len(parts) > 1:
            p_type = parts[1].lower()
            if p_type in ['player', 'team', 'unknown']:
                self.session_type = p_type
                print(f"✅ Тип по умолчанию: {p_type}")
            else:
                print(f"❌ Неверный тип. Допустимые: player, team, unknown")
        
        elif command == '/cost':
            self.show_total_cost()
        
        elif command == '/rate':
            rate = get_usd_to_rub_rate_sync()
            print(f"💰 Текущий курс USD/RUB: {rate:.2f}")
        
        elif command == '/reset':
            self.total_cost_usd = 0.0
            self.total_cost_rub = 0.0
            self.total_tokens = 0
            self.total_requests = 0
            self.ai_requests = 0
            self.total_ai_cost_rub = 0.0
            print("🔄 Статистика стоимости сброшена")
                
        elif command == '/config':
            if len(parts) > 2:
                key = parts[1]
                if key not in VALID_CONFIG_KEYS:
                    print(f"❌ Неверный ключ. Доступные: {', '.join(VALID_CONFIG_KEYS.keys())}")
                    return
                
                value = ' '.join(parts[2:])
                expected_type = VALID_CONFIG_KEYS[key]
                profile = self.profiles.get(self.current_profile, {})
                
                try:
                    if expected_type == bool:
                        value = value.lower() in ['true', '1', 'yes', 'on']
                    elif expected_type == int:
                        value = int(value)
                    elif expected_type == float:
                        value = float(value)
                    # str оставляем как есть
                    
                    profile[key] = value
                    self.save_profile(self.current_profile)
                    print(f"✅ {key} = {value}")
                except ValueError:
                    print(f"❌ Неверный тип для {key}. Ожидается: {expected_type.__name__}")
                
            elif len(parts) > 1:
                key = parts[1]
                if key not in VALID_CONFIG_KEYS:
                    print(f"❌ Неверный ключ. Доступные: {', '.join(VALID_CONFIG_KEYS.keys())}")
                    return
                profile = self.profiles.get(self.current_profile, {})
                print(f"{key} = {profile.get(key)}")
                
            else:
                profile = self.profiles.get(self.current_profile, {})
                print(f"📋 Настройки профиля '{self.current_profile}':")
                for key, value in profile.items():
                    if key in VALID_CONFIG_KEYS:
                        print(f"  {key}: {value}")
                
        elif command in ['/exit', '/q']:
            print("\n" + "="*60)
            print("📊 ИТОГОВАЯ СТАТИСТИКА СЕССИИ")
            self.show_total_cost()
            print("="*60)
            print("👋 До свидания!")
            sys.exit(0)
                
        else:
            print(f"❌ Неизвестная команда: {command}. Используйте /help")

async def process_batch(filepath: str, cli: ScraperCLI, args):
    """Обработка batch файла"""
    path = pathlib.Path(filepath)
    if not path.exists():
        print(f"❌ Файл не найден: {path}")
        return
        
    with open(path, 'r', encoding='utf-8') as f:
        lines = f.readlines()
        
    print(f"📋 Загрузка {len(lines)} URL из {path}")
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
            
        parts = line.split()
        url = parts[0]
        source = parts[1] if len(parts) > 1 else args.source
        p_type = parts[2] if len(parts) > 2 else args.type
        
        await cli.scrape_url(url, source, p_type, 
                            force=args.no_cache, show_full=args.full)

async def main():
    """Основная функция"""
    parser = argparse.ArgumentParser(description="Universal Football Stats Scraper")
    parser.add_argument("--url", help="URL для скрапинга")
    parser.add_argument("--source", help="Название источника", default="Unknown")
    parser.add_argument("--type", help="Тип (player/team/unknown)", default="unknown")
    parser.add_argument("--profile", help="Использовать профиль", default="default")
    parser.add_argument("--output", help="Директория для сохранения", default="./output")
    parser.add_argument("--no-cache", action="store_true", help="Не использовать кэш")
    parser.add_argument("--interactive", action="store_true", help="Интерактивный режим")
    parser.add_argument("--full", action="store_true", help="Показать полный JSON")
    parser.add_argument("--batch", help="Файл со списком URL")
    
    args = parser.parse_args()
    
    cli = ScraperCLI()
    cli.output_dir = args.output  # Применяем аргумент --output
    
    if "default" not in cli.profiles:
        cli.add_profile("default")
    
    if args.profile:
        cli.switch_profile(args.profile)
    
    # Изменяем порядок проверки: сначала batch, потом interactive, потом url
    if args.batch:
        await process_batch(args.batch, cli, args)
        return
    
    if args.interactive or not args.url:
        await cli.interactive_mode()
        return
    
    if args.url:
        await cli.scrape_url(args.url, args.source, args.type, 
                            force=args.no_cache, show_full=args.full)
        return

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n👋 Exit")
    except Exception as e:
        print(f"❌ Критическая ошибка: {e}")
        import traceback
        traceback.print_exc()