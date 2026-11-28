"""서버 없이 환율 1회 수집 (Windows 작업 스케줄러용).

실행 (프로젝트 루트):
    py scripts/collect_fx.py
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# .env 의 KOREAEXIM_API_KEY 등 로드 (이미 설정된 환경변수는 유지)
env_file = ROOT / ".env"
if env_file.exists():
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))

from backend import fx  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(ROOT / "backend" / "fx_collect.log", encoding="utf-8"), logging.StreamHandler()],
)

if __name__ == "__main__":
    try:
        result = fx.collect_once()
        print(f"환율 수집 완료: {result['date']} ({result['source']}) "
              f"수신 {result['fetched']} · 신규 {result['saved']} · 백필 {result['backfilled']}")
    except Exception as e:  # 스케줄러가 실패를 알 수 있도록 종료 코드 1
        logging.exception("환율 수집 실패")
        print(f"환율 수집 실패: {e}")
        sys.exit(1)
