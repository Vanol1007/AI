import json
import logging
import sqlite3
import threading
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Type
from urllib.parse import urlparse

import requests
import uvicorn
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, HttpUrl
from pydantic_settings import BaseSettings
from playwright.sync_api import sync_playwright

# ----------------------------------------------------------------------
# 1. Логирование и Конфигурация
# ----------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("fballer_collector")

class Settings(BaseSettings):
    llm_provider: Optional[Literal["openai", "lmstudio"]] = None
    cache_ttl_seconds: int = 86400
    db_path: str = "stats_cache.db"
    openai_api_key: Optional[str] = None
    openai_model: str = "gpt-4o-mini"
    lmstudio_url: str = "http://127.0.0.1:1234/v1"

    class Config:
        env_prefix = ""

settings = Settings()

# ----------------------------------------------------------------------
# 2. Потокобезопасный кэш (SQLite)
# ----------------------------------------------------------------------
class StatsCache:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        with self._get_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cache (
                    url TEXT PRIMARY KEY, data TEXT, updated_at TIMESTAMP
                )
            """)
            conn.commit()

    def _get_conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def get(self, url: str) -> Optional[Dict]:
        with self._lock:
            row = self._get_conn().execute(
                "SELECT data, updated_at FROM cache WHERE url = ?", (url,)
            ).fetchone()
        if row:
            data, updated = row
            try:
                dt = datetime.fromisoformat(updated)
                if dt.tzinfo is None: 
                    dt = dt.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - dt).total_seconds() < settings.cache_ttl_seconds:
                    return json.loads(data)
            except Exception as e:
                log.warning(f"Cache read error: {e}")
        return None

    def set(self, url: str, data: Dict):
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT OR REPLACE INTO cache VALUES (?, ?, ?)",
                (url, json.dumps(data, ensure_ascii=False), datetime.now(timezone.utc).isoformat())
            )
            conn.commit()

cache = StatsCache(settings.db_path)

# ----------------------------------------------------------------------
# 3. Нормализованная структура данных (Контракт ТЗ)
# ----------------------------------------------------------------------
@dataclass
class NormalizedStat:
    type: Literal["player", "team"]
    source_url: str
    id: str
    name: str
    tournament: Optional[str] = None
    season: Optional[str] = None
    team: Optional[str] = None
    
    # Ключевые метрики (всегда присутствуют, даже если 0)
    matches: int = 0
    goals: int = 0
    assists: int = 0
    yellow_cards: int = 0
    red_cards: int = 0
    
    # Дополнительные сырые или исторические данные
    extra_stats: Dict[str, Any] = field(default_factory=dict)
    history: List[Dict[str, Any]] = field(default_factory=list)

# ----------------------------------------------------------------------
# 4. Базовый парсер с Fallback на Playwright
# ----------------------------------------------------------------------
class BaseParser(ABC):
    HEADERS = {"User-Agent": "FballerStats/1.0 (Mozilla/5.0)"}
    
    def __init__(self, url: str):
        self.url = url
        self.soup: Optional[BeautifulSoup] = None

    def fetch(self):
        try:
            resp = requests.get(self.url, headers=self.HEADERS, timeout=10)
            text_lower = resp.text.lower()
            if resp.status_code != 200 or any(x in text_lower for x in ["challenge", "waf", "captcha", "access denied"]):
                raise Exception("WAF detected")
            self.soup = BeautifulSoup(resp.text, "lxml")
        except Exception as e:
            log.info(f"HTTP failed ({e}), switching to Playwright for {self.url}")
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(self.url, wait_until="networkidle")
                self.soup = BeautifulSoup(page.content(), "lxml")
                browser.close()

    @abstractmethod
    def parse(self) -> NormalizedStat: ...

    @staticmethod
    def _text(selector: str, soup: BeautifulSoup, default: str = "") -> str:
        el = soup.select_one(selector)
        return el.get_text(strip=True) if el else default

    @staticmethod
    def _safe_int(text: str) -> int:
        """Извлекает первое число из строки. '4 гола' -> 4"""
        nums = "".join(ch for ch in text if ch.isdigit())
        return int(nums) if nums else 0

# ----------------------------------------------------------------------
# 5. Парсеры конкретных чемпионатов
# ----------------------------------------------------------------------
class PLCHPlayerParser(BaseParser):
    TOURNAMENT = "PLCH"
    
    # Маппинг русских названий с сайта на английские поля NormalizedStat
    FIELD_MAP = {
        "матчи": "matches", "игры": "matches",
        "голы": "goals",
        "передачи": "assists", "ассисты": "assists",
        "жк": "yellow_cards", "желтые карточки": "yellow_cards",
        "кк": "red_cards", "красные карточки": "red_cards",
    }

    def parse(self) -> NormalizedStat:
        self.fetch()
        assert self.soup
        
        # Поиск имени: пробуем несколько вариантов селекторов
        name = (
            self._text("div.player-header__title", self.soup) or
            self._text("h1.player-name", self.soup) or
            self._text("h1", self.soup) or
            "Unknown Player"
        )
        
        pid = self.url.rstrip("/").split("/")[-1]
        stats_raw = self._extract_main_stats()
        
        # Нормализуем ключи
        normalized_extra = {}
        kwargs = {"matches": 0, "goals": 0, "assists": 0, "yellow_cards": 0, "red_cards": 0}
        
        for ru_key, value in stats_raw.items():
            en_key = self.FIELD_MAP.get(ru_key)
            if en_key and en_key in kwargs:
                kwargs[en_key] = value
            else:
                normalized_extra[ru_key] = value

        return NormalizedStat(
            type="player",
            source_url=self.url,
            id=pid,
            name=name,
            tournament=self.TOURNAMENT,
            season=stats_raw.get("сезон"),
            team=stats_raw.get("команда"),
            extra_stats=normalized_extra,
            **kwargs
        )

    def _extract_main_stats(self) -> Dict[str, str]:
        """Парсит основную таблицу статистики игрока PLCH"""
        out = {}
        tbl = self.soup.select_one("table.player-stats") or self.soup.select_one("table.stat-table")
        if not tbl:
            return out
            
        for row in tbl.select("tr"):
            th = row.select_one("th")
            td = row.select_one("td")
            if th and td:
                key = th.get_text(strip=True).lower().replace(" ", "_")
                val = td.get_text(strip=True)
                # Если значение числовое - конвертируем сразу
                if key not in ("сезон", "команда"):
                    out[key] = self._safe_int(val)
                else:
                    out[key] = val
        return out

class UrbanCupPlayerParser(BaseParser):
    TOURNAMENT = "Urban Cup SPB"
    FIELD_MAP = PLCHPlayerParser.FIELD_MAP  # Переиспользуем маппинг

    def parse(self) -> NormalizedStat:
        self.fetch()
        assert self.soup
        
        name = self._text("h1.player-name", self.soup) or self._text("h1", self.soup)
        pid = self.url.rstrip("/").split("/")[-1]
        stats_raw = self._extract_main_stats()
        
        kwargs = {"matches": 0, "goals": 0, "assists": 0, "yellow_cards": 0, "red_cards": 0}
        normalized_extra = {}
        
        for ru_key, value in stats_raw.items():
            en_key = self.FIELD_MAP.get(ru_key)
            if en_key and en_key in kwargs:
                kwargs[en_key] = value
            else:
                normalized_extra[ru_key] = value

        return NormalizedStat(
            type="player",
            source_url=self.url,
            id=pid,
            name=name,
            tournament=self.TOURNAMENT,
            season=stats_raw.get("сезон"),
            team=stats_raw.get("команда"),
            extra_stats=normalized_extra,
            **kwargs
        )

    def _extract_main_stats(self) -> Dict[str, Any]:
        out = {}
        tbl = self.soup.select_one("table.stat-table")
        if not tbl: return out
        for row in tbl.select("tr"):
            th, td = row.select_one("th"), row.select_one("td")
            if th and td:
                key = th.get_text(strip=True).lower().replace(" ", "_")
                val = td.get_text(strip=True)
                out[key] = val if key in ("сезон", "команда") else self._safe_int(val)
        return out

# TODO: Добавить UrbanCupTeamParser и PLCHTeamParser по аналогии

# ----------------------------------------------------------------------
# 6. Фабрика парсеров
# ----------------------------------------------------------------------
PARSER_REGISTRY: Dict[str, Dict[str, Type[BaseParser]]] = {
    "plch.ru": {"player": PLCHPlayerParser},
    "urbancup-spb.ru": {"player": UrbanCupPlayerParser},
}

def resolve_parser(url: str) -> Type[BaseParser]:
    parsed = urlparse(url)
    domain = (parsed.hostname or "").replace("www.", "")
    path = parsed.path.lower()
    
    if "/player/" in path:
        kind = "player"
    elif "/team/" in path or "/club/" in path:
        kind = "team"
    else:
        raise ValueError(f"Неподдерживаемый тип URL: {path}")
        
    try:
        return PARSER_REGISTRY[domain][kind]
    except KeyError:
        raise ValueError(f"Нет парсера для домена '{domain}' и типа '{kind}'")

# ----------------------------------------------------------------------
# 7. FastAPI Endpoints
# ----------------------------------------------------------------------
app = FastAPI(title="Fballer Stats Collector API")

class CollectRequest(BaseModel):
    url: HttpUrl

@app.post("/collect")
def collect_stats(req: CollectRequest):
    """Основной эндпоинт по ТЗ: принимает ссылку, возвращает нормализованный JSON"""
    url_str = str(req.url)
    
    # 1. Проверяем кэш
    cached = cache.get(url_str)
    if cached:
        return cached
    
    # 2. Парсим
    try:
        ParserClass = resolve_parser(url_str)
        parser = ParserClass(url_str)
        result = asdict(parser.parse())
        
        # 3. Сохраняем в кэш и возвращаем
        cache.set(url_str, result)
        return result
        
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        log.exception(f"Parsing failed for {url_str}")
        raise HTTPException(status_code=500, detail=f"Ошибка парсинга: {str(exc)}")

@app.get("/health")
def health_check():
    return {"status": "ok", "llm": settings.llm_provider or "disabled"}

if __name__ == "__main__":
    log.info(f"Starting Fballer Collector | LLM: {settings.llm_provider or 'none'}")
    uvicorn.run(app, host="0.0.0.0", port=8000)