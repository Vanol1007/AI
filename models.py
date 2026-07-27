# models.py

from __future__ import annotations
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field

class SourceInfo(BaseModel):
    name: str = "Unknown"
    url: str
    domain: str

class EntityInfo(BaseModel):
    name: Optional[str] = None
    birth_date: Optional[str] = None
    age: Optional[int] = None
    position: Optional[str] = None
    current_team: Optional[str] = None
    city: Optional[str] = None
    country: Optional[str] = None
    number: Optional[int] = None

class SummaryStats(BaseModel):
    matches: Optional[int] = None
    goals: Optional[int] = None
    assists: Optional[int] = None
    yellow_cards: Optional[int] = None
    red_cards: Optional[int] = None
    wins: Optional[int] = None
    draws: Optional[int] = None
    losses: Optional[int] = None
    goals_for: Optional[int] = None
    goals_against: Optional[int] = None
    points: Optional[int] = None

class SeasonStats(BaseModel):
    name: str = "Unknown"
    team: str = "Unknown"
    matches: int = 0
    wins: Optional[int] = None  # <-- Сделано Optional
    draws: Optional[int] = None  # <-- Сделано Optional
    losses: Optional[int] = None  # <-- Сделано Optional
    goals: int = 0
    assists: int = 0
    yellow_cards: Optional[int] = None
    red_cards: Optional[int] = None
    rating: Optional[float] = None

class MatchStats(BaseModel):
    tournament: str = "Unknown"
    date: Optional[str] = None
    team: Optional[str] = None
    opponent: str = "Unknown"
    score: str = "0-0"
    goals: int = 0
    assists: int = 0
    minutes: Optional[int] = None
    yellow_card: bool = False
    red_card: bool = False

class PlayerBrief(BaseModel):
    name: str = "Unknown"
    number: Optional[int] = None
    position: Optional[str] = None
    goals: Optional[int] = None
    assists: Optional[int] = None

class ConfidenceScore(BaseModel):
    overall: float = 0.0
    summary: float = 0.0
    seasons: float = 0.0
    matches: float = 0.0
    players: float = 0.0

class ErrorInfo(BaseModel):
    code: str
    message: str
    details: Optional[str] = None

class ScrapeResult(BaseModel):
    ok: bool
    type: str
    source: SourceInfo
    entity: Optional[EntityInfo] = None
    summary: Optional[SummaryStats] = None
    seasons: List[SeasonStats] = []
    matches: List[MatchStats] = []
    players: List[PlayerBrief] = []
    confidence: Optional[ConfidenceScore] = None
    warnings: List[str] = []
    raw: Dict[str, Any] = {}
    error: Optional[ErrorInfo] = None
    retryable: bool = False
    requires_browser_session: bool = False
    parse_time: float = 0.0