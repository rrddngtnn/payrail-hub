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
    monkeypatch.setattr(account_factory, "_sentinel", lambda *a, **kw: {})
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
