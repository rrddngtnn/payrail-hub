"""Offline unit tests for opt-in Cloudflare JSD beacon parser (chunk A)."""
from __future__ import annotations

import base64
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import cf_jsd_solver  # noqa: E402

EXPECTED_RESULT_KEYS = {
    "ok",
    "enabled",
    "skipped",
    "reason",
    "url",
    "status_code",
    "cf_params",
    "timestamp",
    "age_sec",
    "stale",
    "main_js_url",
    "cookies",
    "error",
}


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("ascii")).decode("ascii")


def test_disabled_default_does_not_call_session(monkeypatch):
    monkeypatch.delenv("PAYRAIL_CF_JSD_ENABLED", raising=False)
    assert cf_jsd_solver.is_cf_jsd_enabled() is False

    class NeverCalledSession:
        def get(self, *args, **kwargs):
            raise AssertionError("session.get must not be called when disabled")

    res = cf_jsd_solver.fetch_cf_beacon(NeverCalledSession(), "https://auth.openai.com/")
    assert set(res.keys()) == EXPECTED_RESULT_KEYS
    assert res["ok"] is False
    assert res["enabled"] is False
    assert res["skipped"] is True
    assert res["reason"] == "disabled"
    assert res["url"] == "https://auth.openai.com/"
    assert res["cf_params"] is None
    assert res["stale"] is False
    assert res["cookies"] == {}
    assert json.dumps(res)  # pure JSON-serializable dict

    for falsy in ("0", "false", "FALSE", "no", "off", ""):
        monkeypatch.setenv("PAYRAIL_CF_JSD_ENABLED", falsy)
        assert cf_jsd_solver.is_cf_jsd_enabled() is False

    for truthy in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("PAYRAIL_CF_JSD_ENABLED", truthy)
        assert cf_jsd_solver.is_cf_jsd_enabled() is True


def test_beacon_regex_parses_js_object_variants():
    ts_b64 = _b64("1764460800.000000")

    # Standard Cloudflare single-quoted unquoted-key format
    html_single = (
        "<html><script>(function(){"
        f"window.__CF$cv$params={{r:'8f1a2b3c4d5e6f70',t:'{ts_b64}',m:'abc\\/def'}};"
        "var a=document.createElement('script');"
        "a.src='/cdn-cgi/challenge-platform/h/b/scripts/jsd/main.js';"
        "})();</script></html>"
    )
    parsed = cf_jsd_solver.parse_cf_cv_params(html_single)
    assert parsed == {"r": "8f1a2b3c4d5e6f70", "t": ts_b64, "m": "abc/def"}
    assert (
        cf_jsd_solver.extract_jsd_script_url(html_single, "https://auth.openai.com/login")
        == "https://auth.openai.com/cdn-cgi/challenge-platform/h/b/scripts/jsd/main.js"
    )

    # Double-quoted JSON format with array and numeric fields
    html_json = (
        '<script>self.__CF$cv$params = {"r": "ray_json_1", "t": "1764460800", '
        '"s": [0.1, 0.2], "c": 1, "active": true};</script>'
    )
    assert cf_jsd_solver.parse_cf_cv_params(html_json) == {
        "r": "ray_json_1",
        "t": "1764460800",
        "s": [0.1, 0.2],
        "c": 1,
        "active": True,
    }

    # Bracket notation on window / globalThis
    html_bracket = f"<script>window['__CF$cv$params']={{'r':'ray_br_2','t':'{ts_b64}'}};</script>"
    assert cf_jsd_solver.parse_cf_cv_params(html_bracket) == {"r": "ray_br_2", "t": ts_b64}

    # Missing or malformed HTML returns None
    assert cf_jsd_solver.parse_cf_cv_params("<html><body>plain page</body></html>") is None
    assert cf_jsd_solver.parse_cf_cv_params("") is None
    assert cf_jsd_solver.parse_cf_cv_params("<script>window.__CF$cv$params={unclosed</script>") is None


def test_timestamp_decoding_and_stale_threshold():
    now = 1764461000.0

    # Base64 with padding, without padding, plain numeric, and ms
    assert cf_jsd_solver.decode_cf_param_timestamp(_b64("1764460950.500000")) == 1764460950.5
    assert cf_jsd_solver.decode_cf_param_timestamp(_b64("1764460950").rstrip("=")) == 1764460950.0
    assert cf_jsd_solver.decode_cf_param_timestamp("1764460950") == 1764460950.0
    assert cf_jsd_solver.decode_cf_param_timestamp(1764460950000) == 1764460950.0
    assert cf_jsd_solver.decode_cf_param_timestamp("not-a-timestamp!!!") is None
    assert cf_jsd_solver.decode_cf_param_timestamp("") is None
    assert cf_jsd_solver.decode_cf_param_timestamp(True) is None

    # Exact boundary: age == 300.0 is still fresh; age > 300.0 is stale
    fresh_exact = {"r": "ray1", "t": _b64(str(now - 300.0))}
    is_fresh, ts, age, reason = cf_jsd_solver.check_params_freshness(fresh_exact, now=now)
    assert is_fresh is True
    assert ts == now - 300.0
    assert age == 300.0
    assert reason == "fresh"

    stale_over = {"r": "ray2", "t": _b64(str(now - 301.0))}
    is_fresh, ts, age, reason = cf_jsd_solver.check_params_freshness(stale_over, now=now)
    assert is_fresh is False
    assert ts == now - 301.0
    assert age == 301.0
    assert reason == "stale"

    # Missing r / t / invalid t
    assert cf_jsd_solver.check_params_freshness({}, now=now) == (False, None, None, "missing_params")
    assert cf_jsd_solver.check_params_freshness({"r": "ray3"}, now=now) == (
        False,
        None,
        None,
        "missing_timestamp",
    )
    assert cf_jsd_solver.check_params_freshness({"r": "ray4", "t": "###"}, now=now) == (
        False,
        None,
        None,
        "invalid_timestamp",
    )


def test_fetch_cf_beacon_mocked_http_fresh_stale_absent_and_errors(monkeypatch):
    monkeypatch.setenv("PAYRAIL_CF_JSD_ENABLED", "true")
    monkeypatch.delenv("PAYRAIL_CF_JSD_MAIN_JS", raising=False)
    now = 1764461000.0
    calls: list[dict] = []

    class MockSession:
        def __init__(self, handler):
            self._handler = handler

        def get(self, url, headers=None, proxies=None, timeout=None):
            calls.append({"url": url, "headers": headers, "proxies": proxies, "timeout": timeout})
            return self._handler(url)

    # 1. Fresh beacon
    fresh_html = (
        "<script>"
        f"window.__CF$cv$params={{r:'ray_fresh',t:'{_b64(str(now - 45.0))}'}};"
        "var s='/cdn-cgi/challenge-platform/scripts/jsd/main.js';"
        "</script>"
    )
    res_fresh = cf_jsd_solver.fetch_cf_beacon(
        MockSession(lambda u: SimpleNamespace(status_code=200, text=fresh_html, url=u)),
        "https://auth.openai.com/log-in",
        headers={"User-Agent": "Chrome/131"},
        proxies={"https": "http://proxy.local:8080"},
        timeout=12.0,
        now=now,
    )
    assert set(res_fresh.keys()) == EXPECTED_RESULT_KEYS
    assert res_fresh["ok"] is True
    assert res_fresh["enabled"] is True
    assert res_fresh["skipped"] is False
    assert res_fresh["reason"] == "fresh"
    assert res_fresh["status_code"] == 200
    assert res_fresh["cf_params"]["r"] == "ray_fresh"
    assert res_fresh["age_sec"] == 45.0
    assert res_fresh["stale"] is False
    assert res_fresh["main_js_url"] == "https://auth.openai.com/cdn-cgi/challenge-platform/scripts/jsd/main.js"
    assert res_fresh["error"] == ""
    assert calls[-1]["timeout"] == 12.0
    assert calls[-1]["proxies"] == {"https": "http://proxy.local:8080"}

    # 2. Stale beacon (>300s)
    stale_html = f"<script>window.__CF$cv$params={{r:'ray_old',t:'{_b64(str(now - 360.0))}'}};</script>"
    res_stale = cf_jsd_solver.fetch_cf_beacon(
        MockSession(lambda u: SimpleNamespace(status_code=200, text=stale_html, url=u)),
        "https://auth.openai.com/log-in",
        now=now,
    )
    assert set(res_stale.keys()) == EXPECTED_RESULT_KEYS
    assert res_stale["ok"] is False
    assert res_stale["enabled"] is True
    assert res_stale["skipped"] is True
    assert res_stale["reason"] == "stale"
    assert res_stale["stale"] is True
    assert res_stale["age_sec"] == 360.0

    # 3. No CF params in HTML
    res_none = cf_jsd_solver.fetch_cf_beacon(
        MockSession(lambda u: SimpleNamespace(status_code=200, text="<html>ok</html>", url=u)),
        "https://auth.openai.com/log-in",
        now=now,
    )
    assert set(res_none.keys()) == EXPECTED_RESULT_KEYS
    assert res_none["ok"] is False
    assert res_none["skipped"] is True
    assert res_none["reason"] == "no_cf_params"
    assert res_none["cf_params"] is None

    # 4. Network error caught into pure result dict
    def _boom(_url):
        raise RuntimeError("simulated connection reset")

    res_err = cf_jsd_solver.fetch_cf_beacon(
        MockSession(_boom),
        "https://auth.openai.com/log-in",
        now=now,
    )
    assert set(res_err.keys()) == EXPECTED_RESULT_KEYS
    assert res_err["ok"] is False
    assert res_err["skipped"] is False
    assert res_err["reason"] == "fetch_error"
    assert "simulated connection reset" in res_err["error"]

    # 5. Invalid URL rejected before HTTP call
    count_before = len(calls)
    res_bad_url = cf_jsd_solver.fetch_cf_beacon(
        MockSession(lambda u: SimpleNamespace(status_code=200, text="", url=u)),
        "not-a-url",
        now=now,
    )
    assert len(calls) == count_before
    assert set(res_bad_url.keys()) == EXPECTED_RESULT_KEYS
    assert res_bad_url["ok"] is False
    assert res_bad_url["reason"] == "invalid_url"
    assert res_bad_url["error"]


def test_env_config_resolvers(monkeypatch):
    monkeypatch.delenv("PAYRAIL_CF_JSD_MAIN_JS", raising=False)
    monkeypatch.delenv("PAYRAIL_CF_JSD_TIMEOUT", raising=False)
    monkeypatch.delenv("PAYRAIL_NODE_BIN", raising=False)
    monkeypatch.delenv("PAYRAIL_NODE_PATH", raising=False)

    assert cf_jsd_solver.resolve_main_js_setting() == ""
    assert cf_jsd_solver.resolve_timeout_seconds() == cf_jsd_solver.DEFAULT_TIMEOUT_SECONDS
    assert cf_jsd_solver.resolve_node_bin() == "node"

    monkeypatch.setenv("PAYRAIL_CF_JSD_MAIN_JS", "/cdn-cgi/challenge-platform/h/g/scripts/jsd/main.js")
    monkeypatch.setenv("PAYRAIL_CF_JSD_TIMEOUT", "25")
    monkeypatch.setenv("PAYRAIL_NODE_BIN", "/usr/local/bin/node")
    assert cf_jsd_solver.resolve_main_js_setting() == "/cdn-cgi/challenge-platform/h/g/scripts/jsd/main.js"
    assert cf_jsd_solver.resolve_timeout_seconds() == 25.0
    assert cf_jsd_solver.resolve_node_bin() == "/usr/local/bin/node"

    # Invalid timeout falls back cleanly
    monkeypatch.setenv("PAYRAIL_CF_JSD_TIMEOUT", "not-a-number")
    assert cf_jsd_solver.resolve_timeout_seconds() == cf_jsd_solver.DEFAULT_TIMEOUT_SECONDS
