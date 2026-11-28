"""KMA 호출 장애 대응(예외 처리 · 캐시 폴백 · 서킷 브레이커 · DB 미적재) 회귀 테스트.

실행 (프로젝트 루트):
    py -m unittest discover -s tests -v

- 외부 네트워크를 쓰지 않는다: requests.get 을 mock.
- 운영 DB(backend/weather_logs.db)를 건드리지 않는다: database.DB_PATH 를 임시 파일로 패치.
- TestClient 를 쓰지 않으므로 lifespan 자동 수집 루프는 돌지 않는다.
- 실제 인증키 대신 가짜 키를 주입한다.
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import quote, quote_plus

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import database as db  # noqa: E402
from backend import main  # noqa: E402

FAKE_KEY = "FAKE+test/KEY==0123456789abcdef"  # URL 인코딩 시 모양이 바뀌는 문자 포함


# ---------------------------------------------------------------------------
# 가짜 응답 헬퍼
# ---------------------------------------------------------------------------
def make_response(status: int = 200, body=None, text: str | None = None,
                  content_type: str = "application/json;charset=UTF-8") -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.headers["Content-Type"] = content_type
    r.encoding = "utf-8"
    raw = text if text is not None else json.dumps(body, ensure_ascii=False)
    r._content = raw.encode("utf-8")
    return r


def kma_json(items, code: str = "00", msg: str = "NORMAL_SERVICE") -> dict:
    return {"response": {"header": {"resultCode": code, "resultMsg": msg},
                         "body": {"dataType": "JSON", "items": items}}}


def ncst_items(t1h="8.8", reh="44", wsd="5.1", pty="0", rn1="0") -> dict:
    vals = {"T1H": t1h, "REH": reh, "WSD": wsd, "PTY": pty, "RN1": rn1}
    return {"item": [{"category": k, "obsrValue": v, "nx": 55, "ny": 127} for k, v in vals.items()]}


def fcst_items(sky="1") -> dict:
    now = datetime.now(main.KST)
    return {"item": [
        {"category": "SKY", "fcstDate": now.strftime("%Y%m%d"), "fcstTime": f"{(now.hour + 2) % 24:02d}00", "fcstValue": "4"},
        {"category": "SKY", "fcstDate": now.strftime("%Y%m%d"), "fcstTime": f"{(now.hour + 1) % 24:02d}00", "fcstValue": sky},
        {"category": "T1H", "fcstDate": now.strftime("%Y%m%d"), "fcstTime": "0000", "fcstValue": "3"},
    ]}


def router(ncst=None, fcst=None):
    """URL 별 응답 생성 side_effect. ncst/fcst 는 Response 또는 예외 또는 callable."""
    ncst = ncst if ncst is not None else (lambda: make_response(body=kma_json(ncst_items())))
    fcst = fcst if fcst is not None else (lambda: make_response(body=kma_json(fcst_items())))

    def _get(url, params=None, timeout=None):
        target = ncst if url.endswith("getUltraSrtNcst") else fcst
        if isinstance(target, BaseException):
            raise target
        return target() if callable(target) else target
    return _get


XML_KEY_ERROR = """<OpenAPI_ServiceResponse>
  <cmmMsgHeader>
    <errMsg>SERVICE ERROR</errMsg>
    <returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>
    <returnReasonCode>30</returnReasonCode>
  </cmmMsgHeader>
</OpenAPI_ServiceResponse>"""

XML_QUOTA_ERROR = XML_KEY_ERROR.replace("SERVICE_KEY_IS_NOT_REGISTERED_ERROR",
                                        "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR").replace(">30<", ">22<")


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


# ---------------------------------------------------------------------------
# 공통 픽스처
# ---------------------------------------------------------------------------
class KmaTestCase(unittest.TestCase):
    def setUp(self):
        main.reset_kma_state()
        self._tmp = tempfile.TemporaryDirectory()
        patches = [
            mock.patch.object(db, "DB_PATH", Path(self._tmp.name) / "test_weather_logs.db"),
            mock.patch.object(main, "KMA_SERVICE_KEY", FAKE_KEY),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.logs = _ListHandler()
        main.logger.addHandler(self.logs)
        self._old_level = main.logger.level
        main.logger.setLevel(logging.DEBUG)

    def tearDown(self):
        main.logger.removeHandler(self.logs)
        main.logger.setLevel(self._old_level)
        main.reset_kma_state()
        self._tmp.cleanup()

    def get_weather(self, **routes):
        with mock.patch("backend.main.requests.get", side_effect=router(**routes)) as m:
            w = main.get_current_weather()
        return w, m

    def assert_key_not_leaked(self, *texts):
        variants = {FAKE_KEY, quote(FAKE_KEY, safe=""), quote_plus(FAKE_KEY)}
        for t in list(texts) + self.logs.messages:
            for v in variants:
                self.assertNotIn(v, str(t))

    def assert_mock(self, w):
        self.assertEqual(w.source, main.MOCK_SOURCE)
        self.assertFalse(w.stale)
        self.assertTrue(w.fallback_reason)


# ---------------------------------------------------------------------------
# 1. 정상 응답
# ---------------------------------------------------------------------------
class TestNormal(KmaTestCase):
    def test_normal_json_parsed(self):
        w, _ = self.get_weather()
        self.assertEqual(w.source, main.KMA_SOURCE)
        self.assertEqual(w.temperature, 8.8)
        self.assertEqual(w.humidity, 44.0)
        self.assertEqual(w.wind_speed, 5.1)
        self.assertEqual(w.sky, "맑음")            # 가장 가까운 시각 SKY=1
        self.assertEqual(w.condition, "맑음")
        self.assertEqual(w.precipitation_type, "없음")
        self.assertFalse(w.stale)
        self.assertIsNone(w.fallback_reason)
        self.assertIsNone(w.cached_at)
        self.assertTrue(w.trend)

    def test_single_item_dict_is_accepted(self):
        single = {"item": {"category": "T1H", "obsrValue": "1.5"}}
        w, _ = self.get_weather(ncst=lambda: make_response(body=kma_json(single)))
        self.assertEqual(w.source, main.KMA_SOURCE)
        self.assertEqual(w.temperature, 1.5)

    def test_precipitation_overrides_sky(self):
        w, _ = self.get_weather(ncst=lambda: make_response(body=kma_json(ncst_items(pty="1"))))
        self.assertEqual(w.condition, "비")


# ---------------------------------------------------------------------------
# 2. 각종 장애 → 예외 없이 처리 (캐시 없으므로 mock)
# ---------------------------------------------------------------------------
class TestFailuresWithoutCache(KmaTestCase):
    def test_http_403(self):
        w, _ = self.get_weather(ncst=lambda: make_response(403, text="Forbidden", content_type="text/plain"))
        self.assert_mock(w)
        self.assertIn("인증키 오류", w.fallback_reason)
        self.assertIn("403", w.fallback_reason)

    def test_http_401_and_500(self):
        w, _ = self.get_weather(ncst=lambda: make_response(401, text="Unauthorized", content_type="text/plain"))
        self.assert_mock(w)
        main.reset_kma_state()
        w, _ = self.get_weather(ncst=lambda: make_response(500, text="<html>Internal</html>", content_type="text/html"))
        self.assert_mock(w)
        self.assertIn("500", w.fallback_reason)

    def test_xml_key_error_on_200(self):
        w, _ = self.get_weather(ncst=lambda: make_response(200, text=XML_KEY_ERROR, content_type="text/xml"))
        self.assert_mock(w)
        self.assertIn("SERVICE_KEY_IS_NOT_REGISTERED_ERROR", w.fallback_reason)

    def test_xml_quota_error_on_200(self):
        w, _ = self.get_weather(ncst=lambda: make_response(200, text=XML_QUOTA_ERROR, content_type="text/xml"))
        self.assert_mock(w)
        self.assertIn("호출 한도 초과", w.fallback_reason)

    def test_html_gateway_page(self):
        w, _ = self.get_weather(ncst=lambda: make_response(200, text="<html><body>Bad Gateway</body></html>",
                                                           content_type="text/html"))
        self.assert_mock(w)
        self.assertIn("응답 형식 오류", w.fallback_reason)

    def test_timeout(self):
        w, _ = self.get_weather(ncst=requests.Timeout("read timed out"))
        self.assert_mock(w)
        self.assertIn("timeout", w.fallback_reason)

    def test_connection_error(self):
        w, _ = self.get_weather(ncst=requests.ConnectionError("Max retries exceeded"))
        self.assert_mock(w)
        self.assertIn("네트워크 오류", w.fallback_reason)

    def test_result_code_22(self):
        body = kma_json({}, code="22", msg="LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR")
        w, _ = self.get_weather(ncst=lambda: make_response(body=body))
        self.assert_mock(w)
        self.assertIn("호출 한도 초과", w.fallback_reason)

    def test_result_code_03_and_10(self):
        for code, label in (("03", "자료 없음"), ("10", "요청 파라미터 오류")):
            main.reset_kma_state()
            w, m = self.get_weather(ncst=lambda c=code: make_response(body=kma_json({}, code=c, msg="X")))
            self.assert_mock(w)
            self.assertIn(label, w.fallback_reason)
            self.assertEqual(m.call_count, 2)  # 현재 시각 + 한 시간 전 재시도 (SKY 호출은 하지 않음)

    def test_non_numeric_values(self):
        w, _ = self.get_weather(ncst=lambda: make_response(body=kma_json(ncst_items(t1h="강수없음"))))
        self.assert_mock(w)
        self.assertIn("T1H", w.fallback_reason)

    def test_non_numeric_secondary_values_become_none(self):
        w, _ = self.get_weather(ncst=lambda: make_response(
            body=kma_json(ncst_items(reh="-999", wsd="NaN", rn1="강수없음"))))
        self.assertEqual(w.source, main.KMA_SOURCE)
        self.assertIsNone(w.humidity)
        self.assertIsNone(w.wind_speed)
        self.assertIsNone(w.rain_1h)

    def test_empty_items_variants(self):
        for items in ({}, "", None, {"item": []}, {"item": [{"foo": 1}]}):
            main.reset_kma_state()
            w, _ = self.get_weather(ncst=lambda it=items: make_response(body=kma_json(it)))
            self.assert_mock(w)

    def test_broken_structure(self):
        for body in ({}, {"response": None}, [], {"response": {"header": "x"}}):
            main.reset_kma_state()
            w, _ = self.get_weather(ncst=lambda b=body: make_response(body=b))
            self.assert_mock(w)

    def test_no_key(self):
        with mock.patch.object(main, "KMA_SERVICE_KEY", ""), \
                mock.patch("backend.main.requests.get") as m:
            w = main.get_current_weather()
        self.assert_mock(w)
        m.assert_not_called()

    def test_unexpected_exception_does_not_raise(self):
        w, _ = self.get_weather(ncst=RuntimeError("boom"))
        self.assert_mock(w)
        self.assertIn("RuntimeError", w.fallback_reason)


# ---------------------------------------------------------------------------
# 3. SKY / 트렌드 부분 실패
# ---------------------------------------------------------------------------
class TestPartialFailures(KmaTestCase):
    def test_sky_failure_is_not_fatal(self):
        w, _ = self.get_weather(fcst=lambda: make_response(403, text="Forbidden"))
        # SKY 호출이 403 이어도 실황은 정상 → KMA 데이터, condition 은 실황 기준
        self.assertEqual(w.source, main.KMA_SOURCE)
        self.assertFalse(w.stale)
        self.assertIsNone(w.sky)
        self.assertEqual(w.condition, "강수없음")

    def test_sky_malformed_items(self):
        bad = {"item": [{"category": "SKY"}, {"category": "SKY", "fcstValue": "3"}]}
        w, _ = self.get_weather(fcst=lambda: make_response(body=kma_json(bad)))
        self.assertEqual(w.source, main.KMA_SOURCE)
        self.assertEqual(w.sky, "구름많음")

    def test_trend_partial_result(self):
        latest = datetime(2026, 11, 28, 5, 0, tzinfo=main.KST)

        def _get(url, params=None, timeout=None):
            if params["base_time"] in ("0100", "0300"):
                raise requests.Timeout("slow")
            return make_response(body=kma_json(ncst_items(t1h=str(int(params["base_time"][:2])))))

        with mock.patch("backend.main.requests.get", side_effect=_get):
            trend = main.fetch_kma_today_trend(latest)
        self.assertEqual([p.time for p in trend], ["00:00", "02:00", "04:00", "05:00"])


# ---------------------------------------------------------------------------
# 4. 캐시 폴백
# ---------------------------------------------------------------------------
class TestCacheFallback(KmaTestCase):
    def test_success_then_failure_returns_stale_cache(self):
        ok, _ = self.get_weather()
        self.assertFalse(ok.stale)
        with main._ncst_lock:
            main._ncst_cache.clear()  # 시각별 캐시를 비워 실제 재호출이 일어나게
        w, _ = self.get_weather(ncst=requests.Timeout("down"))
        self.assertTrue(w.stale)
        self.assertEqual(w.source, main.KMA_SOURCE)  # source 는 바꾸지 않음
        self.assertEqual(w.temperature, ok.temperature)
        self.assertEqual(w.observed_at, ok.observed_at)
        self.assertTrue(w.fallback_reason)
        self.assertIsNotNone(w.cached_at)
        self.assertIsNone(w.stored_log_id)

    def test_cache_is_not_mutated_by_callers(self):
        ok, _ = self.get_weather()
        ok.stored_log_id = 999
        ok.temperature = -50
        with main._ncst_lock:
            main._ncst_cache.clear()
        w, _ = self.get_weather(ncst=requests.ConnectionError("down"))
        self.assertTrue(w.stale)
        self.assertEqual(w.temperature, 8.8)
        self.assertIsNone(w.stored_log_id)

    def test_expired_cache_falls_back_to_mock(self):
        self.get_weather()
        with main._ncst_lock:
            main._ncst_cache.clear()
        with mock.patch.object(main, "KMA_CACHE_MAX_AGE_SECONDS", -1):
            w, _ = self.get_weather(ncst=requests.Timeout("down"))
        self.assert_mock(w)

    def test_old_observation_expires(self):
        old = main.mock_weather().model_copy(update={
            "source": main.KMA_SOURCE,
            "observed_at": (datetime.now(main.KST) - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M"),
        })
        main._remember(old)
        w, _ = self.get_weather(ncst=requests.Timeout("down"))
        self.assert_mock(w)

    def test_no_cache_and_empty_db_gives_mock(self):
        w, _ = self.get_weather(ncst=requests.Timeout("down"))
        self.assert_mock(w)

    def test_restore_from_db_after_restart(self):
        base = main.latest_ncst_base(datetime.now(main.KST))
        ts = base.isoformat(timespec="seconds")
        prev = (base - timedelta(hours=1)).isoformat(timespec="seconds")
        db.insert_log_if_new(6.5, "흐림", prev)
        db.insert_log_if_new(7.1, "맑음", ts)
        db.insert_log(99.0, "수동", base.replace(minute=13, second=12).isoformat(timespec="seconds"))  # 비정시 → 무시
        w, _ = self.get_weather(ncst=requests.Timeout("down"))
        self.assertTrue(w.stale)
        self.assertEqual(w.source, main.KMA_SOURCE)
        self.assertEqual(w.temperature, 7.1)
        self.assertEqual(w.condition, "맑음")
        self.assertEqual(w.observed_at, base.strftime("%Y-%m-%d %H:%M"))
        self.assertNotIn(99.0, [p.temperature for p in w.trend])
        self.assertEqual(db.count_logs(), 3)  # 복원은 읽기 전용


# ---------------------------------------------------------------------------
# 5. 서킷 브레이커
# ---------------------------------------------------------------------------
class TestCircuitBreaker(KmaTestCase):
    def test_auth_error_opens_circuit(self):
        w, m = self.get_weather(ncst=lambda: make_response(403, text="Forbidden"))
        self.assert_mock(w)
        self.assertEqual(m.call_count, 1)  # 403 은 한 시간 전 재시도도 하지 않음
        w2, m2 = self.get_weather()
        m2.assert_not_called()             # 쿨다운 동안 호출 생략
        self.assert_mock(w2)
        self.assertIn("호출 중단", w2.fallback_reason)

    def test_quota_error_opens_circuit_and_uses_cache(self):
        self.get_weather()
        with main._ncst_lock:
            main._ncst_cache.clear()
        body = kma_json({}, code="22", msg="LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR")
        w, _ = self.get_weather(ncst=lambda: make_response(body=body))
        self.assertTrue(w.stale)
        w2, m2 = self.get_weather()
        m2.assert_not_called()
        self.assertTrue(w2.stale)

    def test_circuit_expires(self):
        with mock.patch.object(main, "KMA_CIRCUIT_SECONDS", 0):
            self.get_weather(ncst=lambda: make_response(403, text="Forbidden"))
        w, m = self.get_weather()
        self.assertGreater(m.call_count, 0)
        self.assertEqual(w.source, main.KMA_SOURCE)
        self.assertFalse(w.stale)

    def test_transient_error_does_not_open_circuit(self):
        self.get_weather(ncst=requests.Timeout("slow"))
        w, m = self.get_weather()
        self.assertGreater(m.call_count, 0)
        self.assertEqual(w.source, main.KMA_SOURCE)


# ---------------------------------------------------------------------------
# 6. DB 적재 정책
# ---------------------------------------------------------------------------
class TestStorePolicy(KmaTestCase):
    def test_live_kma_is_stored_once(self):
        w, _ = self.get_weather()
        first = main.store_weather(w)
        self.assertIsNotNone(first)
        self.assertIsNone(main.store_weather(w))  # 같은 관측 시각 중복 방지
        self.assertEqual(db.count_logs(), 1)

    def test_stale_is_not_stored(self):
        self.get_weather()
        with main._ncst_lock:
            main._ncst_cache.clear()
        w, _ = self.get_weather(ncst=requests.Timeout("down"))
        self.assertTrue(w.stale)
        self.assertIsNone(main.store_weather(w))
        self.assertEqual(db.count_logs(), 0)

    def test_mock_is_not_stored(self):
        w, _ = self.get_weather(ncst=requests.Timeout("down"))
        self.assert_mock(w)
        self.assertIsNone(main.store_weather(w))
        self.assertEqual(db.count_logs(), 0)

    def test_api_weather_does_not_store_fallback(self):
        with mock.patch("backend.main.requests.get", side_effect=router(ncst=requests.Timeout("down"))):
            w = main.api_weather()
        self.assertIsNone(w.stored_log_id)
        self.assertEqual(db.count_logs(), 0)

    def test_manual_auto_log_rejects_mock(self):
        with mock.patch("backend.main.requests.get", side_effect=router(ncst=requests.Timeout("down"))):
            with self.assertRaises(main.HTTPException) as ctx:
                main.api_create_log(None)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(db.count_logs(), 0)

    def test_timestamp_format_kept(self):
        w, _ = self.get_weather()
        main.store_weather(w)
        ts = db.list_logs(1)[0]["timestamp"]
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2}T\d{2}:00:00\+09:00$")


# ---------------------------------------------------------------------------
# 7. 인증키 비노출
# ---------------------------------------------------------------------------
class TestKeyMasking(KmaTestCase):
    def leaky_url(self):
        return (f"{main.KMA_NCST_URL}?serviceKey={quote(FAKE_KEY, safe='')}&pageNo=1"
                f" raw={FAKE_KEY} plus={quote_plus(FAKE_KEY)}")

    def test_key_not_in_logs_or_reason_on_connection_error(self):
        w, _ = self.get_weather(ncst=requests.ConnectionError(f"Max retries exceeded with url: {self.leaky_url()}"))
        self.assert_key_not_leaked(w.fallback_reason, w.model_dump_json())

    def test_key_not_in_logs_on_timeout(self):
        w, _ = self.get_weather(ncst=requests.ReadTimeout(f"Read timed out. url: {self.leaky_url()}"))
        self.assert_key_not_leaked(w.fallback_reason)

    def test_key_not_echoed_from_error_body(self):
        body_text = f"<html>error for {self.leaky_url()}</html>"
        w, _ = self.get_weather(ncst=lambda: make_response(200, text=body_text, content_type="text/html"))
        self.assert_key_not_leaked(w.fallback_reason)
        w, _ = self.get_weather(ncst=lambda: make_response(
            body=kma_json({}, code="99", msg=f"bad key {FAKE_KEY}")))
        self.assert_key_not_leaked(w.fallback_reason)

    def test_key_not_in_unexpected_exception_log(self):
        w, _ = self.get_weather(ncst=RuntimeError(f"boom {self.leaky_url()}"))
        self.assert_key_not_leaked(w.fallback_reason)

    def test_kma_error_str_is_masked(self):
        with mock.patch("backend.main.requests.get",
                        side_effect=requests.ConnectionError(self.leaky_url())):
            with self.assertRaises(main.KmaError) as ctx:
                main._kma_request(main.KMA_NCST_URL, datetime.now(main.KST), "0000", 20)
        self.assert_key_not_leaked(str(ctx.exception), repr(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)  # 원본 예외(URL 포함) 체인 제거

    def test_mask_helper(self):
        masked = main._mask(self.leaky_url())
        self.assert_key_not_leaked(masked)
        self.assertIn("serviceKey=***", masked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
