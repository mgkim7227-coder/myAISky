"""myAISky SQLite 적재 허브.

- DB 파일: backend/weather_logs.db (최초 실행 시 자동 생성)
- 테이블: weather_logs(id, temperature, condition, timestamp)
- 모든 쿼리는 파라미터 바인딩(?)을 사용해 SQL 인젝션을 방지한다.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, List, Optional

DB_PATH = Path(__file__).resolve().parent / "weather_logs.db"
KST = timezone(timedelta(hours=9))

SCHEMA = """
CREATE TABLE IF NOT EXISTS weather_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    temperature REAL,
    condition   TEXT    NOT NULL,
    timestamp   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_weather_logs_timestamp ON weather_logs(timestamp);
"""


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """요청마다 연결을 열고, 성공 시 commit / 예외 시 rollback 후 닫는다."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """DB 파일과 테이블이 없으면 생성한다."""
    with get_conn() as conn:
        conn.executescript(SCHEMA)


def insert_log(temperature: Optional[float], condition: str, timestamp: Optional[str] = None) -> dict:
    ts = timestamp or datetime.now(KST).isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO weather_logs (temperature, condition, timestamp) VALUES (?, ?, ?)",
            (temperature, condition, ts),
        )
        row_id = cur.lastrowid
    return {"id": row_id, "temperature": temperature, "condition": condition, "timestamp": ts}


def insert_log_if_new(temperature: Optional[float], condition: str, timestamp: str) -> Optional[int]:
    """같은 timestamp(관측 시각)가 없을 때만 INSERT 하고 새 id 반환, 이미 있으면 None."""
    with get_conn() as conn:
        exists = conn.execute(
            "SELECT 1 FROM weather_logs WHERE timestamp = ? LIMIT 1", (timestamp,)
        ).fetchone()
        if exists:
            return None
        cur = conn.execute(
            "INSERT INTO weather_logs (temperature, condition, timestamp) VALUES (?, ?, ?)",
            (temperature, condition, timestamp),
        )
        return cur.lastrowid


def list_logs(limit: int = 20, offset: int = 0) -> List[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


def get_log(log_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs WHERE id = ?",
            (log_id,),
        ).fetchone()
    return dict(row) if row else None


def recent_hourly_logs(limit: int = 24) -> List[dict]:
    """정시 관측(timestamp 가 'YYYY-MM-DDTHH:00:00+09:00') 행만 최신 관측 시각순으로 조회 (읽기 전용).

    store_weather() 가 KMA 실황만 이 형식으로 저장하므로, 서버 재시작 직후 캐시 폴백 복원에 사용한다.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs "
            "WHERE timestamp GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:00:00+09:00' "
            "AND temperature IS NOT NULL "
            "ORDER BY timestamp DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def count_logs() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM weather_logs").fetchone()[0]
