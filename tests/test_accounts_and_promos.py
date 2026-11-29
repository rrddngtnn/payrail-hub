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

        def post(self, url, headers=None, json=None, proxies=None, timeout=25, allow_redirects=True):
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
    from api_python.upi_link_service import normalize_access_token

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
