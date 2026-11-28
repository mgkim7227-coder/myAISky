"""myAISky 환율 자동 수집 모듈.

데이터 소스 (우선순위):
    1) 한국수출입은행 환율 Open API (KOREAEXIM_API_KEY 설정 시) - 영업일 11시 무렵 고시, 매매기준율·TTB·TTS
    2) Frankfurter (ECB 기준, 키 불필요) - 키가 없거나 수출입은행 장애 시 대체

- 저장: backend/weather_logs.db 의 exchange_rates 테이블, (date, currency) 유일 → 하루 한 번만 저장
- 수출입은행 값이 대체 소스 값을 덮어쓸 수 있지만 반대는 불가
- 주말·공휴일·고시 전에는 데이터가 비므로 최근 영업일까지 거슬러 올라가 조회
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from backend import database as db

logger = logging.getLogger("myaisky.fx")
KST = timezone(timedelta(hours=9))

KOREAEXIM_URL = "https://oapi.koreaexim.go.kr/site/program/financial/exchangeJSON"
FRANKFURTER_URL = "https://api.frankfurter.dev/v1"
SOURCE_KOREAEXIM = "KOREAEXIM"
SOURCE_FRANKFURTER = "FRANKFURTER"
SOURCE_LABELS = {SOURCE_KOREAEXIM: "한국수출입은행", SOURCE_FRANKFURTER: "Frankfurter (ECB)"}

HTTP_TIMEOUT = 10
LOOKBACK_DAYS = 7          # 최근 영업일 탐색 범위
BACKFILL_DAYS = 30         # 최초 실행 시 채울 과거 기간
FX_COLLECT_SECONDS = int(os.getenv("FX_COLLECT_SECONDS", "3600"))  # 서버 내 수집 주기 (1시간)

# 추적 통화: 표시 코드 → (수출입은행 cur_unit, 고시 단위, 한글명)
CURRENCIES: Dict[str, tuple] = {
    "USD": ("USD", 1, "미국 달러"),
    "JPY": ("JPY(100)", 100, "일본 엔"),
    "EUR": ("EUR", 1, "유로"),
    "CNY": ("CNH", 1, "중국 위안"),
    "GBP": ("GBP", 1, "영국 파운드"),
}
_EXIM_TO_CODE = {v[0]: k for k, v in CURRENCIES.items()}

SCHEMA = """
CREATE TABLE IF NOT EXISTS exchange_rates (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    date         TEXT NOT NULL,              -- 고시일 YYYY-MM-DD
    currency     TEXT NOT NULL,              -- USD, JPY, EUR, CNY, GBP
    unit         INTEGER NOT NULL DEFAULT 1, -- JPY 는 100엔 기준
    base_rate    REAL NOT NULL,              -- 매매기준율 (원)
    ttb          REAL,                       -- 송금 받을 때
    tts          REAL,                       -- 송금 보낼 때
    source       TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    UNIQUE(date, currency)
);
CREATE INDEX IF NOT EXISTS idx_exchange_rates_currency_date ON exchange_rates(currency, date);
"""


def _api_key() -> str:
    return os.getenv("KOREAEXIM_API_KEY", "").strip()


class FxError(Exception):
    pass


# ---------------------------------------------------------------------------
# 데이터 소스
# ---------------------------------------------------------------------------
def _num(value) -> Optional[float]:
    """수출입은행 응답의 '1,385.5' 같은 문자열을 숫자로."""
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def fetch_koreaexim(day: date) -> List[dict]:
    """수출입은행 특정 일자 환율. 비영업일·고시 전이면 빈 리스트."""
    params = {"authkey": _api_key(), "searchdate": day.strftime("%Y%m%d"), "data": "AP01"}
    try:
        res = requests.get(KOREAEXIM_URL, params=params, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        items = res.json()
    except (requests.RequestException, ValueError) as e:
        raise FxError(f"수출입은행 요청 실패: {type(e).__name__}") from None

    if not items:
        return []
    result = items[0].get("result")
    if result == 3:
        raise FxError("수출입은행 인증키 오류 (result=3)")
    if result == 4:
        raise FxError("수출입은행 일일 호출 한도 초과 (result=4)")
    if result != 1:
        raise FxError(f"수출입은행 응답 오류 (result={result})")

    rows = []
    for it in items:
        code = _EXIM_TO_CODE.get(it.get("cur_unit"))
        base = _num(it.get("deal_bas_r"))
        if code and base:
            rows.append({
                "date": day.isoformat(), "currency": code, "unit": CURRENCIES[code][1],
                "base_rate": base, "ttb": _num(it.get("ttb")), "tts": _num(it.get("tts")),
                "source": SOURCE_KOREAEXIM,
            })
    return rows


def _frankfurter_rows(day_str: str, rates: dict) -> List[dict]:
    """Frankfurter 의 '1원 = x 외화' 를 '외화 1단위(엔 100) = y원' 으로 변환."""
    rows = []
    for code, (_, unit, _) in CURRENCIES.items():
        per_krw = rates.get(code)
        if per_krw:
            rows.append({
                "date": day_str, "currency": code, "unit": unit,
                "base_rate": round(unit / per_krw, 2), "ttb": None, "tts": None,
                "source": SOURCE_FRANKFURTER,
            })
    return rows


def fetch_frankfurter_latest() -> List[dict]:
    try:
        res = requests.get(f"{FRANKFURTER_URL}/latest",
                           params={"from": "KRW", "to": ",".join(CURRENCIES)}, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        data = res.json()
        return _frankfurter_rows(data["date"], data["rates"])
    except (requests.RequestException, ValueError, KeyError) as e:
        raise FxError(f"Frankfurter 요청 실패: {type(e).__name__}") from None


def fetch_frankfurter_range(start: date, end: date) -> List[dict]:
    try:
        res = requests.get(f"{FRANKFURTER_URL}/{start.isoformat()}..{end.isoformat()}",
                           params={"from": "KRW", "to": ",".join(CURRENCIES)}, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        data = res.json()["rates"]
    except (requests.RequestException, ValueError, KeyError) as e:
        raise FxError(f"Frankfurter 기간 조회 실패: {type(e).__name__}") from None
    rows = []
    for day_str, rates in sorted(data.items()):
        rows.extend(_frankfurter_rows(day_str, rates))
    return rows


def fetch_latest() -> List[dict]:
    """가장 최근 고시 환율. 수출입은행(최근 영업일 탐색) → 실패 시 Frankfurter."""
    if _api_key():
        today = datetime.now(KST).date()
        try:
            for back in range(LOOKBACK_DAYS):
                rows = fetch_koreaexim(today - timedelta(days=back))
                if rows:
                    return rows
            logger.warning("수출입은행: 최근 %d일 고시 데이터 없음", LOOKBACK_DAYS)
        except FxError as e:
            logger.warning("%s → Frankfurter 로 대체", e)
    return fetch_frankfurter_latest()


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------
def init_fx_db() -> None:
    with db.get_conn() as conn:
        conn.executescript(SCHEMA)


def save_rates(rows: List[dict]) -> int:
    """(date, currency) 기준 저장. 새로 들어가거나 수출입은행 값으로 갱신된 행 수 반환."""
    if not rows:
        return 0
    now = datetime.now(KST).isoformat(timespec="seconds")
    changed = 0
    with db.get_conn() as conn:
        for r in rows:
            cur = conn.execute(
                """
                INSERT INTO exchange_rates (date, currency, unit, base_rate, ttb, tts, source, collected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, currency) DO UPDATE SET
                    unit = excluded.unit, base_rate = excluded.base_rate, ttb = excluded.ttb,
                    tts = excluded.tts, source = excluded.source, collected_at = excluded.collected_at
                WHERE exchange_rates.source != ? AND excluded.source = ?
                """,
                (r["date"], r["currency"], r["unit"], r["base_rate"], r["ttb"], r["tts"], r["source"], now,
                 SOURCE_KOREAEXIM, SOURCE_KOREAEXIM),
            )
            changed += cur.rowcount
    return changed


def count_dates() -> int:
    with db.get_conn() as conn:
        return conn.execute("SELECT COUNT(DISTINCT date) FROM exchange_rates").fetchone()[0]


def latest_two_dates() -> List[str]:
    with db.get_conn() as conn:
        rows = conn.execute("SELECT DISTINCT date FROM exchange_rates ORDER BY date DESC LIMIT 2").fetchall()
    return [r[0] for r in rows]


def rates_on(day: str) -> Dict[str, dict]:
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT date, currency, unit, base_rate, ttb, tts, source, collected_at "
            "FROM exchange_rates WHERE date = ?", (day,)).fetchall()
    return {r["currency"]: dict(r) for r in rows}


def history(currency: str, days: int) -> List[dict]:
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT date, base_rate, source FROM exchange_rates WHERE currency = ? "
            "ORDER BY date DESC LIMIT ?", (currency, days)).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------------------------------------------------------------------------
# 수집 작업
# ---------------------------------------------------------------------------
def backfill(days: int = BACKFILL_DAYS) -> int:
    """과거 기간 채우기. 수출입은행 키가 있으면 일자별 조회, 없으면 Frankfurter 기간 조회 1회."""
    end = datetime.now(KST).date()
    start = end - timedelta(days=days)
    if _api_key():
        saved = 0
        try:
            for i in range(days + 1):
                saved += save_rates(fetch_koreaexim(start + timedelta(days=i)))
            return saved
        except FxError as e:
            logger.warning("수출입은행 백필 중단: %s → Frankfurter 로 대체", e)
    return save_rates(fetch_frankfurter_range(start, end))


def collect_once() -> dict:
    """최신 환율 1회 수집·저장 (서버 루프, 수동 버튼, 작업 스케줄러 공용)."""
    init_fx_db()
    backfilled = backfill() if count_dates() < 2 else 0
    rows = fetch_latest()
    saved = save_rates(rows)
    result = {
        "date": rows[0]["date"] if rows else None,
        "source": rows[0]["source"] if rows else None,
        "fetched": len(rows),
        "saved": saved,
        "backfilled": backfilled,
    }
    logger.info("fx collect: %s", result)
    return result


async def fx_collect_loop() -> None:
    """서버가 떠 있는 동안 1시간마다 확인. 같은 날짜는 중복 저장되지 않는다."""
    while True:
        try:
            await asyncio.to_thread(collect_once)
        except Exception:
            logger.exception("fx collect failed")
        await asyncio.sleep(FX_COLLECT_SECONDS)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class RateItem(BaseModel):
    currency: str
    name: str
    unit: int
    base_rate: float
    ttb: Optional[float]
    tts: Optional[float]
    change: Optional[float]       # 전 영업일 대비 (원)
    change_pct: Optional[float]   # 전 영업일 대비 (%)


class RatesToday(BaseModel):
    date: Optional[str]
    previous_date: Optional[str]
    source: Optional[str]
    source_label: Optional[str]
    collected_at: Optional[str]
    items: List[RateItem]


class HistoryPoint(BaseModel):
    date: str
    base_rate: float


class RatesHistory(BaseModel):
    currency: str
    unit: int
    points: List[HistoryPoint]


router = APIRouter(prefix="/api/rates", tags=["exchange-rates"])


@router.get("/today", response_model=RatesToday)
def api_rates_today() -> RatesToday:
    """가장 최근 고시일 환율과 전 영업일 대비 변동."""
    dates = latest_two_dates()
    if not dates:
        return RatesToday(date=None, previous_date=None, source=None, source_label=None, collected_at=None, items=[])
    cur = rates_on(dates[0])
    prev = rates_on(dates[1]) if len(dates) > 1 else {}
    items = []
    for code, (_, _, name) in CURRENCIES.items():
        r = cur.get(code)
        if not r:
            continue
        p = prev.get(code)
        change = round(r["base_rate"] - p["base_rate"], 2) if p else None
        pct = round(change / p["base_rate"] * 100, 2) if p else None
        items.append(RateItem(currency=code, name=name, unit=r["unit"], base_rate=r["base_rate"],
                              ttb=r["ttb"], tts=r["tts"], change=change, change_pct=pct))
    any_row = next(iter(cur.values()))
    return RatesToday(
        date=dates[0], previous_date=dates[1] if len(dates) > 1 else None,
        source=any_row["source"], source_label=SOURCE_LABELS.get(any_row["source"]),
        collected_at=max(r["collected_at"] for r in cur.values()), items=items,
    )


@router.get("/history", response_model=RatesHistory)
def api_rates_history(
    currency: str = Query("USD", description="USD, JPY, EUR, CNY, GBP"),
    days: int = Query(30, ge=2, le=365),
) -> RatesHistory:
    code = currency.upper()
    if code not in CURRENCIES:
        raise HTTPException(status_code=400, detail=f"지원 통화: {', '.join(CURRENCIES)}")
    return RatesHistory(currency=code, unit=CURRENCIES[code][1],
                        points=[HistoryPoint(**p) for p in history(code, days)])


@router.post("/collect")
def api_rates_collect() -> dict:
    """수동 수집 (대시보드 '환율 수집' 버튼)."""
    try:
        return collect_once()
    except FxError as e:
        raise HTTPException(status_code=502, detail=str(e))
