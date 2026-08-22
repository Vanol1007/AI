import sqlite3
import json
import asyncio
import os
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

DB_NAME = "scraping_cache.db"
TTL_SECONDS = int(os.getenv("CACHE_TTL", 86400))  # 24 часа по умолчанию

def get_conn():
    """Получение соединения с БД"""
    return sqlite3.connect(DB_NAME)

def init_db():
    """Инициализация базы данных с миграцией"""
    conn = get_conn()
    try:
        # Проверяем существование таблицы
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='results'"
        )
        table_exists = cur.fetchone() is not None
        
        if not table_exists:
            # Создаем таблицу с новой схемой
            conn.execute("""
                CREATE TABLE results (
                    url TEXT PRIMARY KEY,
                    data TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    error TEXT,
                    html_snapshot TEXT,
                    parse_time REAL,
                    success INTEGER DEFAULT 0
                )
            """)
        else:
            # Проверяем наличие колонок и добавляем недостающие
            cur = conn.execute("PRAGMA table_info(results)")
            columns = [col[1] for col in cur.fetchall()]
            
            if 'error' not in columns:
                conn.execute("ALTER TABLE results ADD COLUMN error TEXT")
                print("✅ Добавлена колонка error")
            
            if 'parse_time' not in columns:
                conn.execute("ALTER TABLE results ADD COLUMN parse_time REAL")
                print("✅ Добавлена колонка parse_time")
            
            if 'success' not in columns:
                conn.execute("ALTER TABLE results ADD COLUMN success INTEGER DEFAULT 0")
                print("✅ Добавлена колонка success")
            
            if 'html_snapshot' not in columns:
                conn.execute("ALTER TABLE results ADD COLUMN html_snapshot TEXT")
                print("✅ Добавлена колонка html_snapshot")
        
        # Создаем индексы
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_updated_at ON results(updated_at)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_success ON results(success)
        """)
        
        conn.commit()
        
    except Exception as e:
        print(f"❌ Ошибка инициализации БД: {e}")
        raise
    finally:
        conn.close()

async def save_to_db(url: str, data: dict, error: Optional[str] = None, 
                     html_snapshot: Optional[str] = None, parse_time: Optional[float] = None):
    """Сохранение результата в БД"""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None, 
        _sync_save, 
        url, 
        json.dumps(data, ensure_ascii=False) if data else None,
        error,
        html_snapshot,
        parse_time,
        bool(data) and not error
    )

def _sync_save(url: str, json_str: Optional[str], error: Optional[str], 
               html_snapshot: Optional[str], parse_time: Optional[float], success: bool):
    """Синхронное сохранение в БД"""
    conn = get_conn()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO results 
               (url, data, updated_at, error, html_snapshot, parse_time, success) 
               VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?, ?, ?)""",
            (url, json_str, error, html_snapshot, parse_time, 1 if success else 0)
        )
        conn.commit()
    except Exception as e:
        print(f"❌ Ошибка сохранения в БД: {e}")
        raise
    finally:
        conn.close()

async def get_from_db(url: str) -> Optional[Dict[str, Any]]:
    """Получение данных из кэша"""
    loop = asyncio.get_event_loop()
    row = await loop.run_in_executor(None, _sync_get, url)
    if not row:
        return None
    
    data, updated_at, error, parse_time, success = row
    
    # Проверка TTL
    if datetime.utcnow() - datetime.fromisoformat(updated_at) > timedelta(seconds=TTL_SECONDS):
        return None
    
    if not success or not data:
        # Возвращаем структурированную ошибку
        return {
            "ok": False, 
            "error": {
                "code": "CACHED_ERROR",
                "message": error or "Cached error"
            },
            "cached_error": True
        }
    
    try:
        return json.loads(data)
    except json.JSONDecodeError:
        return {
            "ok": False, 
            "error": {
                "code": "INVALID_JSON",
                "message": "Invalid JSON in cache"
            },
            "cached_error": True
        }

def _sync_get(url: str):
    """Синхронное получение из БД"""
    conn = get_conn()
    try:
        cur = conn.execute(
            "SELECT data, updated_at, error, parse_time, success FROM results WHERE url = ?", 
            (url,)
        )
        return cur.fetchone()
    except Exception as e:
        print(f"❌ Ошибка получения из БД: {e}")
        return None
    finally:
        conn.close()

async def clear_expired():
    """Очистка устаревшего кэша"""
    loop = asyncio.get_event_loop()
    deleted = await loop.run_in_executor(None, _sync_clear_expired)
    return deleted

def _sync_clear_expired():
    """Синхронная очистка устаревшего кэша"""
    conn = get_conn()
    try:
        cutoff = datetime.utcnow() - timedelta(seconds=TTL_SECONDS)
        deleted = conn.execute(
            "DELETE FROM results WHERE updated_at < ?", 
            (cutoff.isoformat(),)
        ).rowcount
        conn.commit()
        return deleted
    finally:
        conn.close()

def get_cache_stats():
    """Получение статистики кэша"""
    conn = get_conn()
    try:
        cur = conn.execute("SELECT COUNT(*) FROM results")
        total = cur.fetchone()[0]
        
        cur = conn.execute("SELECT COUNT(*) FROM results WHERE success = 1")
        success = cur.fetchone()[0]
        
        cur = conn.execute("SELECT COUNT(*) FROM results WHERE success = 0")
        failed = cur.fetchone()[0]
        
        cur = conn.execute("SELECT AVG(parse_time) FROM results WHERE success = 1 AND parse_time IS NOT NULL")
        avg_time = cur.fetchone()[0]
        
        return {
            "total": total,
            "success": success,
            "failed": failed,
            "avg_time": avg_time
        }
    finally:
        conn.close()

def get_recent_cache(limit: int = 10):
    """Получение последних записей кэша"""
    conn = get_conn()
    try:
        cur = conn.execute(
            """SELECT url, success, updated_at, error 
               FROM results 
               ORDER BY updated_at DESC 
               LIMIT ?""",
            (limit,)
        )
        return cur.fetchall()
    finally:
        conn.close()