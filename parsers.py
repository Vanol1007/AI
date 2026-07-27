import httpx
import json
import os
import time
import logging
import re
from typing import Optional, Dict, Any, List
from bs4 import BeautifulSoup
from urllib.parse import urlparse
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
from openai import AsyncOpenAI
from dotenv import load_dotenv
from models import (
    ScrapeResult, SourceInfo, EntityInfo, SummaryStats,
    ConfidenceScore, ErrorInfo, SeasonStats, MatchStats,
    PlayerBrief
)

load_dotenv()
client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Цены за 1M токенов (в долларах США)
# Актуальные цены OpenAI (по состоянию на 2024)
PRICES = {
    "gpt-4o-mini": {
        "input": 0.15,   # $0.15 за 1M токенов
        "output": 0.60   # $0.60 за 1M токенов
    },
    "gpt-4o": {
        "input": 5.00,   # $5.00 за 1M токенов
        "output": 15.00  # $15.00 за 1M токенов
    },
    "gpt-3.5-turbo": {
        "input": 0.50,   # $0.50 за 1M токенов
        "output": 1.50   # $1.50 за 1M токенов
    }
}

class PageNotFound(Exception): 
    pass

class BrowserError(Exception): 
    pass

class WAFChallenge(Exception):
    pass

class SiteRequiresAuth(Exception):
    pass

# Кэш для курса валют
_usd_rate_cache = {"rate": None, "timestamp": 0}
_USD_CACHE_TTL = 300  # 5 минут

async def get_usd_to_rub_rate() -> float:
    """
    Получение актуального курса доллара к рублю с кэшированием.
    """
    global _usd_rate_cache
    
    # Проверяем кэш
    current_time = time.time()
    if _usd_rate_cache["rate"] is not None and (current_time - _usd_rate_cache["timestamp"]) < _USD_CACHE_TTL:
        return _usd_rate_cache["rate"]
    
    try:
        # Пробуем получить курс с API Центробанка
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                "https://www.cbr-xml-daily.ru/daily_json.js",
                headers={"User-Agent": "Mozilla/5.0"}
            )
            if response.status_code == 200:
                data = response.json()
                usd_rate = data.get("Valute", {}).get("USD", {}).get("Value")
                if usd_rate:
                    rate = float(usd_rate)
                    _usd_rate_cache["rate"] = rate
                    _usd_rate_cache["timestamp"] = current_time
                    logger.info(f"💰 Курс USD/RUB обновлен: {rate:.2f}")
                    return rate
    except Exception as e:
        logger.debug(f"Не удалось получить курс с ЦБ РФ: {e}")
    
    # Пробуем альтернативный API
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                "https://api.exchangerate-api.com/v4/latest/USD",
                headers={"User-Agent": "Mozilla/5.0"}
            )
            if response.status_code == 200:
                data = response.json()
                rate = data.get("rates", {}).get("RUB")
                if rate:
                    rate = float(rate)
                    _usd_rate_cache["rate"] = rate
                    _usd_rate_cache["timestamp"] = current_time
                    logger.info(f"💰 Курс USD/RUB обновлен (альтернативный): {rate:.2f}")
                    return rate
    except Exception as e:
        logger.debug(f"Не удалось получить курс с exchangerate-api: {e}")
    
    # Fallback: примерный курс
    if _usd_rate_cache["rate"] is None:
        _usd_rate_cache["rate"] = 90.0
        _usd_rate_cache["timestamp"] = current_time
        logger.warning(f"⚠️ Используется запасной курс USD/RUB: 90.00")
    
    return _usd_rate_cache["rate"]

def get_usd_to_rub_rate_sync() -> float:
    """
    Синхронная версия для использования в CLI.
    """
    global _usd_rate_cache
    
    current_time = time.time()
    if _usd_rate_cache["rate"] is not None and (current_time - _usd_rate_cache["timestamp"]) < _USD_CACHE_TTL:
        return _usd_rate_cache["rate"]
    
    try:
        import requests
        response = requests.get(
            "https://www.cbr-xml-daily.ru/daily_json.js",
            timeout=5,
            headers={"User-Agent": "Mozilla/5.0"}
        )
        if response.status_code == 200:
            data = response.json()
            usd_rate = data.get("Valute", {}).get("USD", {}).get("Value")
            if usd_rate:
                rate = float(usd_rate)
                _usd_rate_cache["rate"] = rate
                _usd_rate_cache["timestamp"] = current_time
                return rate
    except:
        pass
    
    try:
        import requests
        response = requests.get(
            "https://api.exchangerate-api.com/v4/latest/USD",
            timeout=5,
            headers={"User-Agent": "Mozilla/5.0"}
        )
        if response.status_code == 200:
            data = response.json()
            rate = data.get("rates", {}).get("RUB")
            if rate:
                rate = float(rate)
                _usd_rate_cache["rate"] = rate
                _usd_rate_cache["timestamp"] = current_time
                return rate
    except:
        pass
    
    return 90.0

def calculate_cost(model: str, input_tokens: int, output_tokens: int, rate: float = 90.0) -> Dict[str, float]:
    """
    Расчет стоимости запроса к OpenAI API.
    
    Args:
        model: Название модели
        input_tokens: Количество токенов на входе
        output_tokens: Количество токенов на выходе
        rate: Курс доллара к рублю
    
    Returns:
        Словарь со стоимостью в USD и RUB
    """
    if model not in PRICES:
        model = "gpt-4o-mini"
    
    input_cost_usd = (input_tokens / 1_000_000) * PRICES[model]["input"]
    output_cost_usd = (output_tokens / 1_000_000) * PRICES[model]["output"]
    total_usd = input_cost_usd + output_cost_usd
    
    return {
        "usd": total_usd,
        "rub": total_usd * rate,
        "input_usd": input_cost_usd,
        "output_usd": output_cost_usd,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "model": model,
        "rate": rate
    }

def format_cost_rub(amount_rub: float) -> str:
    """
    Форматирование стоимости в рубли.
    """
    if amount_rub < 0.001:
        return f"{amount_rub * 1000:.2f} ₽"  # В милирублях
    elif amount_rub < 0.01:
        return f"{amount_rub * 100:.1f} ₽"  # В копейках
    elif amount_rub < 1:
        return f"{amount_rub:.2f} ₽"
    else:
        return f"{amount_rub:.2f} ₽"

def format_cost_usd(amount_usd: float) -> str:
    """
    Форматирование стоимости в доллары.
    """
    if amount_usd < 0.000001:
        return f"${amount_usd * 1000000:.2f} µ"  # В микро-долларах
    elif amount_usd < 0.001:
        return f"${amount_usd * 1000:.2f} m"  # В мили-долларах
    elif amount_usd < 0.01:
        return f"${amount_usd * 100:.2f} ¢"  # В центах
    else:
        return f"${amount_usd:.4f}"

def safe_model_create(model_class, data: dict) -> Any:
    """Безопасное создание модели с игнорированием некорректных полей."""
    try:
        valid_fields = set(model_class.__annotations__.keys())
        filtered_data = {}
        for k, v in data.items():
            if k in valid_fields:
                if v is None and k in model_class.__annotations__:
                    annotation = model_class.__annotations__[k]
                    is_optional = getattr(annotation, '__origin__', None) is not None and \
                                 str(annotation).startswith('typing.Optional')
                    if not is_optional:
                        continue
                filtered_data[k] = v
        return model_class(**filtered_data)
    except Exception as e:
        logger.warning(f"⚠️ Ошибка создания модели {model_class.__name__}: {e}")
        try:
            return model_class()
        except:
            return None

async def fetch_html_universal(url: str) -> Optional[str]:
    """
    Универсальное получение HTML с использованием всех возможных методов.
    """
    logger.info(f"🌐 Универсальный парсинг: {url}")
    
    # Специальная обработка для olesports.ru
    if "olesports.ru" in url:
        logger.warning(f"⚠️ Сайт olesports.ru требует авторизации. Данные не могут быть получены.")
        return None
    
    # Метод 1: Простой HTTP запрос
    html = await fetch_http_simple(url)
    if html and is_valid_html(html):
        logger.info(f"✅ Метод 1 (HTTP) успешен")
        return html
    
    # Метод 2: HTTP с улучшенными заголовками
    html = await fetch_http_advanced(url)
    if html and is_valid_html(html):
        logger.info(f"✅ Метод 2 (HTTP Advanced) успешен")
        return html
    
    # Метод 3: HTTP с мобильным User-Agent
    html = await fetch_http_mobile(url)
    if html and is_valid_html(html):
        logger.info(f"✅ Метод 3 (HTTP Mobile) успешен")
        return html
    
    # Метод 4: Браузер с перехватом API
    html = await fetch_with_browser_intercept(url)
    if html and is_valid_html(html):
        logger.info(f"✅ Метод 4 (Браузер с перехватом) успешен")
        return html
    
    # Метод 5: Браузер обычный
    html = await fetch_with_browser_advanced(url)
    if html and is_valid_html(html):
        logger.info(f"✅ Метод 5 (Браузер) успешен")
        return html
    
    logger.warning(f"❌ Все методы не дали результата")
    return None

async def fetch_http_simple(url: str) -> Optional[str]:
    """Простой HTTP запрос"""
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            response = await client.get(url)
            if response.status_code == 200:
                return response.text
    except Exception as e:
        logger.debug(f"HTTP Simple error: {e}")
    return None

async def fetch_http_advanced(url: str) -> Optional[str]:
    """HTTP запрос с улучшенными заголовками"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.8,en-US;q=0.5,en;q=0.3",
        "Accept-Encoding": "gzip, deflate, br",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "max-age=0"
    }
    
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
            if response.status_code == 200:
                return response.text
    except Exception as e:
        logger.debug(f"HTTP Advanced error: {e}")
    return None

async def fetch_http_mobile(url: str) -> Optional[str]:
    """HTTP запрос с мобильным User-Agent"""
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.0 Mobile/15E148 Safari/604.1",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.8,en-US;q=0.5,en;q=0.3",
        "DNT": "1",
        "Connection": "keep-alive"
    }
    
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
            if response.status_code == 200:
                return response.text
    except Exception as e:
        logger.debug(f"HTTP Mobile error: {e}")
    return None

async def fetch_with_browser_intercept(url: str) -> Optional[str]:
    """
    Получение данных через браузер с перехватом API запросов.
    """
    logger.info(f"🌐 Запуск браузера с перехватом для {url}")
    
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage',
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-gpu',
                '--window-size=1280,800'
            ]
        )
        
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="ru-RU",
            timezone_id="Europe/Moscow"
        )
        
        page = await context.new_page()
        
        player_data = None
        team_data = None
        
        async def handle_response(response):
            nonlocal player_data, team_data
            if '/api/' in response.url or '/v1/' in response.url:
                try:
                    if response.status == 200:
                        data = await response.json()
                        if data:
                            # Проверяем, что это данные о игроке/команде
                            if any(k in response.url.lower() for k in ['player', 'stat', 'profile']):
                                if 'player' in response.url.lower() or 'stat' in response.url.lower():
                                    player_data = json.dumps(data, ensure_ascii=False)
                                    logger.info(f"✅ Перехвачены данные игрока: {response.url}")
                            elif any(k in response.url.lower() for k in ['team', 'club', 'squad']):
                                team_data = json.dumps(data, ensure_ascii=False)
                                logger.info(f"✅ Перехвачены данные команды: {response.url}")
                except:
                    pass
        
        page.on("response", handle_response)
        
        try:
            await page.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined
                });
                Object.defineProperty(navigator, 'plugins', {
                    get: () => [1, 2, 3, 4, 5]
                });
                Object.defineProperty(navigator, 'languages', {
                    get: () => ['ru-RU', 'ru', 'en-US', 'en']
                });
            """)
            
            await page.goto(url, wait_until="networkidle", timeout=30000)
            await page.wait_for_timeout(5000)
            
            # Возвращаем приоритетные данные
            result = player_data or team_data
            
            if not result:
                content = await page.content()
                json_data = extract_json_from_html(content)
                if json_data:
                    result = json.dumps(json_data, ensure_ascii=False)
            
            await browser.close()
            return result
            
        except Exception as e:
            logger.error(f"❌ Ошибка браузера с перехватом: {e}")
            await browser.close()
            return None

async def fetch_with_browser_advanced(url: str) -> Optional[str]:
    """
    Расширенное получение через браузер.
    """
    logger.info(f"🌐 Запуск браузера для {url}")
    
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage',
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-gpu',
                '--window-size=1280,800'
            ]
        )
        
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            extra_http_headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.8,en-US;q=0.5,en;q=0.3",
                "DNT": "1",
                "Upgrade-Insecure-Requests": "1"
            }
        )
        
        page = await context.new_page()
        
        try:
            await page.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined
                });
                Object.defineProperty(navigator, 'plugins', {
                    get: () => [1, 2, 3, 4, 5]
                });
                Object.defineProperty(navigator, 'languages', {
                    get: () => ['ru-RU', 'ru', 'en-US', 'en']
                });
                window.chrome = {
                    runtime: {}
                };
                Object.defineProperty(navigator, 'maxTouchPoints', {
                    get: () => 0
                });
            """)
            
            strategies = [
                {"wait_until": "networkidle", "timeout": 45000, "delay": 3000},
                {"wait_until": "domcontentloaded", "timeout": 30000, "delay": 5000},
                {"wait_until": "commit", "timeout": 30000, "delay": 5000}
            ]
            
            for strategy in strategies:
                try:
                    await page.goto(url, wait_until=strategy["wait_until"], timeout=strategy["timeout"])
                    await page.wait_for_timeout(strategy["delay"])
                    
                    for _ in range(3):
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        await page.wait_for_timeout(1000)
                        await page.evaluate("window.scrollTo(0, 0)")
                        await page.wait_for_timeout(500)
                    
                    content = await page.content()
                    if is_valid_html(content):
                        return content
                except:
                    continue
            
            return None
            
        except Exception as e:
            logger.error(f"❌ Ошибка браузера: {e}")
            return None
        finally:
            await browser.close()

def extract_json_from_html(html: str) -> Optional[Dict[str, Any]]:
    """
    Извлечение JSON из HTML.
    """
    patterns = [
        r'<script[^>]*>window\.__INITIAL_STATE__\s*=\s*({.*?})</script>',
        r'<script[^>]*>__INITIAL_STATE__\s*=\s*({.*?})</script>',
        r'<script[^>]*id="__NEXT_DATA__"[^>]*>({.*?})</script>',
        r'<script[^>]*>window\.__NEXT_DATA__\s*=\s*({.*?})</script>',
        r'data-[\w-]+=["\']({.*?})["\']',
        r'data-[\w-]+=["\'](\[.*?\])["\']',
        r'<script[^>]*>window\.__PRELOADED_STATE__\s*=\s*({.*?})</script>',
        r'<script[^>]*>window\.__APOLLO_STATE__\s*=\s*({.*?})</script>'
    ]
    
    for pattern in patterns:
        matches = re.findall(pattern, html, re.DOTALL)
        for match in matches:
            try:
                data = json.loads(match)
                if data:
                    return data
            except:
                continue
    
    return None

def is_valid_html(html: str) -> bool:
    """
    Проверка, что HTML содержит валидный контент.
    """
    if not html:
        return False
    
    if len(html.strip()) < 100:
        return False
    
    if "Версия" in html and len(html.strip()) < 500:
        return False
    
    html_lower = html.lower()
    if any(k in html_lower for k in ["captcha", "access denied", "blocked", "проверка"]):
        return False
    
    return True

def calculate_confidence(entity, summary, seasons, matches, players, source) -> float:
    """
    Расчет уверенности на основе полноты данных.
    """
    confidence = 0.0
    total = 0
    
    # Источник данных
    if source and source.name != "Unknown":
        confidence += 0.1
    total += 0.1
    
    # Entity
    if entity:
        if entity.name:
            confidence += 0.15
        if entity.birth_date:
            confidence += 0.05
        if entity.position:
            confidence += 0.05
    total += 0.25
    
    # Summary
    if summary:
        fields = [v for v in summary.dict().values() if v is not None]
        confidence += min(len(fields) / 10, 0.25)
    total += 0.25
    
    # Seasons
    if seasons:
        confidence += min(len(seasons) / 5, 0.15)
    total += 0.15
    
    # Matches
    if matches:
        confidence += min(len(matches) / 10, 0.15)
    total += 0.15
    
    # Players
    if players:
        confidence += min(len(players) / 10, 0.1)
    total += 0.1
    
    return min(confidence / total, 1.0) if total > 0 else 0.0

async def parse_content_universal(html: str, p_type: str, usd_rate: float = 90.0) -> Dict[str, Any]:
    """
    Универсальный парсинг контента с использованием всех методов.
    """
    if not html or not is_valid_html(html):
        logger.warning(f"⚠️ Невалидный HTML для парсинга")
        return {}
    
    result = {}
    cost_info = {"used_ai": False, "tokens": {"input": 0, "output": 0}, "cost": {"usd": 0, "rub": 0}}
    
    # 1. Проверка на JSON
    if html.strip().startswith('{') or html.strip().startswith('['):
        try:
            api_data = json.loads(html)
            extracted = extract_from_api_data(api_data, p_type)
            if extracted and (extracted.get('entity') or extracted.get('summary')):
                result = merge_results(result, extracted)
                logger.info(f"✅ Извлечены данные из API")
        except:
            pass
    
    # 2. Очистка HTML
    soup = BeautifulSoup(html, 'lxml')
    for tag in soup(["script", "style", "nav", "footer", "iframe", "svg", "noscript", "header"]):
        tag.decompose()
    
    clean_text = soup.get_text(separator="\n", strip=True)
    
    # 3. Поиск структурированных данных в тексте
    structured = extract_structured_from_text(clean_text, p_type)
    if structured:
        result = merge_results(result, structured)
        logger.info(f"✅ Извлечены структурированные данные из текста")
    
    # 4. Поиск в таблицах
    tables = extract_from_tables(soup, p_type)
    if tables:
        result = merge_results(result, tables)
        logger.info(f"✅ Извлечены данные из таблиц")
    
    # 5. Поиск в списках
    lists = extract_from_lists(soup, p_type)
    if lists:
        result = merge_results(result, lists)
        logger.info(f"✅ Извлечены данные из списков")
    
    # 6. Поиск в мета-тегах
    meta = extract_from_meta(soup)
    if meta:
        result = merge_results(result, meta)
        logger.info(f"✅ Извлечены данные из мета-тегов")
    
    # 7. Использование ИИ (если есть текст и недостаточно данных)
    has_entity = bool(result.get('entity') and result.get('entity').get('name'))
    has_stats = bool(result.get('summary') and any(result['summary'].values()))
    has_structured_data = bool(result.get('seasons') or result.get('matches') or result.get('players'))
    
    if len(clean_text.strip()) > 200 and not (has_entity and (has_stats or has_structured_data)):
        ai_result, cost_data = await parse_with_ai_with_cost(clean_text, p_type, usd_rate)
        if ai_result:
            result = merge_results(result, ai_result)
            cost_info = cost_data
            logger.info(f"✅ Извлечены данные через ИИ")
    
    # 8. Поиск любых данных с валидацией
    any_data = extract_any_data(clean_text, p_type)
    if any_data:
        result = merge_results(result, any_data)
        logger.info(f"✅ Извлечены любые данные")
    
    # 9. Специальный парсинг для спортивных сайтов
    sports_data = extract_sports_data(soup, p_type)
    if sports_data:
        result = merge_results(result, sports_data)
        logger.info(f"✅ Извлечены спортивные данные")
    
    # Добавляем информацию о стоимости в результат
    result['_cost_info'] = cost_info
    
    return result

async def parse_with_ai_with_cost(text: str, p_type: str, usd_rate: float = 90.0) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Парсинг через ИИ с отслеживанием стоимости.
    
    Returns:
        tuple: (результат парсинга, информация о стоимости)
    """
    if len(text.strip()) < 200:
        return {}, {"used_ai": False, "tokens": {"input": 0, "output": 0}, "cost": {"usd": 0, "rub": 0}}
    
    try:
        system_prompt = f"""You are an expert data extractor. Extract ALL available football statistics from the text.

        Return ONLY JSON with this structure. Use null for missing values.
        Extract EVERYTHING you can find, even if incomplete:

        {{
            "entity": {{
                "name": "full name",
                "birth_date": "YYYY-MM-DD",
                "age": number,
                "position": "position",
                "current_team": "team name",
                "city": "city",
                "number": number
            }},
            "summary": {{
                "matches": number,
                "goals": number,
                "assists": number,
                "yellow_cards": number,
                "red_cards": number,
                "wins": number,
                "draws": number,
                "losses": number,
                "goals_for": number,
                "goals_against": number,
                "points": number
            }},
            "seasons": [
                {{
                    "name": "Season name",
                    "team": "Team name",
                    "matches": number,
                    "wins": number,
                    "draws": number,
                    "losses": number,
                    "goals": number,
                    "assists": number
                }}
            ],
            "matches": [
                {{
                    "tournament": "Tournament",
                    "date": "YYYY-MM-DD",
                    "team": "Team",
                    "opponent": "Opponent",
                    "score": "3-1",
                    "goals": number,
                    "assists": number,
                    "minutes": number,
                    "yellow_card": false,
                    "red_card": false
                }}
            ],
            "players": [
                {{
                    "name": "Player name",
                    "number": number,
                    "position": "position",
                    "goals": number,
                    "assists": number
                }}
            ]
        }}

        Target type: {p_type}
        Extract ALL data you can find. Look for numbers, dates, names.
        """
        
        # Используем модель с подсчетом токенов
        response = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Text:\n{text[:15000]}"}
            ],
            response_format={"type": "json_object"},
            temperature=0.1,
            max_tokens=3000
        )
        
        # Получаем информацию о токенах
        usage = response.usage
        input_tokens = usage.prompt_tokens
        output_tokens = usage.completion_tokens
        
        # Рассчитываем стоимость
        cost_data = calculate_cost("gpt-4o-mini", input_tokens, output_tokens, usd_rate)
        
        result = json.loads(response.choices[0].message.content)
        
        cost_info = {
            "used_ai": True,
            "tokens": {
                "input": input_tokens,
                "output": output_tokens,
                "total": input_tokens + output_tokens
            },
            "cost": {
                "usd": cost_data["usd"],
                "rub": cost_data["rub"]
            },
            "model": "gpt-4o-mini",
            "rate": usd_rate
        }
        
        return result, cost_info
        
    except Exception as e:
        logger.error(f"❌ AI parsing error: {e}")
        return {}, {"used_ai": False, "tokens": {"input": 0, "output": 0}, "cost": {"usd": 0, "rub": 0}, "error": str(e)}

def extract_sports_data(soup: BeautifulSoup, p_type: str) -> Dict[str, Any]:
    """
    Специальный парсинг для спортивных сайтов с улучшенным извлечением статистики.
    """
    result = {"summary": {}, "seasons": [], "matches": []}
    
    # Ищем элементы со статистикой по классам
    stat_classes = ['stat', 'stats', 'statistic', 'player-stat', 'team-stat', 'info', 'data']
    stat_elements = []
    
    for cls in stat_classes:
        elements = soup.find_all(class_=re.compile(cls, re.IGNORECASE))
        stat_elements.extend(elements)
    
    # Также ищем элементы с числами и ключевыми словами
    for element in stat_elements:
        text = element.get_text(strip=True)
        numbers = re.findall(r'\d+', text)
        if numbers:
            nums = [int(n) for n in numbers if n.isdigit()]
            if 'матч' in text.lower() or 'игра' in text.lower():
                if nums and not result["summary"].get('matches'):
                    result["summary"]["matches"] = nums[0]
            elif 'гол' in text.lower() and 'пас' not in text.lower():
                if nums and not result["summary"].get('goals'):
                    result["summary"]["goals"] = nums[0]
            elif 'пас' in text.lower() or 'ассист' in text.lower():
                if nums and not result["summary"].get('assists'):
                    result["summary"]["assists"] = nums[0]
            elif 'побед' in text.lower():
                if nums and not result["summary"].get('wins'):
                    result["summary"]["wins"] = nums[0]
            elif 'ничь' in text.lower():
                if nums and not result["summary"].get('draws'):
                    result["summary"]["draws"] = nums[0]
            elif 'пораж' in text.lower():
                if nums and not result["summary"].get('losses'):
                    result["summary"]["losses"] = nums[0]
    
    # Ищем таблицы со статистикой
    tables = soup.find_all('table')
    for table in tables:
        rows = table.find_all('tr')
        for row in rows:
            cells = row.find_all(['td', 'th'])
            if len(cells) >= 3:
                row_text = ' '.join([c.get_text(strip=True) for c in cells])
                numbers = re.findall(r'\d+', row_text)
                if len(numbers) >= 3:
                    nums = [int(n) for n in numbers[:3] if n.isdigit()]
                    if len(nums) >= 3:
                        season_data = {
                            "matches": nums[0],
                            "goals": nums[1],
                            "assists": nums[2]
                        }
                        # Ищем название сезона
                        for cell in cells:
                            cell_text = cell.get_text(strip=True)
                            if 'сезон' in cell_text.lower() or '202' in cell_text or '20' in cell_text:
                                season_data["name"] = cell_text
                                break
                        if season_data.get("name") or any(season_data.values()):
                            result["seasons"].append(season_data)
    
    # Ищем div с классом profile-stats или player-stats
    profile_stats = soup.find_all(['div', 'section'], class_=re.compile(r'(profile|player)-?stats?', re.IGNORECASE))
    for container in profile_stats:
        # Ищем числа внутри
        text = container.get_text(strip=True)
        numbers = re.findall(r'\d+', text)
        if len(numbers) >= 3:
            nums = [int(n) for n in numbers[:3] if n.isdigit()]
            if len(nums) >= 3:
                if not result["summary"].get('matches'):
                    result["summary"]["matches"] = nums[0]
                if not result["summary"].get('goals'):
                    result["summary"]["goals"] = nums[1]
                if not result["summary"].get('assists'):
                    result["summary"]["assists"] = nums[2]
    
    return result if any(result.values()) else {}

def merge_results(base: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """
    Объединение результатов с приоритетом новых данных.
    """
    if not new:
        return base
    
    for key, value in new.items():
        if key == 'entity' and isinstance(value, dict):
            if key not in base or not base[key]:
                base[key] = {}
            for sub_key, sub_value in value.items():
                if sub_value is not None and not base[key].get(sub_key):
                    base[key][sub_key] = sub_value
        elif key == 'summary' and isinstance(value, dict):
            if key not in base or not base[key]:
                base[key] = {}
            for sub_key, sub_value in value.items():
                if sub_value is not None and not base[key].get(sub_key):
                    base[key][sub_key] = sub_value
        elif key in ['seasons', 'matches', 'players'] and isinstance(value, list):
            if key not in base:
                base[key] = []
            for item in value:
                if item and item not in base[key]:
                    base[key].append(item)
        else:
            if value and not base.get(key):
                base[key] = value
    
    return base

def extract_from_api_data(api_data: Dict[str, Any], p_type: str) -> Dict[str, Any]:
    """
    Извлечение данных из API ответа с рекурсивным поиском.
    """
    result = {"entity": {}, "summary": {}, "seasons": [], "matches": [], "players": []}
    
    def find_data(obj, path=""):
        if isinstance(obj, dict):
            # Ищем entity - проверяем контекст
            if 'name' in obj:
                # Проверяем, что это данные о игроке/команде, а не о турнире
                context = path.lower() + ' ' + str(obj.keys())
                is_player_data = any(k in context for k in ['player', 'stat', 'profile'])
                is_team_data = any(k in context for k in ['team', 'club', 'squad'])
                
                if is_player_data or is_team_data:
                    if not result["entity"].get('name'):
                        result["entity"]["name"] = obj.get('name', '')
                        result["entity"]["birth_date"] = obj.get('birthDate', obj.get('birth_date', ''))
                        result["entity"]["age"] = obj.get('age', None)
                        result["entity"]["position"] = obj.get('position', '')
                        result["entity"]["number"] = obj.get('number', None)
                        if 'team' in obj and isinstance(obj['team'], dict):
                            result["entity"]["current_team"] = obj['team'].get('name', '')
                        elif 'teamName' in obj:
                            result["entity"]["current_team"] = obj.get('teamName', '')
                        elif 'club' in obj:
                            result["entity"]["current_team"] = obj.get('club', '')
            
            # Ищем статистику
            if 'stats' in obj and isinstance(obj['stats'], dict):
                stats = obj['stats']
                result["summary"]["matches"] = stats.get('matches', None)
                result["summary"]["goals"] = stats.get('goals', None)
                result["summary"]["assists"] = stats.get('assists', None)
                result["summary"]["yellow_cards"] = stats.get('yellowCards', stats.get('yellow_cards', None))
                result["summary"]["red_cards"] = stats.get('redCards', stats.get('red_cards', None))
                result["summary"]["wins"] = stats.get('wins', None)
                result["summary"]["draws"] = stats.get('draws', None)
                result["summary"]["losses"] = stats.get('losses', None)
                result["summary"]["goals_for"] = stats.get('goalsFor', stats.get('goals_for', None))
                result["summary"]["goals_against"] = stats.get('goalsAgainst', stats.get('goals_against', None))
                result["summary"]["points"] = stats.get('points', None)
            
            # Ищем статистику в других полях
            for stat_key in ['statistics', 'statsData', 'playerStats', 'teamStats']:
                if stat_key in obj and isinstance(obj[stat_key], dict):
                    stats = obj[stat_key]
                    for key in ['matches', 'goals', 'assists', 'wins', 'draws', 'losses']:
                        if key in stats and stats[key] is not None:
                            result["summary"][key] = stats[key]
            
            # Ищем сезоны
            if 'seasons' in obj and isinstance(obj['seasons'], list):
                for season in obj['seasons']:
                    if isinstance(season, dict):
                        season_data = {
                            "name": season.get('name', ''),
                            "team": season.get('team', {}).get('name', '') if isinstance(season.get('team'), dict) else season.get('teamName', ''),
                            "matches": season.get('matches', 0),
                            "wins": season.get('wins', None),
                            "draws": season.get('draws', None),
                            "losses": season.get('losses', None),
                            "goals": season.get('goals', 0),
                            "assists": season.get('assists', 0)
                        }
                        if any(season_data.values()):
                            result["seasons"].append(season_data)
            
            # Ищем игроков
            if 'players' in obj and isinstance(obj['players'], list):
                for player in obj['players']:
                    if isinstance(player, dict):
                        player_data = {
                            "name": player.get('name', ''),
                            "number": player.get('number', None),
                            "position": player.get('position', ''),
                            "goals": player.get('goals', None),
                            "assists": player.get('assists', None)
                        }
                        if player_data.get('name'):
                            result["players"].append(player_data)
            
            # Ищем матчи
            if 'matches' in obj and isinstance(obj['matches'], list):
                for match in obj['matches']:
                    if isinstance(match, dict):
                        match_data = {
                            "tournament": match.get('tournament', match.get('competition', '')),
                            "date": match.get('date', ''),
                            "team": match.get('team', ''),
                            "opponent": match.get('opponent', ''),
                            "score": match.get('score', '0-0'),
                            "goals": match.get('goals', 0),
                            "assists": match.get('assists', 0),
                            "minutes": match.get('minutes', None)
                        }
                        if match_data.get('date') or match_data.get('opponent'):
                            result["matches"].append(match_data)
            
            # Рекурсивный обход с передачей контекста
            for key, value in obj.items():
                if isinstance(value, (dict, list)):
                    find_data(value, path + "." + key if path else key)
        
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, (dict, list)):
                    find_data(item, path + "[]")
    
    find_data(api_data)
    return result

def extract_structured_from_text(text: str, p_type: str) -> Dict[str, Any]:
    """
    Извлечение структурированных данных из текста.
    """
    result = {"entity": {}, "summary": {}}
    
    # Имя - только в контексте футбола
    name_patterns = [
        r'(?:Имя|Name|ФИО|игрок|player)[:：]\s*([А-Я][а-я]+\s+[А-Я][а-я]+)',
        r'(?:состав|команда)[:：]\s*([А-Я][а-я]+\s+[А-Я][а-я]+)'
    ]
    for pattern in name_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            result["entity"]["name"] = match.group(1).strip()
            break
    
    # Если не нашли через контекст, ищем в данных с статистикой
    if not result["entity"].get('name'):
        lines = text.split('\n')
        for i, line in enumerate(lines):
            if any(word in line.lower() for word in ['гол', 'матч', 'команда']):
                name_match = re.search(r'([А-Я][а-я]+\s+[А-Я][а-я]+)', line)
                if name_match and i > 0:
                    # Проверяем предыдущую строку на наличие имени
                    prev_line = lines[i-1] if i > 0 else ''
                    if re.search(r'([А-Я][а-я]+\s+[А-Я][а-я]+)', prev_line):
                        result["entity"]["name"] = prev_line.strip()
                        break
    
    # Дата рождения
    birth_patterns = [
        r'(?:Дата рождения|Birth date)[:：]\s*(\d{4}-\d{2}-\d{2})',
        r'(\d{2}\.\d{2}\.\d{4})',
        r'(\d{4}-\d{2}-\d{2})'
    ]
    for pattern in birth_patterns:
        match = re.search(pattern, text)
        if match:
            result["entity"]["birth_date"] = match.group(1)
            break
    
    # Возраст
    age_match = re.search(r'(?:Возраст|Age)[:：]\s*(\d+)', text)
    if age_match:
        try:
            result["entity"]["age"] = int(age_match.group(1))
        except:
            pass
    
    # Позиция
    position_patterns = [
        r'(?:Позиция|Position|Амплуа)[:：]\s*([А-Яа-яA-Za-z-]+)',
        r'(Нападающий|Защитник|Полузащитник|Вратарь|Forward|Defender|Midfielder|Goalkeeper)'
    ]
    for pattern in position_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            result["entity"]["position"] = match.group(1)
            break
    
    # Команда
    team_patterns = [
        r'(?:Команда|Team|Клуб)[:：]\s*([А-Яа-яA-Za-z\s-]+)',
        r'в\s+команде\s+([А-Яа-яA-Za-z\s-]+)',
        r'за\s+([А-Яа-яA-Za-z\s-]+)'
    ]
    for pattern in team_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            result["entity"]["current_team"] = match.group(1).strip()
            break
    
    # Город
    city_match = re.search(r'(?:Город|City)[:：]\s*([А-Яа-яA-Za-z\s-]+)', text)
    if city_match:
        result["entity"]["city"] = city_match.group(1).strip()
    
    # Статистика
    stats_patterns = {
        'matches': r'(?:Матчи|Игры|Matches)[:：]\s*(\d+)',
        'goals': r'(?:Голы|Goals)[:：]\s*(\d+)',
        'assists': r'(?:Ассисты|Голевые|Assists)[:：]\s*(\d+)',
        'yellow_cards': r'(?:Желтые карточки|Yellow cards)[:：]\s*(\d+)',
        'red_cards': r'(?:Красные карточки|Red cards)[:：]\s*(\d+)',
        'wins': r'(?:Победы|Wins)[:：]\s*(\d+)',
        'draws': r'(?:Ничьи|Draws)[:：]\s*(\d+)',
        'losses': r'(?:Поражения|Losses)[:：]\s*(\d+)',
        'goals_for': r'(?:Забито|Goals for)[:：]\s*(\d+)',
        'goals_against': r'(?:Пропущено|Goals against)[:：]\s*(\d+)',
        'points': r'(?:Очки|Points)[:：]\s*(\d+)'
    }
    
    for key, pattern in stats_patterns.items():
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            try:
                result["summary"][key] = int(match.group(1))
            except:
                pass
    
    return result if result["entity"] or result["summary"] else {}

def extract_from_tables(soup: BeautifulSoup, p_type: str) -> Dict[str, Any]:
    """
    Извлечение данных из HTML таблиц.
    """
    result = {"summary": {}, "seasons": [], "matches": [], "players": []}
    tables = soup.find_all('table')
    
    for table in tables:
        rows = table.find_all('tr')
        if len(rows) < 2:
            continue
        
        headers = []
        header_row = rows[0] if rows else None
        if header_row:
            headers = [th.get_text(strip=True) for th in header_row.find_all(['th', 'td'])]
        
        for row in rows[1:]:
            cols = row.find_all(['td', 'th'])
            if not cols or (headers and len(cols) != len(headers)):
                continue
            
            row_data = {}
            for i, col in enumerate(cols):
                key = headers[i] if i < len(headers) else f"col_{i}"
                row_data[key] = col.get_text(strip=True)
            
            # Анализируем строку
            if any('матч' in k.lower() for k in row_data.keys()):
                # Строка со статистикой
                season_data = {}
                for key, value in row_data.items():
                    key_lower = key.lower()
                    if 'сезон' in key_lower:
                        season_data["name"] = value
                    elif 'команда' in key_lower or 'team' in key_lower:
                        season_data["team"] = value
                    elif 'матч' in key_lower or 'игра' in key_lower:
                        try:
                            season_data["matches"] = int(value)
                        except:
                            pass
                    elif 'гол' in key_lower and 'пас' not in key_lower:
                        try:
                            season_data["goals"] = int(value)
                        except:
                            pass
                    elif 'ассист' in key_lower or 'голев' in key_lower:
                        try:
                            season_data["assists"] = int(value)
                        except:
                            pass
                    elif 'побед' in key_lower:
                        try:
                            season_data["wins"] = int(value)
                        except:
                            pass
                    elif 'ничь' in key_lower:
                        try:
                            season_data["draws"] = int(value)
                        except:
                            pass
                    elif 'пораж' in key_lower:
                        try:
                            season_data["losses"] = int(value)
                        except:
                            pass
                
                if season_data.get("name") or season_data.get("team"):
                    result["seasons"].append(season_data)
            
            # Ищем игроков
            if any('игрок' in k.lower() or 'player' in k.lower() for k in row_data.keys()):
                player_data = {}
                for key, value in row_data.items():
                    key_lower = key.lower()
                    if 'игрок' in key_lower or 'player' in key_lower or 'имя' in key_lower:
                        player_data["name"] = value
                    elif 'номер' in key_lower or 'number' in key_lower:
                        try:
                            player_data["number"] = int(value)
                        except:
                            pass
                    elif 'позиция' in key_lower or 'position' in key_lower:
                        player_data["position"] = value
                    elif 'гол' in key_lower:
                        try:
                            player_data["goals"] = int(value)
                        except:
                            pass
                    elif 'ассист' in key_lower:
                        try:
                            player_data["assists"] = int(value)
                        except:
                            pass
                
                if player_data.get("name"):
                    result["players"].append(player_data)
    
    return result if any(result.values()) else {}

def extract_from_lists(soup: BeautifulSoup, p_type: str) -> Dict[str, Any]:
    """
    Извлечение данных из HTML списков.
    """
    result = {"players": []}
    
    lists = soup.find_all(['ul', 'ol'])
    for lst in lists:
        items = lst.find_all('li')
        for item in items:
            text = item.get_text(strip=True)
            if 'игрок' in text.lower() or 'player' in text.lower():
                name_match = re.search(r'([А-Я][а-я]+\s+[А-Я][а-я]+)', text)
                if name_match:
                    player_data = {"name": name_match.group(1)}
                    number_match = re.search(r'№\s*(\d+)', text)
                    if number_match:
                        try:
                            player_data["number"] = int(number_match.group(1))
                        except:
                            pass
                    position_match = re.search(r'(Нападающий|Защитник|Полузащитник|Вратарь)', text)
                    if position_match:
                        player_data["position"] = position_match.group(1)
                    result["players"].append(player_data)
    
    return result if result["players"] else {}

def extract_from_meta(soup: BeautifulSoup) -> Dict[str, Any]:
    """
    Извлечение данных из мета-тегов.
    """
    result = {"entity": {}}
    
    og_title = soup.find('meta', attrs={'property': 'og:title'})
    if og_title and og_title.get('content'):
        # Проверяем, что это имя игрока/команды, а не название статьи
        title = og_title['content']
        if any(k in title.lower() for k in ['игрок', 'player', 'команда', 'team']):
            result["entity"]["name"] = title
    
    twitter_title = soup.find('meta', attrs={'name': 'twitter:title'})
    if twitter_title and twitter_title.get('content') and not result["entity"].get('name'):
        title = twitter_title['content']
        if any(k in title.lower() for k in ['игрок', 'player', 'команда', 'team']):
            result["entity"]["name"] = title
    
    desc = soup.find('meta', attrs={'name': 'description'})
    if desc and desc.get('content'):
        name_match = re.search(r'([А-Я][а-я]+\s+[А-Я][а-я]+)', desc['content'])
        if name_match and not result["entity"].get('name'):
            # Проверяем контекст
            context = desc['content'].lower()
            if any(k in context for k in ['игрок', 'player', 'команда', 'team']):
                result["entity"]["name"] = name_match.group(1)
    
    return result if result["entity"] else {}

def extract_any_data(text: str, p_type: str) -> Dict[str, Any]:
    """
    Извлечение любых релевантных данных с валидацией.
    """
    result = {"entity": {}, "summary": {}}
    
    # Ищем имена только в контексте
    name_patterns = [
        r'(?:игрок|player|футболист)[:\s]+([А-Я][а-я]+(?:\s+[А-Я][а-я]+){1,2})',
        r'(?:состав|команда)[:\s]+([А-Я][а-я]+(?:\s+[А-Я][а-я]+){1,2})',
        r'([А-Я][а-я]+(?:\s+[А-Я][а-я]+){1,2})\s+\([^)]*\)'  # Имя в скобках
    ]
    
    for pattern in name_patterns:
        match = re.search(pattern, text[:1000], re.IGNORECASE)
        if match:
            name = match.group(1).strip()
            # Проверка: имя должно быть в контексте футбола
            context = text[max(0, match.start()-100):match.end()+100]
            if any(word in context.lower() for word in ['гол', 'матч', 'команда', 'игрок']):
                result["entity"]["name"] = name
                break
    
    # Если нашли имя, ищем статистику в контексте
    if result["entity"].get('name'):
        lines = text.split('\n')
        for i, line in enumerate(lines):
            if any(word in line.lower() for word in ['матч', 'игра']):
                nums = re.findall(r'\d+', line)
                if nums:
                    nums_int = [int(n) for n in nums if n.isdigit()]
                    if nums_int:
                        if not result["summary"].get('matches'):
                            result["summary"]["matches"] = nums_int[0]
                        if len(nums_int) > 1 and not result["summary"].get('goals'):
                            result["summary"]["goals"] = nums_int[1]
                        if len(nums_int) > 2 and not result["summary"].get('assists'):
                            result["summary"]["assists"] = nums_int[2]
                        break
    
    return result if result["entity"] or result["summary"] else {}

def detect_page_type_universal(html: str) -> str:
    """Универсальное определение типа страницы."""
    if not html:
        return 'unknown'
    
    soup = BeautifulSoup(html, 'lxml')
    text = soup.get_text().lower()
    
    if 'игрок' in text or 'player' in text:
        return 'player'
    if 'команда' in text or 'team' in text:
        return 'team'
    
    player_indicators = ['полузащитник', 'нападающий', 'защитник', 'вратарь']
    team_indicators = ['клуб', 'состав', 'тренер']
    
    for indicator in player_indicators:
        if indicator in text:
            return 'player'
    
    for indicator in team_indicators:
        if indicator in text:
            return 'team'
    
    return 'unknown'

async def process_url(url: str, source_name: str, input_type: str) -> Dict[str, Any]:
    """
    Основная функция обработки URL.
    """
    start_time = time.time()
    domain = urlparse(url).netloc
    source_info = SourceInfo(name=source_name or "Unknown", url=url, domain=domain)
    
    logger.info(f"🔄 Начинаем парсинг: {url} (тип: {input_type})")
    
    try:
        # Получаем актуальный курс доллара
        usd_rate = await get_usd_to_rub_rate()
        logger.info(f"💰 Курс USD/RUB: {usd_rate:.2f}")
        
        # Проверка на olesports.ru
        if "olesports.ru" in url:
            logger.warning(f"⚠️ Сайт olesports.ru требует авторизации. Парсинг невозможен.")
            return ScrapeResult(
                ok=False,
                type=input_type,
                source=source_info,
                error=ErrorInfo(
                    code="AUTH_REQUIRED",
                    message="Сайт olesports.ru требует авторизации. Данные не могут быть получены без токена доступа. Рекомендуется использовать альтернативные источники данных, такие как plch.ru или sporting-spb.ru."
                ),
                retryable=False,
                requires_browser_session=True,
                parse_time=time.time() - start_time
            ).model_dump()
        
        html = await fetch_html_universal(url)
        
        if not html:
            logger.warning(f"⚠️ Не удалось получить HTML для {url}")
            return ScrapeResult(
                ok=False,
                type=input_type,
                source=source_info,
                error=ErrorInfo(code="PAGE_NOT_FOUND", message="Could not fetch page content"),
                retryable=True,
                requires_browser_session=True,
                parse_time=time.time() - start_time
            ).model_dump()
        
        if input_type == 'unknown':
            input_type = detect_page_type_universal(html)
            logger.info(f"🔍 Определен тип страницы: {input_type}")
        
        data = await parse_content_universal(html, input_type, usd_rate)
        
        # Извлекаем информацию о стоимости
        cost_info = data.pop('_cost_info', {"used_ai": False, "tokens": {"input": 0, "output": 0}, "cost": {"usd": 0, "rub": 0}})
        
        entity = safe_model_create(EntityInfo, data.get('entity', {}))
        summary = safe_model_create(SummaryStats, data.get('summary', {}))
        
        seasons = []
        if data.get('seasons'):
            for s in data.get('seasons', []):
                season = safe_model_create(SeasonStats, s)
                if season:
                    seasons.append(season)
        
        matches = []
        if data.get('matches'):
            for m in data.get('matches', []):
                match = safe_model_create(MatchStats, m)
                if match:
                    matches.append(match)
        
        players = []
        if data.get('players'):
            for p in data.get('players', []):
                player = safe_model_create(PlayerBrief, p)
                if player:
                    players.append(player)
        
        if (not entity or not entity.name) and players:
            if players[0].name:
                entity = EntityInfo(name=players[0].name)
        
        # Проверяем успешность на основе типа страницы
        is_success = False
        if input_type == 'player':
            is_success = bool(entity and entity.name)
        elif input_type == 'team':
            is_success = bool(
                (summary and any(summary.dict().values())) or 
                seasons or 
                players
            )
        else:
            is_success = bool(entity and entity.name) or bool(summary and any(summary.dict().values()))
        
        if not is_success:
            logger.warning(f"⚠️ Не удалось извлечь данные для {url}")
            return ScrapeResult(
                ok=False,
                type=input_type,
                source=source_info,
                error=ErrorInfo(code="NO_STATS_FOUND", message="Could not extract any statistics"),
                retryable=False,
                parse_time=time.time() - start_time
            ).model_dump()
        
        # Расчет уверенности
        overall_confidence = calculate_confidence(entity, summary, seasons, matches, players, source_info)
        
        result = ScrapeResult(
            ok=True,
            type=input_type,
            source=source_info,
            entity=entity,
            summary=summary,
            seasons=seasons,
            matches=matches,
            players=players,
            confidence=ConfidenceScore(
                overall=overall_confidence,
                summary=0.3 if summary and any(summary.dict().values()) else 0.0,
                seasons=min(len(seasons) / 10, 1.0),
                matches=min(len(matches) / 10, 1.0),
                players=min(len(players) / 10, 1.0)
            ),
            raw={
                "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S+03:00"),
                "method": "universal_extraction",
                "html_length": len(html),
                "cost_usd": cost_info.get("cost", {}).get("usd", 0),
                "cost_rub": cost_info.get("cost", {}).get("rub", 0),
                "cost_formatted": format_cost_rub(cost_info.get("cost", {}).get("rub", 0)),
                "cost_usd_formatted": format_cost_usd(cost_info.get("cost", {}).get("usd", 0)),
                "tokens": cost_info.get("tokens", {"input": 0, "output": 0}),
                "used_ai": cost_info.get("used_ai", False),
                "usd_rate": usd_rate,
                "model": cost_info.get("model", "gpt-4o-mini")
            },
            parse_time=time.time() - start_time
        )
        
        # Выводим информацию о стоимости
        if cost_info.get("used_ai"):
            cost_rub = cost_info.get("cost", {}).get("rub", 0)
            cost_usd = cost_info.get("cost", {}).get("usd", 0)
            tokens = cost_info.get("tokens", {})
            model = cost_info.get("model", "gpt-4o-mini")
            logger.info(f"💰 Стоимость запроса: {format_cost_rub(cost_rub)} ({format_cost_usd(cost_usd)})")
            logger.info(f"   Модель: {model}, Курс: {usd_rate:.2f} ₽/$")
            logger.info(f"   Токены: {tokens.get('input', 0)} входящие, {tokens.get('output', 0)} исходящие, всего {tokens.get('total', 0)}")
        else:
            logger.info(f"💰 Стоимость запроса: 0 ₽ (данные извлечены без ИИ)")
        
        logger.info(f"✅ Парсинг завершен для {url} (время: {result.parse_time:.2f} сек)")
        return result.model_dump()
        
    except Exception as e:
        logger.error(f"❌ Processing error: {e}")
        import traceback
        traceback.print_exc()
        return ScrapeResult(
            ok=False,
            type=input_type,
            source=source_info,
            error=ErrorInfo(code="SCRAPE_FAILED", message=str(e)),
            retryable=True,
            parse_time=time.time() - start_time
        ).model_dump()