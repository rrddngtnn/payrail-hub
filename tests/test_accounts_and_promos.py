"""Offline tests for Business/promo checkout options, multi-promo precheck, and account_factory."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import account_factory, precheck  # noqa: E402
from api_python.account_factory import (  # noqa: E402
    MailConfig,
    RegistrationConfig,
    _find_code,
    fetch_otp_api,
    fetch_otp_imap,
    register_account,
    wait_for_otp,
)
from api_python.upi_link_service import _apply_promo_and_team_options  # noqa: E402


def _make_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{hdr}.{body}.test-sig-placeholder"


def _valid_jwt(email: str = "demo@example.com", account_id: str = "acct_demo_01", ttl_sec: int = 3600) -> str:
    return _make_jwt(
        {
            "exp": int(time.time()) + ttl_sec,
            "https://api.openai.com/profile": {"email": email},
            "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
        }
    )


# ---------------------------------------------------------------------------
# _apply_promo_and_team_options + CLI wiring
# ---------------------------------------------------------------------------


def test_apply_promo_and_team_options_promo_code_removes_campaign():
    body = {
        "plan_name": "chatgptteamplan",
        "promo_campaign": {
            "promo_campaign_id": "team-1-month-free",
            "promo_campaign_type": "coupon",
        },
    }
    out = _apply_promo_and_team_options(body, {"promo_code": " PARTNER-2026 "})
    assert out is body
    assert "promo_campaign" not in body
    assert body["promo_code"] == "PARTNER-2026"


def test_apply_promo_and_team_options_builds_team_plan_data():
    body = {"plan_name": "chatgptteamplan"}
    _apply_promo_and_team_options(
        body,
        {
            "workspace_name": " Northwind Ops ",
            "seat_quantity": "5",
            "price_interval": "year",
        },
    )
    assert body["team_plan_data"] == {
        "workspace_name": "Northwind Ops",
        "seat_quantity": 5,
        "price_interval": "year",
    }


def test_apply_promo_and_team_options_merges_and_ignores_empty():
    body = {"plan_name": "chatgptplusplan", "promo_campaign": {"promo_campaign_id": "plus-1-month-free"}}
    _apply_promo_and_team_options(body, {"promo_code": "   ", "workspace_name": ""})
    assert "promo_code" not in body
    assert "promo_campaign" in body
    assert "team_plan_data" not in body

    _apply_promo_and_team_options(
        body,
        {"team_plan_data": {"existing": True}, "seat_quantity": 3},
    )
    assert body["team_plan_data"] == {"existing": True, "seat_quantity": 3}


def test_run_upi_extract_local_passes_promo_and_team_options(tmp_path, monkeypatch):
    script_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "scripts", "run_upi_extract_local.py")
    )
    spec = importlib.util.spec_from_file_location("run_upi_extract_local_mod", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    session_file = tmp_path / "session.txt"
    session_file.write_text(_valid_jwt(), encoding="utf-8")

    captured: dict = {}

    def fake_extract(raw, *, proxy, on_step, spec, options):
        captured["options"] = dict(options or {})
        return {"success": True, "long_url": "https://checkout.stripe.com/c/pay/cs_test_123", "steps": []}

    monkeypatch.setattr(mod, "resolve_upi_access_token", lambda raw, proxy="", region="": _valid_jwt())
    monkeypatch.setattr(mod, "extract_upi_link", fake_extract)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_upi_extract_local.py",
            "--session-file",
            str(session_file),
            "--rail",
            "gopay",
            "--proxy",
            "http://user:pass@proxy.example.com:8080",
            "--promo-code",
            " TEAM50 ",
            "--workspace-name",
            "Alpha Team",
            "--seat-quantity",
            "4",
            "--price-interval",
            "month",
        ],
    )
    rc = mod.main()
    assert rc == 0
    assert captured["options"]["promo_code"] == "TEAM50"
    assert captured["options"]["workspace_name"] == "Alpha Team"
    assert captured["options"]["seat_quantity"] == 4
    assert isinstance(captured["options"]["seat_quantity"], int)
    assert captured["options"]["price_interval"] == "month"


# ---------------------------------------------------------------------------
# check_promos_sync
# ---------------------------------------------------------------------------


def test_check_promos_sync_maps_states_and_preserves_order(monkeypatch):
    seen_urls: list[str] = []

    def fake_http_get(url, *, headers, proxy="", timeout=12.0):
        seen_urls.append(url)
        if url == precheck.ACCOUNTS_CHECK_URL:
            payload = {
                "accounts": {
                    "default": {
                        "account": {"plan_type": "free", "account_id": "acct_demo_01"},
                        "user": {"email": "demo@example.com"},
                    }
                }
            }
            return (200, json.dumps(payload))
        if "coupon=plus-1-month-free" in url:
            return (200, json.dumps({"state": "eligible"}))
        if "coupon=team-1-month-free" in url:
            return (200, json.dumps({"state": "already_redeemed"}))
        if "coupon=plus-1-month-50-pct-off" in url:
            return (200, json.dumps({"state": "not_eligible"}))
        return (404, "{}")

    monkeypatch.setattr(precheck, "_http_get", fake_http_get)

    res = precheck.check_promos_sync(_valid_jwt(), None, proxy="http://proxy.example.com:8080")
    assert res["success"] is True
    assert res["token_ok"] is True
    assert res["plan_type"] == "free"
    assert res["email"] == "demo@example.com"
    assert [p["coupon"] for p in res["promos"]] == [
        "plus-1-month-free",
        "team-1-month-free",
        "plus-1-month-50-pct-off",
    ]
    assert res["promos"][0] == {
        "coupon": "plus-1-month-free",
        "state": "eligible",
        "eligible": True,
        "reason": "ok",
    }
    assert res["promos"][1] == {
        "coupon": "team-1-month-free",
        "state": "already_redeemed",
        "eligible": False,
        "reason": "already-redeemed",
    }
    assert res["promos"][2] == {
        "coupon": "plus-1-month-50-pct-off",
        "state": "not_eligible",
        "eligible": False,
        "reason": "not-eligible",
    }
    assert len(seen_urls) == 4


def test_check_promos_sync_redemption_flag_and_paid_short_circuit(monkeypatch):
    def fake_http_get_redeemed(url, *, headers, proxy="", timeout=12.0):
        if url == precheck.ACCOUNTS_CHECK_URL:
            return (200, json.dumps({"accounts": {"default": {"plan_type": "free"}}}))
        return (200, json.dumps({"state": "ineligible", "redemption": {"redeemed_by_user": True}}))

    monkeypatch.setattr(precheck, "_http_get", fake_http_get_redeemed)
    res = precheck.check_promos_sync(_valid_jwt(), ["custom-b", "custom-a"])
    assert [p["coupon"] for p in res["promos"]] == ["custom-b", "custom-a"]
    assert all(p["state"] == "already_redeemed" and not p["eligible"] for p in res["promos"])

    def fake_http_get_paid(url, *, headers, proxy="", timeout=12.0):
        return (200, json.dumps({"accounts": {"default": {"plan_type": "plus"}}}))

    monkeypatch.setattr(precheck, "_http_get", fake_http_get_paid)
    paid = precheck.check_promos_sync(_valid_jwt(), ["plus-1-month-free"])
    assert paid["already_paid"] is True
    assert paid["promos"][0]["state"] == "skipped"
    assert paid["promos"][0]["reason"] == "already-paid"


# ---------------------------------------------------------------------------
# account_factory OTP helpers and registration flow
# ---------------------------------------------------------------------------


def test_find_code_and_manual_wait_for_otp():
    assert _find_code("Your OpenAI code is 482910. Expires soon.") == "482910"
    assert _find_code({"messages": [{"body": "OTP: 739104"}]}) == "739104"
    assert _find_code(["no code here", {"nested": "code 12345 is short"}]) == ""

    cfg = MailConfig(mode="manual", otp="code=908172")
    assert wait_for_otp(cfg, "demo@example.com", since_ts=time.time()) == "908172"


def test_fetch_otp_api_post_and_get(monkeypatch):
    calls: list[tuple[str, str, dict]] = []

    class FakeApiSession:
        def post(self, url, headers=None, data=None, timeout=15):
            calls.append(("POST", url, {"headers": headers, "data": data}))
            return SimpleNamespace(status_code=200, text=json.dumps({"data": {"otp": "314159"}}))

        def get(self, url, headers=None, params=None, timeout=15):
            calls.append(("GET", url, {"headers": headers, "params": params}))
            return SimpleNamespace(status_code=200, text="Verification code: 271828")

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", lambda *a, **kw: FakeApiSession())

    post_cfg = MailConfig(
        mode="api",
        api_url="https://mailhook.example.com/otp",
        api_method="POST",
        api_key="test-key",
    )
    assert fetch_otp_api(post_cfg, "alice@example.com") == "314159"
    assert calls[0][0] == "POST"
    assert calls[0][2]["headers"]["Authorization"] == "Bearer test-key"

    get_cfg = MailConfig(
        mode="api",
        api_url="https://mailhook.example.com/otp",
        api_method="GET",
    )
    assert fetch_otp_api(get_cfg, "alice@example.com") == "271828"
    assert calls[1][0] == "GET"
    assert calls[1][2]["params"] == {"email": "alice@example.com"}


def test_fetch_otp_imap(monkeypatch):
    raw_email = (
        b"From: noreply@openai.com\r\n"
        b"To: alice@example.com\r\n"
        b"Subject: Your ChatGPT code is 551199\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Enter verification code 551199 to continue.\r\n"
    )

    class FakeImap:
        def __init__(self, host, port, timeout=15):
            self.host = host
            self.port = port

        def login(self, user, password):
            return ("OK", [b"Logged in"])

        def select(self, mailbox):
            return ("OK", [b"1"])

        def search(self, charset, criteria):
            return ("OK", [b"1"])

        def fetch(self, mid, spec):
            return ("OK", [(b"1 (RFC822)", raw_email)])

        def logout(self):
            return ("BYE", [])

    monkeypatch.setattr(account_factory.imaplib, "IMAP4_SSL", FakeImap)
    cfg = MailConfig(
        mode="imap",
        imap_host="imap.example.com",
        imap_port=993,
        imap_user="alice@example.com",
        imap_password="app-password",
        imap_mailbox="INBOX",
    )
    assert fetch_otp_imap(cfg, "alice@example.com", since_ts=time.time()) == "551199"


def test_register_account_offline_flow(monkeypatch):
    expected_token = _valid_jwt(email="newuser@example.com", account_id="acct_new_01")
    recorded_posts: list[tuple[str, dict]] = []

    class FakeResp:
        def __init__(self, status_code=200, *, json_data=None, text="", headers=None, url=""):
            self.status_code = status_code
            self._json_data = json_data
            self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
            self.headers = headers or {}
            self.url = url

        def json(self):
            if self._json_data is not None:
                return self._json_data
            return json.loads(self.text or "{}")

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}
            self.closed = False

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            if url.endswith("/auth/login"):
                return FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return FakeResp(200, json_data={"csrfToken": "csrf_abc"}, url=url)
            if "auth.openai.com/oauth/authorize" in url:
                return FakeResp(200, text="password step", url="https://auth.openai.com/create-account/password")
            if url.endswith("/api/accounts/email-otp/send"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if "/api/auth/callback/openai" in url:
                return FakeResp(302, headers={"Location": "/"}, url=url)
            if url == f"{account_factory.CHATGPT_ORIGIN}/":
                return FakeResp(200, text="home", url=url)
            if url.endswith("/api/auth/session"):
                return FakeResp(
                    200,
                    json_data={"accessToken": expected_token, "sessionToken": "sess_demo_1"},
                    url=url,
                )
            raise AssertionError(f"Unexpected GET {url}")

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            recorded_posts.append((url, json or {}))
            if url.endswith("/api/auth/signin/openai"):
                return FakeResp(
                    200,
                    json_data={"url": "https://auth.openai.com/oauth/authorize?state=st_1"},
                    url=url,
                )
            if url.endswith("/api/accounts/user/register"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/email-otp/validate"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/create_account"):
                return FakeResp(
                    200,
                    json_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=cb_code_1"},
                    url=url,
                )
            raise AssertionError(f"Unexpected POST {url}")

        def close(self):
            self.closed = True

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(account_factory, "_sentinel_context", lambda *a, **kw: {
        "token": "", "so_token": "", "oai_sc": "", "headers": {},
        "flow": kw.get("flow", ""), "page_url": kw.get("page_url", ""),
    })
    monkeypatch.setattr(account_factory, "wait_for_otp", lambda *a, **kw: "654321")

    steps: list[tuple[str, str, str]] = []
    cfg = RegistrationConfig(
        email="newuser@example.com",
        password="TestPassword!234",
        proxy="http://user:pass@proxy.example.com:8080",
        mail=MailConfig(mode="manual", otp="654321"),
        name="Maya Silva",
        birthdate="1995-03-14",
    )
    out = register_account(cfg, step=lambda n, s, d: steps.append((n, s, d)))

    assert out["success"] is True
    assert out["email"] == "newuser@example.com"
    assert out["password"] == "TestPassword!234"
    assert out["access_token"] == expected_token
    assert out["session_token"] == "sess_demo_1"
    assert any(url.endswith("/api/accounts/email-otp/validate") and body == {"code": "654321"} for url, body in recorded_posts)
    assert any(url.endswith("/api/accounts/create_account") and body["name"] == "Maya Silva" for url, body in recorded_posts)
    assert any(name == "account created" and status == "ok" for name, status, _ in steps)


# ---------------------------------------------------------------------------
# FastAPI routes and ExtractBody
# ---------------------------------------------------------------------------


def test_fastapi_account_routes_and_extract_body():
    from api_python.main import ExtractBody, app

    route_map = {
        (getattr(r, "path", ""), tuple(sorted(getattr(r, "methods", set()) or set())))
        for r in app.routes
    }
    assert any(path == "/api/account/create" and "POST" in methods for path, methods in route_map)
    assert any(path == "/api/account/promos" and "POST" in methods for path, methods in route_map)

    eb = ExtractBody(
        access_token="x" * 32,
        rail="gopay",
        promo_code="PARTNER-1",
        workspace_name="Ops WS",
        seat_quantity=3,
        price_interval="month",
    )
    opts = eb.to_options()
    assert opts["promo_code"] == "PARTNER-1"
    assert opts["workspace_name"] == "Ops WS"
    assert opts["seat_quantity"] == 3
    assert opts["price_interval"] == "month"


def test_quoted_jwt_and_precheck_token_normalization():
    from api_python.precheck import _extract_token_and_hint_email
    from api_python.session_auth import normalize_access_token

    token = "a.b.c"
    quoted = json.dumps(token)
    assert normalize_access_token(quoted) == token
    assert _extract_token_and_hint_email(quoted) == (token, "")


# ---------------------------------------------------------------------------
# signup request context + OTP normalization
# ---------------------------------------------------------------------------


def test_find_code_ignores_metadata_and_excluded_values():
    payload = {
        "success": True,
        "code": "482910",
        "id": "739104",
        "timestamp": "123456",
        "nested": {"verificationCode": "654321", "received_at": "998877"},
    }
    assert account_factory._find_code(payload) == "482910"
    assert account_factory._find_code(payload, excluded=("482910",)) == "654321"
    assert account_factory._find_code(payload, baseline="482910") == "654321"
    assert account_factory._find_code({"status_code": 123456, "id": "999999"}) == ""


def test_fetch_otp_api_provider_params_and_sidecar_shape(monkeypatch):
    calls: list[dict] = []

    class FakeApiSession:
        def get(self, url, headers=None, params=None, timeout=15):
            calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
            return SimpleNamespace(
                status_code=200,
                text=json.dumps({
                    "success": True,
                    "email": "demo@example.com",
                    "code": "135790",
                    "received_at": 1795000000,
                    "message_id": "999999",
                }),
            )

        def post(self, url, headers=None, data=None, timeout=15):
            raise AssertionError("provider mode should use GET")

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", lambda *a, **kw: FakeApiSession())
    cfg = MailConfig(
        mode="api",
        api_url="https://mail.local/api/v1/mailboxes/demo@example.com/code",
        api_method="GET",
        api_provider="icloud_sidecar",
        api_key="secret",
        api_keyword="OpenAI",
        api_wait_ms=12000,
        api_query_params={"peek": "true"},
        excluded_otps=("111111",),
    )
    assert fetch_otp_api(cfg, "demo@example.com", since_ts=1794999000) == "135790"
    assert calls[0]["params"]["after"] == 1794999000
    assert calls[0]["params"]["keyword"] == "OpenAI"
    assert calls[0]["params"]["wait_ms"] == 12000
    assert calls[0]["params"]["peek"] == "true"
    assert calls[0]["headers"]["Authorization"] == "Bearer secret"


def test_sentinel_context_exposes_token_so_and_oai_sc(monkeypatch):
    captured: dict = {}

    def fake_context(session, device_id, **kwargs):
        captured.update(kwargs)
        return {
            "token": '{"p":"primary"}',
            "so_token": '{"so":"secondary"}',
            "oai_sc": "sc_cookie_value",
            "flow": kwargs.get("flow", ""),
            "page_url": kwargs.get("page_url", ""),
        }

    import sentinel_quickjs

    monkeypatch.setattr(sentinel_quickjs, "get_sentinel_context_via_quickjs", fake_context, raising=False)
    ctx = account_factory._sentinel_context(
        object(), "did-ctx", "oauth_create_account", "http://proxy.local:8080",
        user_agent="Mozilla/5.0 Chrome/136", accept_language="en-ID,id;q=0.9",
        page_url="https://auth.openai.com/", include_so_token=True,
    )
    assert ctx["oai_sc"] == "sc_cookie_value"
    assert ctx["headers"]["OpenAI-Sentinel-Token"] == '{"p":"primary"}'
    assert ctx["headers"]["OpenAI-Sentinel-SO-Token"] == '{"so":"secondary"}'
    assert captured["flow"] == "oauth_create_account"
    assert captured["user_agent"] == "Mozilla/5.0 Chrome/136"


def test_passwordless_lane_and_auth_headers(monkeypatch):
    expected_token = _valid_jwt(email="pwless@example.com", account_id="acct_pwless_01")
    recorded: list[tuple[str, str, dict]] = []

    class FakeResp:
        def __init__(self, status_code=200, json_data=None, text="", headers=None, url=""):
            self.status_code = status_code
            self._json_data = json_data
            self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
            self.headers = headers or {}
            self.url = url

        def json(self):
            if self._json_data is not None:
                return self._json_data
            return json.loads(self.text or "{}")

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            if url.endswith("/auth/login"):
                return FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return FakeResp(200, json_data={"csrfToken": "csrf_pwless"}, url=url)
            if "authorize" in url:
                return FakeResp(200, text="otp step", url="https://auth.openai.com/create-account/check-email")
            if url.endswith("/api/auth/session"):
                return FakeResp(200, json_data={"accessToken": expected_token, "sessionToken": "sess_pwless"}, url=url)
            return FakeResp(200, text="ok", url=url)

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            recorded.append((url, "POST", {"headers": dict(headers or {}), "json": json, "data": data}))
            if url.endswith("/api/auth/signin/openai"):
                return FakeResp(200, json_data={"url": "https://auth.openai.com/oauth/authorize?state=st_pw"}, url=url)
            if url.endswith("/api/accounts/passwordless/send-otp"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/email-otp/validate"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/create_account"):
                return FakeResp(200, json_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=cb_pw"}, url=url)
            raise AssertionError(f"Unexpected POST {url}")

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(account_factory, "_sentinel_context", lambda *a, **kw: {
        "token": '{"p":"x"}',
        "so_token": '{"so":"y"}',
        "oai_sc": "",
        "headers": {
            "OpenAI-Sentinel-Token": '{"p":"x"}',
            "OpenAI-Sentinel-SO-Token": '{"so":"y"}',
            "OAI-Telemetry": "[1,null]",
        },
        "flow": kw.get("flow", ""),
        "page_url": kw.get("page_url", ""),
    })
    monkeypatch.setattr(account_factory, "wait_for_otp", lambda *a, **kw: "246810")

    cfg = RegistrationConfig(
        email="pwless@example.com", password="", proxy="http://proxy.local:8080",
        mail=MailConfig(mode="manual", otp="246810"),
    )
    out = register_account(cfg)
    assert out["success"] is True
    assert out["password"] == ""
    send_call = [c for c in recorded if c[0].endswith("/api/accounts/passwordless/send-otp")][0]
    assert send_call[2]["data"] == b""
    assert send_call[2]["json"] is None
    assert "oai-device-id" not in send_call[2]["headers"]
    assert "x-access-flow-invocation-id" in send_call[2]["headers"]
    assert "x-openai-document-navigation-id" in send_call[2]["headers"]
    assert "x-datadog-trace-id" in send_call[2]["headers"]
    assert "traceparent" in send_call[2]["headers"]
    create_call = [c for c in recorded if c[0].endswith("/api/accounts/create_account")][0]
    assert create_call[2]["headers"]["OpenAI-Sentinel-SO-Token"] == '{"so":"y"}'


def test_account_create_body_new_optional_fields():
    from api_python.main import AccountCreateBody

    body = AccountCreateBody(
        access_token="x" * 32,
        email="demo@example.com",
        otp_provider="icloud_sidecar",
        otp_query_params={"peek": "true"},
        otp_keyword="OpenAI",
        otp_wait_ms=12000,
        excluded_otps=("111111",),
        seen_message_ids=("m1",),
        baseline_code="222222",
        sender_contains="openai.com",
        recipient_contains="demo@example.com",
        otp_validate_flow="email_otp_validate",
        document_navigation_id="nav_1",
        cookie_stable_id="stable_1",
        cf_clearance="cf_1",
    )
    assert body.otp_provider == "icloud_sidecar"
    assert body.otp_query_params == {"peek": "true"}
    assert body.excluded_otps == ["111111"]
    assert body.cookie_stable_id == "stable_1"


def test_cookie_seed_and_oai_sc_update_use_two_domains():
    class FakeJar:
        def __init__(self):
            self.items: list[tuple[str, str, str]] = []

        def set(self, name, value, domain="", path=""):
            self.items.append((name, value, domain))

    session = SimpleNamespace(cookies=FakeJar())
    cfg = RegistrationConfig(
        email="seed@example.com",
        proxy="http://proxy.local:8080",
        cookie_stable_id="stable_1",
        cf_clearance="cf_1",
    )
    account_factory._seed_cookies(session, cfg, "did_seed")
    domains = sorted({domain for _, _, domain in session.cookies.items})
    assert domains == ["chatgpt.com", ".openai.com"] or domains == [".openai.com", "chatgpt.com"]
    assert not any(name == "oai-sc" for name, _, _ in session.cookies.items)

    account_factory._update_oai_sc_cookie(session, "sc_rotated_1")
    sc_items = [(val, domain) for name, val, domain in session.cookies.items if name == "oai-sc"]
    assert len(sc_items) == 2
    assert all(val == "sc_rotated_1" for val, _ in sc_items)


def test_navigation_id_regex_and_override():
    valid = account_factory._navigation_id_from_html('{"documentNavigationId":"nav_abc_123"}')
    assert valid == "nav_abc_123"
    assert account_factory._navigation_id_from_html("nav\ninvalid", override="nav_override") == "nav_override"
    bad = account_factory._navigation_id_from_html('{"documentNavigationId":"bad\nvalue"}')
    assert "\n" not in bad and len(bad) >= 4


def test_sentinel_context_without_so_does_not_emit_so_header(monkeypatch):
    captured: dict = {}

    def fake_context(session, device_id, **kwargs):
        captured.update(kwargs)
        return {"token": '{"p":"primary"}', "so_token": '{"so":"secondary"}', "oai_sc": "", "flow": kwargs.get("flow", "")}

    import sentinel_quickjs

    monkeypatch.setattr(sentinel_quickjs, "get_sentinel_context_via_quickjs", fake_context, raising=False)
    ctx = account_factory._sentinel_context(
        object(), "did-noso", "authorize_continue", "http://proxy.local:8080",
        include_so_token=False,
    )
    assert captured["include_so_token"] is False
    assert "OpenAI-Sentinel-SO-Token" not in ctx["headers"]


def test_passwordless_send_failure_fails_fast(monkeypatch):
    expected_token = _valid_jwt(email="fail@example.com", account_id="acct_fail_01")

    class FakeResp:
        def __init__(self, status_code=200, json_data=None, text="", headers=None, url=""):
            self.status_code = status_code
            self._json_data = json_data
            self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
            self.headers = headers or {}
            self.url = url

        def json(self):
            return self._json_data if self._json_data is not None else json.loads(self.text or "{}")

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            if url.endswith("/auth/login"):
                return FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return FakeResp(200, json_data={"csrfToken": "csrf_fail"}, url=url)
            if "authorize" in url:
                return FakeResp(200, text="otp", url="https://auth.openai.com/create-account/check-email")
            return FakeResp(200, text="ok", url=url)

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            if url.endswith("/api/auth/signin/openai"):
                return FakeResp(200, json_data={"url": "https://auth.openai.com/oauth/authorize?state=st_fail"}, url=url)
            if url.endswith("/api/accounts/passwordless/send-otp"):
                return FakeResp(429, text="rate limited 123456", url=url)
            raise AssertionError(f"Unexpected POST {url}")

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(account_factory, "_sentinel_context", lambda *a, **kw: {
        "token": "", "so_token": "", "oai_sc": "", "headers": {},
        "flow": kw.get("flow", ""), "page_url": kw.get("page_url", ""),
    })
    cfg = RegistrationConfig(
        email="fail@example.com", proxy="http://proxy.local:8080",
        mail=MailConfig(mode="manual", otp="123456"),
    )
    try:
        register_account(cfg)
    except RuntimeError as exc:
        assert "passwordless/send-otp failed: HTTP 429" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_fetch_otp_imap_uid_path_and_sequence_fallback(monkeypatch):
    raw_email = (
        b"From: OpenAI <noreply@openai.com>\r\n"
        b"To: demo@example.com\r\n"
        b"Subject: Your OpenAI code is 864209\r\n"
        b"Message-ID: <msg-864209>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Verification code 864209\r\n"
    )

    class FakeUidImap:
        def __init__(self, host, port, timeout=15):
            self.used_uid = False

        def login(self, user, password):
            return ("OK", [b"ok"])

        def select(self, mailbox):
            return ("OK", [b"1"])

        def uid(self, command, *args):
            if command == "SEARCH":
                self.used_uid = True
                return ("OK", [b"77"])
            if command == "FETCH":
                assert args[0] == b"77"
                assert "BODY.PEEK" in args[1]
                return ("OK", [(b"77 (UID 77 BODY[])", raw_email)])
            return ("BAD", [])

        def search(self, charset, criteria):
            raise AssertionError("should not use sequence search")

        def fetch(self, mid, spec):
            raise AssertionError("should not use sequence fetch")

        def logout(self):
            return ("BYE", [])

    class FakeSeqImap:
        def __init__(self, host, port, timeout=15):
            pass

        def login(self, user, password):
            return ("OK", [b"ok"])

        def select(self, mailbox):
            return ("OK", [b"1"])

        def uid(self, command, *args):
            if command == "SEARCH":
                return ("OK", [b""])
            return ("OK", [None])

        def search(self, charset, criteria):
            return ("OK", [b"1"])

        def fetch(self, mid, spec):
            return ("OK", [(b"1 (RFC822)", raw_email)])

        def logout(self):
            return ("BYE", [])

    monkeypatch.setattr(account_factory.imaplib, "IMAP4_SSL", FakeUidImap)
    cfg = MailConfig(
        mode="imap", imap_host="imap.example.com", imap_user="demo@example.com",
        imap_password="pw", recipient_contains="demo@example.com",
        excluded_otps=("111111",), seen_message_ids=("msg-other",),
    )
    assert fetch_otp_imap(cfg, "demo@example.com", since_ts=time.time()) == "864209"

    monkeypatch.setattr(account_factory.imaplib, "IMAP4_SSL", FakeSeqImap)
    assert fetch_otp_imap(cfg, "demo@example.com", since_ts=time.time()) == "864209"


def test_build_authorize_url_preserves_server_params_and_local_pkce_rules():
    from urllib.parse import parse_qs, urlparse

    # 1. Server-issued NextAuth params must never be overwritten
    server_url = (
        "https://auth.openai.com/oauth/authorize"
        "?client_id=server_client_1"
        "&redirect_uri=https%3A%2F%2Fchatgpt.com%2Fapi%2Fauth%2Fcallback%2Fopenai"
        "&scope=openid+profile"
        "&code_challenge=SERVER_CHALLENGE_XYZ"
        "&code_challenge_method=S256"
        "&state=server_state_99"
    )
    built, verifier = account_factory._build_authorize_url(
        server_url, email="alice@example.com", is_nextauth=True
    )
    q = parse_qs(urlparse(built).query)
    assert q["client_id"] == ["server_client_1"]
    assert q["redirect_uri"] == ["https://chatgpt.com/api/auth/callback/openai"]
    assert q["scope"] == ["openid profile"]
    assert q["code_challenge"] == ["SERVER_CHALLENGE_XYZ"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["state"] == ["server_state_99"]
    assert q["login_hint"] == ["alice@example.com"]
    assert q["screen_hint"] == ["signup"]
    assert verifier == ""

    # 2. NextAuth URL with state but no code_challenge must NOT inject orphaned local PKCE
    state_only_url = "https://auth.openai.com/oauth/authorize?state=nextauth_state_1"
    built2, verifier2 = account_factory._build_authorize_url(
        state_only_url, email="alice@example.com", is_nextauth=True
    )
    q2 = parse_qs(urlparse(built2).query)
    assert q2["state"] == ["nextauth_state_1"]
    assert q2["client_id"] == [account_factory.CLIENT_ID]
    assert "code_challenge" not in q2
    assert verifier2 == ""

    # 3. Direct authorize flow (no NextAuth state) generates and retains local PKCE verifier
    direct_url = "https://auth.openai.com/oauth/authorize"
    built3, verifier3 = account_factory._build_authorize_url(
        direct_url, email="direct@example.com", is_nextauth=False
    )
    q3 = parse_qs(urlparse(built3).query)
    assert verifier3 and len(verifier3) >= 32
    assert q3["code_challenge"][0] != ""
    assert q3["code_challenge_method"] == ["S256"]


def test_header_scoping_sec_fetch_sec_ch_ua_host_check_and_region_locale():
    # Exact host check (no suffix spoofing)
    assert account_factory._is_chatgpt_host("chatgpt.com") is True
    assert account_factory._is_chatgpt_host("sub.chatgpt.com") is True
    assert account_factory._is_chatgpt_host("CHATGPT.COM.") is True
    assert account_factory._is_chatgpt_host("evilchatgpt.com") is False
    assert account_factory._is_chatgpt_host("chatgpt.com.evil.org") is False

    # Region locale mapping
    assert account_factory._region_locale_defaults("ID") == ("en-ID,id;q=0.9,en;q=0.8", "en-ID")
    assert account_factory._region_locale_defaults("VN") == ("vi-VN,vi;q=0.9,en;q=0.8", "vi-VN")
    assert account_factory._region_locale_defaults("SG") == ("en-SG,en;q=0.9", "en-SG")
    assert account_factory._region_locale_defaults("") == ("en-US,en;q=0.9", "en-US")

    base = {
        "accept-language": "en-ID,id;q=0.9,en;q=0.8",
        "user-agent": "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36",
        "referer": "https://chatgpt.com/auth/login",
    }

    # Navigation to /auth/login has document sec-fetch, sec-ch-ua, and NO oai-device-id / x-openai-target-*
    nav = account_factory._chatgpt_navigation_headers(base)
    assert nav["sec-fetch-dest"] == "document"
    assert nav["sec-fetch-mode"] == "navigate"
    assert nav["sec-fetch-site"] == "none"
    assert "sec-ch-ua" in nav and nav["sec-ch-ua-mobile"] == "?0"
    assert "oai-device-id" not in nav
    assert "x-openai-target-path" not in nav

    # NextAuth API path gets JSON sec-fetch + oai-device-id, but NOT x-openai-target-*
    csrf_hdrs = account_factory._chatgpt_api_headers(base, "/api/auth/csrf", device_id="did-1")
    assert csrf_hdrs["sec-fetch-dest"] == "empty"
    assert csrf_hdrs["sec-fetch-mode"] == "cors"
    assert csrf_hdrs["sec-fetch-site"] == "same-origin"
    assert csrf_hdrs["oai-device-id"] == "did-1"
    assert "x-openai-target-path" not in csrf_hdrs
    assert "x-openai-target-route" not in csrf_hdrs

    # /backend-api/ path gets BOTH oai-device-id and x-openai-target-*
    be_hdrs = account_factory._chatgpt_api_headers(base, "/backend-api/me", device_id="did-1")
    assert be_hdrs["oai-device-id"] == "did-1"
    assert be_hdrs["x-openai-target-path"] == "/backend-api/me"
    assert be_hdrs["x-openai-target-route"] == "/backend-api/me"

    # Hop to spoofed host never receives oai-device-id or x-openai-target-*
    spoof_hop = account_factory._hop_headers("https://evilchatgpt.com/backend-api/me", base, "did-1")
    assert "oai-device-id" not in spoof_hop
    assert "x-openai-target-path" not in spoof_hop
    assert "origin" not in spoof_hop
    assert spoof_hop["sec-fetch-dest"] == "document"
    assert spoof_hop["sec-fetch-mode"] == "navigate"

    # Hop to callback path on chatgpt.com must NOT receive oai-device-id or x-openai-target-*
    cb_hop = account_factory._hop_headers("https://chatgpt.com/api/auth/callback/openai?code=abc", base, "did-1")
    assert "oai-device-id" not in cb_hop
    assert "x-openai-target-path" not in cb_hop


def test_w3c_traceparent_and_datadog_alignment():
    import re

    hdrs = account_factory._auth_call_headers(
        {"user-agent": "Mozilla/5.0 Chrome/131.0.0.0", "oai-device-id": "should-be-stripped"},
        "nav_trace_1",
    )
    assert "oai-device-id" not in hdrs
    assert hdrs["sec-fetch-dest"] == "empty"
    assert hdrs["sec-fetch-mode"] == "cors"
    assert hdrs["sec-fetch-site"] == "same-origin"
    assert "sec-ch-ua" in hdrs

    tp = hdrs["traceparent"]
    m = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-01", tp)
    assert m is not None, tp
    trace_hex, parent_hex = m.group(1), m.group(2)
    assert int(trace_hex, 16) > 0
    assert int(parent_hex, 16) > 0
    assert str(int(trace_hex, 16)) == hdrs["x-datadog-trace-id"]
    assert str(int(parent_hex, 16)) == hdrs["x-datadog-parent-id"]
    assert hdrs["tracestate"] == "dd=s:1;o:rum"


def test_otp_extraction_ignores_address_id_keys_strips_html_and_prioritizes_labeled():
    payload = {
        "email": "user111222@example.com",
        "address": "addr222333@example.com",
        "from": "noreply333444@openai.com",
        "to": "inbox444555@example.com",
        "sender": "sender555666@openai.com",
        "recipient": "recip666777@example.com",
        "messageid": "777888",
        "message-id": "<888999@mail.openai.com>",
        "uid": "999000",
        "html": (
            "<style>.btn{color:#123456;background:#654321;}</style>"
            "<script>window.trackId = 246810;</script>"
            "<div>Reference 102030</div>"
            "<p>Your ChatGPT verification code is <strong>491827</strong>.</p>"
        ),
    }
    assert account_factory._find_code(payload) == "491827"

    # When only ignored metadata keys have 6-digit numbers, must return ""
    only_meta = {
        "email": "user111222@example.com",
        "from": "333444@openai.com",
        "to": "444555@example.com",
        "sender": "555666@openai.com",
        "recipient": "666777@example.com",
        "messageid": "777888",
        "message-id": "<888999@mail>",
        "uid": 999000,
    }
    assert account_factory._find_code(only_meta) == ""


def test_poll_session_ready_waits_for_secure_session_cookie_and_reassembles_chunks(monkeypatch):
    monkeypatch.setattr(account_factory.time, "sleep", lambda _s: None)

    class FakeJar:
        def __init__(self):
            self._items: dict[str, str] = {}

        def items(self):
            return list(self._items.items())

    class FakeResp:
        def __init__(self, status_code=200, json_data=None, headers=None):
            self.status_code = status_code
            self._json = json_data or {}
            self.headers = headers or {}

        def json(self):
            return self._json

    class PollingSession:
        def __init__(self):
            self.cookies = FakeJar()
            self.calls = 0

        def get(self, url, headers=None, proxies=None, timeout=25):
            self.calls += 1
            if self.calls == 1:
                # Round 1: accessToken present but __Secure-next-auth.session-token not set yet
                return FakeResp(200, {"accessToken": "tok_round_1"})
            if self.calls == 2:
                # Round 2: chunked __Secure-next-auth.session-token arrives
                self.cookies._items["__Secure-next-auth.session-token.1"] = "PART_B"
                self.cookies._items["__Secure-next-auth.session-token.0"] = "PART_A"
                return FakeResp(200, {"accessToken": "tok_round_2"})
            raise AssertionError("should have stopped polling once session cookie existed")

    sess = PollingSession()
    data, access_token, session_token, status = account_factory._poll_session_ready(
        sess,
        base_headers={"user-agent": "Mozilla/5.0 Chrome/131.0.0.0", "accept-language": "en-ID,id;q=0.9"},
        device_id="did-poll-1",
        proxies=None,
        max_rounds=4,
        delay_sec=0.01,
    )
    assert sess.calls == 2
    assert status == 200
    assert access_token == "tok_round_2"
    assert session_token == "PART_APART_B"
    assert data["accessToken"] == "tok_round_2"


def test_register_account_forwards_region_language_to_sentinel(monkeypatch):
    expected_token = _valid_jwt(email="iduser@example.com", account_id="acct_id_01")
    sentinel_calls: list[dict] = []
    seen_gets: list[tuple[str, dict]] = []

    class FakeResp:
        def __init__(self, status_code=200, *, json_data=None, text="", headers=None, url=""):
            self.status_code = status_code
            self._json_data = json_data
            self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
            self.headers = headers or {}
            self.url = url

        def json(self):
            return self._json_data if self._json_data is not None else json.loads(self.text or "{}")

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            seen_gets.append((url, dict(headers or {})))
            if url.endswith("/auth/login"):
                return FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return FakeResp(200, json_data={"csrfToken": "csrf_id"}, url=url)
            if "auth.openai.com/oauth/authorize" in url:
                return FakeResp(200, text="pw", url="https://auth.openai.com/create-account/password")
            if url.endswith("/api/accounts/email-otp/send"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/auth/session"):
                return FakeResp(
                    200,
                    json_data={"accessToken": expected_token, "sessionToken": "sess_id_1"},
                    headers={"set-cookie": "__Secure-next-auth.session-token=cookie_id_1; Path=/; Secure"},
                    url=url,
                )
            return FakeResp(200, text="ok", url=url)

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            if url.endswith("/api/auth/signin/openai"):
                return FakeResp(
                    200,
                    json_data={
                        "url": (
                            "https://auth.openai.com/oauth/authorize"
                            "?client_id=srv_cid&code_challenge=SRV_CH&code_challenge_method=S256&state=srv_st"
                        )
                    },
                    url=url,
                )
            if url.endswith("/api/accounts/user/register"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/email-otp/validate"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/create_account"):
                return FakeResp(
                    200,
                    json_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=cb_1"},
                    url=url,
                )
            raise AssertionError(f"Unexpected POST {url}")

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    def _capture_sentinel(*args, **kwargs):
        sentinel_calls.append(dict(kwargs))
        return {"token": "", "so_token": "", "oai_sc": "", "headers": {}, "flow": kwargs.get("flow", "")}

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(account_factory, "_sentinel_context", _capture_sentinel)
    monkeypatch.setattr(account_factory, "wait_for_otp", lambda *a, **kw: "123456")

    out = register_account(
        RegistrationConfig(
            email="iduser@example.com",
            password="Password!123",
            region="VN",
            mail=MailConfig(mode="manual", otp="123456"),
        )
    )
    assert out["success"] is True
    assert out["session_token"] == "cookie_id_1"
    assert "pkce_verifier" not in out
    assert sentinel_calls and all(c["language"] == "vi-VN" for c in sentinel_calls)
    assert all(c["accept_language"] == "vi-VN,vi;q=0.9,en;q=0.8" for c in sentinel_calls)
    auth_gets = [u for u, _ in seen_gets if "auth.openai.com/oauth/authorize" in u]
    assert auth_gets and "client_id=srv_cid" in auth_gets[0] and "code_challenge=SRV_CH" in auth_gets[0]


def test_detect_auth_lane_distinguishes_exact_paths():
    assert account_factory._detect_auth_lane("https://auth.openai.com/create-account/password") == "password_signup"
    assert account_factory._detect_auth_lane("https://auth.openai.com/email-verification") == "otp"
    assert account_factory._detect_auth_lane("https://auth.openai.com/create-account/check-email") == "otp"
    assert account_factory._detect_auth_lane("https://auth.openai.com/log-in") == "existing_account"
    assert account_factory._detect_auth_lane("https://auth.openai.com/log-in/password") == "existing_account"
    assert account_factory._detect_auth_lane("https://auth.openai.com/login/password") == "existing_account"
    assert account_factory._detect_auth_lane("https://auth.openai.com/log-in-or-create-account") == "unknown"
    assert account_factory._detect_auth_lane("https://auth.openai.com/") == "unknown"


def test_signin_form_encoding_retains_authorize_context_and_rejects_login_password(monkeypatch):
    from urllib.parse import parse_qs, urlparse

    # Context query params retained verbatim by _build_authorize_url
    ctx_url = (
        "https://auth.openai.com/oauth/authorize"
        "?state=st_ctx&code_challenge=CH_CTX&code_challenge_method=S256"
        "&ext-oai-did=did_srv_1&auth_session_logging_id=log_srv_2"
        "&login_hint=server%40example.com&screen_hint=signup"
    )
    built, verifier = account_factory._build_authorize_url(ctx_url, email="other@example.com", is_nextauth=True)
    q = parse_qs(urlparse(built).query)
    assert verifier == ""
    assert q["ext-oai-did"] == ["did_srv_1"]
    assert q["auth_session_logging_id"] == ["log_srv_2"]
    assert q["login_hint"] == ["server@example.com"]
    assert q["screen_hint"] == ["signup"]

    # End-to-end: signin uses form-urlencoded with callbackUrl=https://chatgpt.com/ and /log-in/password fails fast
    signin_posts: list[dict] = []

    class FakeResp:
        def __init__(self, status_code=200, *, json_data=None, text="", headers=None, url=""):
            self.status_code = status_code
            self._json_data = json_data
            self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
            self.headers = headers or {}
            self.url = url

        def json(self):
            return self._json_data if self._json_data is not None else json.loads(self.text or "{}")

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            if url.endswith("/auth/login"):
                return FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return FakeResp(200, json_data={"csrfToken": "csrf_form_1"}, url=url)
            if "auth.openai.com/oauth/authorize" in url:
                return FakeResp(200, text="login pw", url="https://auth.openai.com/log-in/password")
            raise AssertionError(f"Unexpected GET {url}")

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            if url.endswith("/api/auth/signin/openai"):
                signin_posts.append({"headers": dict(headers or {}), "json": json, "data": data})
                return FakeResp(200, json_data={"url": ctx_url}, url=url)
            raise AssertionError(f"Unexpected POST {url}")

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    with pytest.raises(RuntimeError, match="existing account login lane"):
        register_account(RegistrationConfig(email="existing@example.com", mail=MailConfig(mode="manual", otp="123456")))

    assert len(signin_posts) == 1
    assert signin_posts[0]["json"] is None
    assert signin_posts[0]["headers"]["content-type"] == "application/x-www-form-urlencoded"
    parsed_form = parse_qs(signin_posts[0]["data"])
    assert parsed_form["csrfToken"] == ["csrf_form_1"]
    assert parsed_form["callbackUrl"] == ["https://chatgpt.com/"]
    assert parsed_form["json"] == ["true"]


def test_authorize_continue_stage_urls_continue_following_and_passwordless_fallback(monkeypatch):
    expected_token = _valid_jwt(email="twolane@example.com", account_id="acct_twolane_01")
    seen_gets: list[tuple[str, dict]] = []
    seen_posts: list[dict] = []
    sentinel_stages: list[dict] = []

    class FakeResp:
        def __init__(self, status_code=200, *, json_data=None, text="", headers=None, url=""):
            self.status_code = status_code
            self._json_data = json_data
            self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
            self.headers = headers or {}
            self.url = url

        def json(self):
            return self._json_data if self._json_data is not None else json.loads(self.text or "{}")

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            seen_gets.append((url, dict(headers or {})))
            if url.endswith("/auth/login"):
                return FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return FakeResp(200, json_data={"csrfToken": "csrf_2l"}, url=url)
            if "auth.openai.com/oauth/authorize" in url:
                # Lands on unrecognized identifier page -> must invoke authorize/continue
                return FakeResp(200, text='{"documentNavigationId":"nav_init_1"}', url="https://auth.openai.com/log-in-or-create-account")
            if url == "https://auth.openai.com/email-verification":
                return FakeResp(200, text='{"documentNavigationId":"nav_verify_2"}', url=url)
            if url == "https://auth.openai.com/about-you":
                return FakeResp(200, text='{"documentNavigationId":"nav_about_3"}', url=url)
            if url.endswith("/api/accounts/email-otp/send"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/auth/session"):
                return FakeResp(
                    200,
                    json_data={"accessToken": expected_token, "sessionToken": "sess_2l"},
                    headers={"set-cookie": "__Secure-next-auth.session-token=cookie_2l; Path=/; Secure"},
                    url=url,
                )
            return FakeResp(200, text="ok", url=url)

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            seen_posts.append({"url": url, "headers": dict(headers or {}), "json": json, "data": data})
            if url.endswith("/api/auth/signin/openai"):
                return FakeResp(200, json_data={"url": "https://auth.openai.com/oauth/authorize?state=st_2l"}, url=url)
            if url.endswith("/api/accounts/authorize/continue"):
                return FakeResp(
                    200,
                    json_data={"continue_url": "/email-verification", "page": {"type": "email_otp_verification"}},
                    url=url,
                )
            if url.endswith("/api/accounts/passwordless/send-otp"):
                # Trigger passwordless_disabled fallback to password signup lane
                return FakeResp(400, json_data={"error": {"code": "passwordless_disabled"}}, url=url)
            if url.endswith("/api/accounts/user/register"):
                return FakeResp(200, json_data={"continue_url": "https://auth.openai.com/email-verification"}, url=url)
            if url.endswith("/api/accounts/email-otp/validate"):
                return FakeResp(200, json_data={"continue_url": "https://auth.openai.com/about-you"}, url=url)
            if url.endswith("/api/accounts/create_account"):
                return FakeResp(
                    200,
                    json_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=cb_2l"},
                    url=url,
                )
            raise AssertionError(f"Unexpected POST {url}")

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    def _fake_sentinel(session, device_id, flow, proxy, **kw):
        sentinel_stages.append({
            "flow": flow,
            "page_url": kw.get("page_url", ""),
            "include_so_token": kw.get("include_so_token"),
        })
        hdrs = {
            "OpenAI-Sentinel-Token": '{"p":"p1","c":"c1","id":"d1","flow":"' + flow + '"}',
            "OAI-Telemetry": "[1,null]",
        }
        if kw.get("include_so_token"):
            hdrs["OpenAI-Sentinel-SO-Token"] = '{"so":"s1","c":"c1","id":"d1","flow":"' + flow + '"}'
        return {"token": hdrs["OpenAI-Sentinel-Token"], "so_token": hdrs.get("OpenAI-Sentinel-SO-Token", ""), "oai_sc": "", "headers": hdrs}

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(account_factory, "_sentinel_context", _fake_sentinel)
    monkeypatch.setattr(account_factory, "wait_for_otp", lambda *a, **kw: "987654")

    out = register_account(
        RegistrationConfig(
            email="twolane@example.com",
            password="FallbackPassword!1",
            mail=MailConfig(mode="manual", otp="987654"),
        )
    )
    assert out["success"] is True
    assert out["password"] == "FallbackPassword!1"
    assert out["session_token"] == "cookie_2l"

    # authorize/continue sent exact email payload
    cont_post = [p for p in seen_posts if p["url"].endswith("/api/accounts/authorize/continue")][0]
    assert cont_post["json"] == {"username": {"kind": "email", "value": "twolane@example.com"}}

    # passwordless/send-otp was token-only, empty body, and stripped Content-Type
    pwless_post = [p for p in seen_posts if p["url"].endswith("/api/accounts/passwordless/send-otp")][0]
    assert pwless_post["data"] == b""
    assert pwless_post["json"] is None
    assert not any(k.lower() == "content-type" for k in pwless_post["headers"])
    assert "OpenAI-Sentinel-Token" in pwless_post["headers"]
    assert "OpenAI-Sentinel-SO-Token" not in pwless_post["headers"]
    assert pwless_post["headers"]["referer"] == "https://auth.openai.com/email-verification"

    # Stage continue_url GETs followed for both register and validate
    followed_urls = [u for u, _ in seen_gets]
    assert "https://auth.openai.com/email-verification" in followed_urls
    assert "https://auth.openai.com/about-you" in followed_urls

    # Stage page_url and referer bindings verified
    validate_post = [p for p in seen_posts if p["url"].endswith("/api/accounts/email-otp/validate")][0]
    assert validate_post["headers"]["referer"] == "https://auth.openai.com/email-verification"
    assert validate_post["headers"]["x-openai-document-navigation-id"] == "nav_verify_2"

    create_post = [p for p in seen_posts if p["url"].endswith("/api/accounts/create_account")][0]
    assert create_post["headers"]["referer"] == "https://auth.openai.com/about-you"
    assert create_post["headers"]["x-openai-document-navigation-id"] == "nav_about_3"

    # Sentinel stage page_url bindings
    assert any(s["flow"] == "oauth_create_account" and s["page_url"] == "https://auth.openai.com/about-you" for s in sentinel_stages)
    assert any(s["flow"] == "authorize_continue" and s["page_url"] == "https://auth.openai.com/email-verification" and s["include_so_token"] is False for s in sentinel_stages)


def test_fetch_otp_imap_date_filter_subject_fallback_and_html_strip(monkeypatch):
    from email.utils import formatdate

    now_ts = time.time()
    old_email = (
        b"From: OpenAI <noreply@openai.com>\r\n"
        b"To: demo@example.com\r\n"
        + f"Date: {formatdate(now_ts - 600, usegmt=True)}\r\n".encode("ascii")
        + b"Subject: Your ChatGPT code is 111222\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Verification code: 111222\r\n"
    )
    noisy_html_subject_email = (
        b"From: OpenAI <noreply@openai.com>\r\n"
        b"To: demo@example.com\r\n"
        + f"Date: {formatdate(now_ts + 10, usegmt=True)}\r\n".encode("ascii")
        + b"Subject: Your ChatGPT code is 718293\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><head><style>.x{color:#334455}</style><script>var n=445566;</script></head>"
        b"<body><p>Reference 102030. Please check subject.</p></body></html>\r\n"
    )
    empty_body_subject_email = (
        b"From: OpenAI <noreply@openai.com>\r\n"
        b"To: demo@example.com\r\n"
        + f"Date: {formatdate(now_ts + 20, usegmt=True)}\r\n".encode("ascii")
        + b"Subject: Your OpenAI verification code is 607080\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n\r\n"
    )

    def _make_imap(messages: dict[bytes, bytes]):
        class FakeImap:
            def __init__(self, host, port, timeout=15):
                pass

            def login(self, user, password):
                return ("OK", [b"ok"])

            def select(self, mailbox):
                return ("OK", [b"1"])

            def uid(self, command, *args):
                if command == "SEARCH":
                    return ("OK", [b" ".join(messages.keys())])
                if command == "FETCH":
                    return ("OK", [(args[0] + b" (BODY[])", messages[args[0]])])
                return ("BAD", [])

            def logout(self):
                return ("BYE", [])

        return FakeImap

    cfg = MailConfig(
        mode="imap",
        imap_host="imap.example.com",
        imap_user="demo@example.com",
        imap_password="pw",
    )

    # Message 1 is old (skipped by Date), message 2 is newer with noisy HTML body -> picks Subject code 718293
    monkeypatch.setattr(
        account_factory.imaplib,
        "IMAP4_SSL",
        _make_imap({b"1": noisy_html_subject_email, b"2": old_email}),
    )
    assert fetch_otp_imap(cfg, "demo@example.com", since_ts=now_ts) == "718293"

    # Only old message present -> returns ""
    monkeypatch.setattr(account_factory.imaplib, "IMAP4_SSL", _make_imap({b"1": old_email}))
    assert fetch_otp_imap(cfg, "demo@example.com", since_ts=now_ts) == ""

    # Empty body with code in Subject -> returns 607080
    monkeypatch.setattr(account_factory.imaplib, "IMAP4_SSL", _make_imap({b"1": empty_body_subject_email}))
    assert fetch_otp_imap(cfg, "demo@example.com", since_ts=now_ts) == "607080"


def test_oai_sc_cookie_scoped_to_auth_openai_domains():
    class FakeJar:
        def __init__(self):
            self.items: list[tuple[str, str, str]] = []

        def set(self, name, value, domain="", path=""):
            self.items.append((name, value, domain))

    session = SimpleNamespace(cookies=FakeJar())
    cfg = RegistrationConfig(email="scope@example.com")
    account_factory._seed_cookies(session, cfg, "did_scope_1", oai_sc="sc_scoped_1")

    did_domains = {domain for name, _, domain in session.cookies.items if name == "oai-did"}
    sc_domains = {domain for name, _, domain in session.cookies.items if name == "oai-sc"}
    assert did_domains == {"chatgpt.com", ".openai.com"}
    assert sc_domains == {"auth.openai.com", ".auth.openai.com"}
    assert "chatgpt.com" not in sc_domains


def test_accounts_ui_exposes_create_fields_and_extract_handoff():
    from pathlib import Path
    from api_python.main import AccountCreateBody

    tpl = Path(__file__).resolve().parents[1] / "api_python" / "templates" / "index.html"
    html = tpl.read_text(encoding="utf-8")

    for field_name in AccountCreateBody.model_fields:
        assert f'name="{field_name}"' in html, f"missing input name={field_name}"
        assert field_name in html, f"missing payload wiring for {field_name}"

    assert "Send token to Extract" in html
    assert "buildExtractSessionJson" in html
    assert "accessToken" in html

    body = AccountCreateBody(
        email="ui-sync@example.com",
        region="ID",
        otp_mode="api",
        otp_api_url="https://mailhook.example.com/otp",
        otp_api_method="GET",
        otp_provider="icloud_sidecar",
        otp_query_params={"peek": "true"},
        otp_keyword="OpenAI",
        otp_wait_ms=12000,
        excluded_otps=["111111", "222222"],
        seen_message_ids=["msg-1", "msg-2"],
        baseline_code="333333",
        sender_contains="openai.com",
        recipient_contains="ui-sync@example.com",
        otp_validate_flow="email_otp_validate",
        document_navigation_id="nav_ui_1",
        cookie_stable_id="stable_ui",
        cookie_obi="obi_ui",
        cookie_rg_context="rg_ui",
        cookie_iss_context="iss_ui",
        cf_clearance="cf_c",
        cf_bm="cf_b",
        cfuvid="cf_u",
        cflb="cf_l",
    )
    assert body.otp_wait_ms == 12000
    assert body.otp_query_params == {"peek": "true"}
    assert body.excluded_otps == ["111111", "222222"]
    assert body.seen_message_ids == ["msg-1", "msg-2"]
    assert body.cflb == "cf_l"
