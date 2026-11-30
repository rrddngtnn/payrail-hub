"""Offline unit tests for opt-in Cloudflare JSD beacon parser (chunk A)."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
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

    # Sandbox script resolution defaults to repo root and honors env override
    monkeypatch.delenv("PAYRAIL_CF_JSD_SANDBOX_SCRIPT", raising=False)
    default_script = cf_jsd_solver.resolve_sandbox_script_path()
    assert default_script.name == cf_jsd_solver.DEFAULT_SANDBOX_SCRIPT_NAME
    assert default_script.is_file()
    assert default_script.with_name("example_vm_capture.mjs").is_file()
    monkeypatch.setenv("PAYRAIL_CF_JSD_SANDBOX_SCRIPT", "/opt/custom/sandbox.mjs")
    assert cf_jsd_solver.resolve_sandbox_script_path() == Path("/opt/custom/sandbox.mjs")


def test_invoke_and_collect_disabled_default_do_zero_work(monkeypatch):
    monkeypatch.delenv("PAYRAIL_CF_JSD_ENABLED", raising=False)

    def _no_subprocess(*args, **kwargs):
        raise AssertionError("subprocess.run must not be called when disabled")

    class _NoHttpSession:
        def get(self, *args, **kwargs):
            raise AssertionError("session.get must not be called when disabled")

    monkeypatch.setattr(cf_jsd_solver.subprocess, "run", _no_subprocess)

    res_invoke = cf_jsd_solver.invoke_jsd_sandbox(
        {"r": "ray_disabled", "t": _b64("1764460950")},
        target_url="https://auth.openai.com/",
        session=_NoHttpSession(),
    )
    assert res_invoke["ok"] is False
    assert res_invoke["enabled"] is False
    assert res_invoke["skipped"] is True
    assert res_invoke["reason"] == "disabled"
    assert res_invoke["ship"] == []
    assert res_invoke["ship_count"] == 0
    assert json.dumps(res_invoke)

    res_collect = cf_jsd_solver.collect_jsd_ship(
        _NoHttpSession(),
        "https://auth.openai.com/",
    )
    assert res_collect["ok"] is False
    assert res_collect["enabled"] is False
    assert res_collect["skipped"] is True
    assert res_collect["reason"] == "disabled"
    assert res_collect["ship"] == []


def test_invoke_jsd_sandbox_ship_exists_and_sanitizes_env(tmp_path, monkeypatch):
    now = 1764461000.0
    local_main_js = tmp_path / "local_main.js"
    local_main_js.write_text("window.__jsd_stub=1;", encoding="utf-8")

    monkeypatch.setenv("PAYRAIL_CF_JSD_ENABLED", "1")
    monkeypatch.setenv("PAYRAIL_CF_JSD_MAIN_JS", str(local_main_js))
    monkeypatch.setenv("PAYRAIL_NODE_BIN", "/custom/bin/node")
    monkeypatch.setenv("PAYRAIL_CF_JSD_TIMEOUT", "22")
    monkeypatch.setenv("PAYRAIL_SECRET_KEY", "super-secret-must-not-leak")
    monkeypatch.setenv("PAYRAIL_PROXY", "http://user:pass@proxy.local:8080")

    captured: dict = {}
    observed_tempdirs: list[Path] = []

    def _fake_run(cmd, *, capture_output, text, timeout, env, check):
        captured["cmd"] = list(cmd)
        captured["timeout"] = timeout
        captured["env"] = dict(env)
        params_file = Path(env["CF_JSD_PARAMS_FILE"])
        main_file = Path(env["CF_JSD_MAIN_JS_FILE"])
        ship_file = Path(env["CF_JSD_SHIP_FILE"])
        observed_tempdirs.append(params_file.parent)

        assert params_file.is_file()
        assert main_file == local_main_js
        loaded = json.loads(params_file.read_text(encoding="utf-8"))
        assert loaded["cf_params"]["r"] == "ray_ship_1"
        assert loaded["url"] == "https://auth.openai.com/log-in"

        ship_payload = {
            "posts": [
                {
                    "url": "/cdn-cgi/challenge-platform/h/b/jsd/r/ray_ship_1",
                    "method": "POST",
                    "body": "wp=abc",
                }
            ]
        }
        ship_file.write_text(json.dumps(ship_payload), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(cf_jsd_solver.subprocess, "run", _fake_run)

    res = cf_jsd_solver.invoke_jsd_sandbox(
        {"r": "ray_ship_1", "t": _b64(str(now - 10.0))},
        target_url="https://auth.openai.com/log-in",
        user_agent="Mozilla/5.0 Chrome/131",
        now=now,
    )
    assert res["ok"] is True
    assert res["enabled"] is True
    assert res["skipped"] is False
    assert res["reason"] == "ship"
    assert res["node_bin"] == "/custom/bin/node"
    assert res["timeout_sec"] == 22.0
    assert res["returncode"] == 0
    assert res["ship_count"] == 1
    assert res["ship"][0]["url"] == "/cdn-cgi/challenge-platform/h/b/jsd/r/ray_ship_1"
    assert captured["cmd"][0] == "/custom/bin/node"
    assert captured["timeout"] == 22.0
    assert "PAYRAIL_SECRET_KEY" not in captured["env"]
    assert "PAYRAIL_PROXY" not in captured["env"]
    assert captured["env"]["CF_JSD_USER_AGENT"] == "Mozilla/5.0 Chrome/131"
    assert captured["env"]["CF_JSD_TIMEOUT_MS"] == "22000"
    # Per-call tempdir must be cleaned up after invocation
    assert observed_tempdirs and not observed_tempdirs[0].exists()
    assert json.dumps(res)


def test_invoke_jsd_sandbox_noship_empty_and_nonzero_exit(tmp_path, monkeypatch):
    now = 1764461000.0
    local_main_js = tmp_path / "main.js"
    local_main_js.write_text("console.log('noop');", encoding="utf-8")

    monkeypatch.setenv("PAYRAIL_CF_JSD_ENABLED", "true")
    monkeypatch.setenv("PAYRAIL_CF_JSD_MAIN_JS", str(local_main_js))
    monkeypatch.delenv("PAYRAIL_NODE_BIN", raising=False)

    # 1. Process exits 0 without writing ship file -> noship
    monkeypatch.setattr(
        cf_jsd_solver.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    res_noship = cf_jsd_solver.invoke_jsd_sandbox(
        {"r": "ray_noship", "t": _b64(str(now - 5.0))},
        target_url="https://auth.openai.com/",
        now=now,
    )
    assert res_noship["ok"] is False
    assert res_noship["reason"] == "noship"
    assert res_noship["ship"] == []
    assert res_noship["ship_count"] == 0

    # 2. Process writes empty ship list -> noship
    def _write_empty(cmd, **kw):
        Path(kw["env"]["CF_JSD_SHIP_FILE"]).write_text("[]", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cf_jsd_solver.subprocess, "run", _write_empty)
    res_empty = cf_jsd_solver.invoke_jsd_sandbox(
        {"r": "ray_empty", "t": _b64(str(now - 5.0))},
        target_url="https://auth.openai.com/",
        now=now,
    )
    assert res_empty["ok"] is False
    assert res_empty["reason"] == "noship"
    assert res_empty["ship_count"] == 0

    # 3. Non-zero exit without ship file -> sandbox_error
    monkeypatch.setattr(
        cf_jsd_solver.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="ReferenceError: x"),
    )
    res_err = cf_jsd_solver.invoke_jsd_sandbox(
        {"r": "ray_err", "t": _b64(str(now - 5.0))},
        target_url="https://auth.openai.com/",
        now=now,
    )
    assert res_err["ok"] is False
    assert res_err["reason"] == "sandbox_error"
    assert res_err["returncode"] == 1
    assert "ReferenceError" in res_err["error"]


def test_invoke_jsd_sandbox_timeout(tmp_path, monkeypatch):
    now = 1764461000.0
    local_main_js = tmp_path / "main.js"
    local_main_js.write_text("while(true){}", encoding="utf-8")

    monkeypatch.setenv("PAYRAIL_CF_JSD_ENABLED", "1")
    monkeypatch.setenv("PAYRAIL_CF_JSD_MAIN_JS", str(local_main_js))
    monkeypatch.setenv("PAYRAIL_CF_JSD_TIMEOUT", "4")

    def _raise_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw["timeout"])

    monkeypatch.setattr(cf_jsd_solver.subprocess, "run", _raise_timeout)

    res = cf_jsd_solver.invoke_jsd_sandbox(
        {"r": "ray_timeout", "t": _b64(str(now - 5.0))},
        target_url="https://auth.openai.com/",
        now=now,
    )
    assert res["ok"] is False
    assert res["enabled"] is True
    assert res["skipped"] is False
    assert res["reason"] == "timeout"
    assert res["timeout_sec"] == 4.0
    assert "timed out" in res["error"]
    assert res["ship"] == []


def test_collect_jsd_ship_with_mocked_session_and_subprocess(monkeypatch):
    now = 1764461000.0
    monkeypatch.setenv("PAYRAIL_CF_JSD_ENABLED", "1")
    monkeypatch.delenv("PAYRAIL_CF_JSD_MAIN_JS", raising=False)

    requested_urls: list[str] = []

    class _MockSession:
        def get(self, url, headers=None, proxies=None, timeout=None):
            requested_urls.append(url)
            if url.endswith("main.js"):
                return SimpleNamespace(status_code=200, text="/* main.js */", url=url)
            html = (
                f"<script>window.__CF$cv$params={{r:'ray_e2e',t:'{_b64(str(now - 12.0))}'}};"
                "var s='/cdn-cgi/challenge-platform/h/b/scripts/jsd/main.js';</script>"
            )
            return SimpleNamespace(status_code=200, text=html, url=url)

    def _fake_run(cmd, **kw):
        main_body = Path(kw["env"]["CF_JSD_MAIN_JS_FILE"]).read_text(encoding="utf-8")
        assert main_body == "/* main.js */"
        Path(kw["env"]["CF_JSD_SHIP_FILE"]).write_text(
            json.dumps([{"url": "/cdn-cgi/challenge-platform/h/b/jsd/r/ray_e2e", "body": "payload"}]),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cf_jsd_solver.subprocess, "run", _fake_run)

    res = cf_jsd_solver.collect_jsd_ship(
        _MockSession(),
        "https://auth.openai.com/log-in",
        now=now,
    )
    assert res["ok"] is True
    assert res["reason"] == "ship"
    assert res["ship_count"] == 1
    assert requested_urls == [
        "https://auth.openai.com/log-in",
        "https://auth.openai.com/cdn-cgi/challenge-platform/h/b/scripts/jsd/main.js",
    ]


def test_process_ship_result_delegates_and_defaults_replay_false(tmp_path, monkeypatch):
    ledger_path = tmp_path / "ship.json"
    ledger_path.write_text(
        json.dumps(
            [
                {"m": "POST", "u": "/v1/events", "h": {"X-Local": "1"}, "b": "payload-1", "at": 10},
                {"m": "GET", "u": "/v1/status", "h": {}, "b": None, "at": 11},
            ]
        ),
        encoding="utf-8",
    )

    class _FakeSession:
        def __init__(self):
            self.calls: list[dict] = []

        def request(self, method, url, headers=None, data=None):
            self.calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": dict(headers or {}),
                    "data": data,
                }
            )
            return SimpleNamespace(
                headers={"Set-Cookie": "alpha=1; Path=/, beta=2; Path=/"}
            )

    delegated_calls: list[dict] = []
    delegated_results: list[dict] = []
    real_process_ledger = cf_jsd_solver.request_ledger.process_ledger

    def _spy_process_ledger(path, **kwargs):
        delegated_calls.append({"path": path, **kwargs})
        out = real_process_ledger(path, **kwargs)
        delegated_results.append(out)
        return out

    monkeypatch.setattr(cf_jsd_solver.request_ledger, "process_ledger", _spy_process_ledger)

    # Default call: delegates all arguments and keeps replay=False (no session calls).
    session = _FakeSession()
    res_default = cf_jsd_solver.process_ship_result(
        ledger_path,
        session=session,
        base_url="https://example.test",
        extra_headers={"X-Client": "unit-test"},
        allowed_cookie_names=["alpha"],
    )

    assert len(delegated_calls) == 1
    assert delegated_calls[0] == {
        "path": ledger_path,
        "session": session,
        "base_url": "https://example.test",
        "extra_headers": {"X-Client": "unit-test"},
        "allowed_cookie_names": ["alpha"],
        "replay": False,
    }
    assert res_default is delegated_results[0]
    assert session.calls == []
    assert res_default["replayed"] == 0
    assert res_default["cookies"] == {}
    assert [rec["u"] for rec in res_default["records"]] == [
        "https://example.test/v1/events",
        "https://example.test/v1/status",
    ]
    assert res_default["records"][0]["h"] == {"X-Local": "1", "X-Client": "unit-test"}

    # Explicit replay=True delegates unchanged and returns helper dict unchanged.
    res_replay = cf_jsd_solver.process_ship_result(
        ledger_path,
        session=session,
        base_url="https://example.test",
        extra_headers={"X-Client": "unit-test"},
        allowed_cookie_names=["alpha"],
        replay=True,
    )
    assert len(delegated_calls) == 2
    assert delegated_calls[1]["replay"] is True
    assert res_replay is delegated_results[1]
    assert res_replay["replayed"] == 2
    assert len(session.calls) == 2
    assert res_replay["cookies"] == {"alpha": "1"}


def test_run_local_sandbox_with_ledger_mocked(tmp_path, monkeypatch):
    sandbox_calls: list[dict] = []
    ledger_calls: list[dict] = []

    def _fake_invoke_jsd_sandbox(cf_params, **kwargs):
        sandbox_calls.append({"cf_params": cf_params, **kwargs})
        return {
            "ok": True,
            "enabled": True,
            "skipped": False,
            "reason": "ship",
            "url": kwargs.get("target_url", ""),
            "ship": [
                {"m": "POST", "u": "/v1/item", "h": {}, "b": "abc", "at": 1},
            ],
            "ship_count": 1,
        }

    def _fake_process_ship_result(
        ship_path,
        session=None,
        base_url="",
        extra_headers=None,
        allowed_cookie_names=None,
        replay=False,
    ):
        payload = json.loads(Path(ship_path).read_text(encoding="utf-8"))
        ledger_calls.append(
            {
                "ship_path": Path(ship_path),
                "payload": payload,
                "session": session,
                "base_url": base_url,
                "extra_headers": extra_headers,
                "allowed_cookie_names": allowed_cookie_names,
                "replay": replay,
            }
        )
        return {
            "records": [{"m": "POST", "u": f"{base_url}/v1/item", "h": dict(extra_headers or {}), "b": "abc", "at": 1}],
            "replayed": 1 if replay else 0,
            "cookies": {"tok": "val"} if replay else {},
        }

    monkeypatch.setattr(cf_jsd_solver, "invoke_jsd_sandbox", _fake_invoke_jsd_sandbox)
    monkeypatch.setattr(cf_jsd_solver, "process_ship_result", _fake_process_ship_result)

    # 1. Defaults: ledger processing and replay stay off.
    res_default = cf_jsd_solver.run_local_sandbox_with_ledger(
        {"r": "r1", "t": "1764460950"},
        target_url="https://example.test/page",
    )
    assert len(sandbox_calls) == 1
    assert ledger_calls == []
    assert res_default["ok"] is True
    assert res_default["ship_count"] == 1
    assert res_default["ledger_processed"] is False
    assert res_default["ledger"] == {"records": [], "replayed": 0, "cookies": {}}
    assert res_default["records"] == []
    assert res_default["replayed"] == 0
    assert res_default["cookies"] == {}
    assert json.loads(json.dumps(res_default)) == res_default

    # 2. Opt-in ledger processing keeps replay=False by default and merges output.
    res_ledger = cf_jsd_solver.run_local_sandbox_with_ledger(
        {"r": "r2", "t": "1764460950"},
        target_url="https://example.test/page",
        process_ledger_enabled=True,
        base_url="https://example.test",
        extra_headers={"X-Test": "1"},
        allowed_cookie_names=["tok"],
    )
    assert len(ledger_calls) == 1
    assert ledger_calls[0]["replay"] is False
    assert ledger_calls[0]["base_url"] == "https://example.test"
    assert ledger_calls[0]["extra_headers"] == {"X-Test": "1"}
    assert ledger_calls[0]["allowed_cookie_names"] == ["tok"]
    assert ledger_calls[0]["payload"] == [{"m": "POST", "u": "/v1/item", "h": {}, "b": "abc", "at": 1}]
    assert res_ledger["ledger_processed"] is True
    assert res_ledger["replayed"] == 0
    assert res_ledger["cookies"] == {}
    assert res_ledger["records"] == [
        {"m": "POST", "u": "https://example.test/v1/item", "h": {"X-Test": "1"}, "b": "abc", "at": 1}
    ]
    assert res_ledger["ledger"]["records"] == res_ledger["records"]
    assert json.loads(json.dumps(res_ledger)) == res_ledger

    # 3. Explicit replay=True with caller ship_path and fake session merges replayed count and cookies.
    explicit_ship = tmp_path / "explicit.json"
    explicit_ship.write_text(json.dumps([{"m": "POST", "u": "/v1/item"}]), encoding="utf-8")
    fake_session = object()
    res_replay = cf_jsd_solver.run_local_sandbox_with_ledger(
        {"r": "r3", "t": "1764460950"},
        session=fake_session,
        ship_path=explicit_ship,
        base_url="https://example.test",
        allowed_cookie_names=["tok"],
        replay=True,
    )
    assert len(ledger_calls) == 2
    assert ledger_calls[1]["ship_path"] == explicit_ship
    assert ledger_calls[1]["session"] is fake_session
    assert ledger_calls[1]["replay"] is True
    assert res_replay["ledger_processed"] is True
    assert res_replay["replayed"] == 1
    assert res_replay["cookies"] == {"tok": "val"}
    assert res_replay["ledger"]["cookies"] == {"tok": "val"}
    assert json.loads(json.dumps(res_replay)) == res_replay
