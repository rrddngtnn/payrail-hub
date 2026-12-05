"""Offline tests for opt-in NodeForwarder HTTP transport routing in account_factory."""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from typing import Any
from urllib.parse import urlparse

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import account_factory  # noqa: E402
from api_python.account_factory import MailConfig, RegistrationConfig, register_account  # noqa: E402


def _make_jwt(email: str = "demo@example.com") -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(
        json.dumps(
            {
                "exp": int(time.time()) + 3600,
                "https://api.openai.com/profile": {"email": email},
                "https://api.openai.com/auth": {"chatgpt_account_id": "acct_fwd_01"},
            }
        ).encode()
    ).rstrip(b"=").decode()
    return f"{hdr}.{body}.test-sig"


class _FakeCookieObj:
    def __init__(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
        self.name = name
        self.value = value
        self.domain = domain
        self.path = path


class _DomainAwareJar:
    """Minimal jar emulating curl_cffi Cookies.jar + .set(name, val, domain=..., path=...)."""

    def __init__(self) -> None:
        self._store: dict[tuple[str, str, str], _FakeCookieObj] = {}

    @property
    def jar(self) -> list[_FakeCookieObj]:
        return list(self._store.values())

    def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
        self._store[(domain, path, name)] = _FakeCookieObj(name, value, domain=domain, path=path)

    def get_by_name(self, name: str) -> dict[str, str]:
        return {c.domain: c.value for c in self._store.values() if c.name == name}


class _FakeResp:
    def __init__(
        self,
        status_code: int = 200,
        *,
        json_data: Any = None,
        text: str = "",
        headers: dict[str, Any] | None = None,
        url: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
        self.headers = headers or {}
        self.url = url

    def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text or "{}")


def test_disabled_default_uses_curl_session_and_emits_sanitized_diag(monkeypatch):
    monkeypatch.delenv("PAYRAIL_NODE_FORWARD_AUTH", raising=False)
    expected_token = _make_jwt("default@example.com")
    curl_calls: list[tuple[str, str]] = []

    def _forbid_forwarder(*args, **kwargs):
        raise AssertionError("NodeForwarder must not be instantiated when PAYRAIL_NODE_FORWARD_AUTH is unset")

    monkeypatch.setattr(account_factory, "NodeForwarder", _forbid_forwarder)

    class FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}
            self.cookies = _DomainAwareJar()

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            curl_calls.append(("GET", url))
            if url.endswith("/auth/login"):
                return _FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, json_data={"csrfToken": "csrf_def"}, url=url)
            if "auth.openai.com/oauth/authorize" in url:
                return _FakeResp(
                    200,
                    text='{"documentNavigationId":"nav_def_1"}',
                    url="https://auth.openai.com/log-in-or-create-account?state=SECRET_STATE_XYZ&code=SECRET_CODE_999#frag",
                )
            if url == "https://auth.openai.com/email-verification":
                return _FakeResp(200, text='{"documentNavigationId":"nav_def_2"}', url=url)
            if url.endswith("/api/accounts/email-otp/send"):
                return _FakeResp(200, json_data={"ok": True}, url=url)
            if "/api/auth/callback/openai" in url:
                return _FakeResp(302, headers={"Location": "/"}, url=url)
            if url.endswith("/api/auth/session"):
                return _FakeResp(
                    200,
                    json_data={"accessToken": expected_token, "sessionToken": "sess_def"},
                    headers={"set-cookie": "__Secure-next-auth.session-token=sess_def; Path=/; Secure"},
                    url=url,
                )
            return _FakeResp(200, text="ok", url=url)

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            curl_calls.append(("POST", url))
            if url.endswith("/api/auth/signin/openai"):
                return _FakeResp(200, json_data={"url": "https://auth.openai.com/oauth/authorize?state=st_def"}, url=url)
            if url.endswith("/api/accounts/authorize/continue"):
                return _FakeResp(
                    200,
                    json_data={"continue_url": "/create-account/password", "page": {"type": "create_account_password"}},
                    url=url,
                )
            if url.endswith("/api/accounts/user/register"):
                return _FakeResp(200, json_data={"continue_url": "https://auth.openai.com/email-verification"}, url=url)
            if url.endswith("/api/accounts/email-otp/validate"):
                return _FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/create_account"):
                return _FakeResp(
                    200,
                    json_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=cb_def"},
                    url=url,
                )
            raise AssertionError(f"Unexpected POST {url}")

        def close(self) -> None:
            pass

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(
        account_factory,
        "_sentinel_context",
        lambda *a, **kw: {"token": "", "so_token": "", "oai_sc": "", "headers": {}},
    )
    monkeypatch.setattr(account_factory, "wait_for_otp", lambda *a, **kw: "112233")

    steps: list[tuple[str, str, str]] = []
    out = register_account(
        RegistrationConfig(
            email="default@example.com",
            password="Password!123",
            mail=MailConfig(mode="manual", otp="112233"),
        ),
        step=lambda n, s, d: steps.append((n, s, d)),
    )
    assert out["success"] is True
    assert any(u.startswith("https://auth.openai.com/oauth/authorize") for _, u in curl_calls)
    assert any(u == "https://auth.openai.com/api/accounts/authorize/continue" for _, u in curl_calls)

    # Diagnostic detail emitted before authorize continue with lane and sanitized final_url only
    landing_idx = next(i for i, (n, _, _) in enumerate(steps) if n == "authorize landing")
    cont_idx = next(i for i, (n, _, _) in enumerate(steps) if n == "authorize continue")
    assert landing_idx < cont_idx
    _, status, detail = steps[landing_idx]
    assert status == "ok"
    assert detail == "lane=unknown; final_url=https://auth.openai.com/log-in-or-create-account"
    assert "SECRET_STATE_XYZ" not in detail
    assert "SECRET_CODE_999" not in detail
    assert "frag" not in detail


@pytest.mark.parametrize("continuation", ("signup", "login_direct", "login_redirect"))
def test_enabled_mode_routes_auth_via_forwarder_syncs_cookies_and_keeps_chatgpt_on_session(monkeypatch, continuation):
    monkeypatch.setenv("PAYRAIL_NODE_FORWARD_AUTH", "1")
    monkeypatch.setenv("PAYRAIL_NODE_BIN", "/custom/bin/node")
    monkeypatch.setenv("PAYRAIL_NODE_FORWARDER_SCRIPT", "/custom/scripts/forward.mjs")

    expected_token = _make_jwt("fwd@example.com")
    curl_calls: list[tuple[str, str]] = []
    created_sessions: list[Any] = []
    created_forwarders: list[Any] = []
    callback_url = f"{account_factory.CALLBACK_URL}?code=CALLBACK_CODE&state=CALLBACK_STATE"
    resume_url = f"{account_factory.AUTH_ORIGIN}/api/accounts/resume?request=RESUME_SECRET"

    class FakeForwarder:
        def __init__(self, script_path: str = "", node_bin: str = "", env: dict[str, str] | None = None) -> None:
            self.script_path = script_path
            self.node_bin = node_bin
            self.env = dict(env or {})
            self._jar: dict[str, str] = {}
            self.set_cookie_calls: list[tuple[str, str | None]] = []
            self.requests: list[dict[str, Any]] = []
            self.closed = False
            created_forwarders.append(self)

        @property
        def jar(self) -> dict[str, str]:
            return dict(self._jar)

        def set_cookie(self, name: str, value: str | None, *, timeout: float = 30.0) -> dict[str, Any]:
            self.set_cookie_calls.append((name, value))
            if value is None:
                self._jar.pop(name, None)
            else:
                self._jar[name] = value
            return {"ok": True}

        def request(
            self,
            url: str,
            method: str = "GET",
            headers: dict[str, Any] | None = None,
            body: Any = None,
            redirect: str = "manual",
            timeout: float = 30.0,
        ) -> dict[str, Any]:
            assert urlparse(url).hostname == "auth.openai.com", f"Non-auth URL routed to forwarder: {url}"
            self.requests.append(
                {
                    "method": method,
                    "url": url,
                    "headers": dict(headers or {}),
                    "body": body,
                    "redirect": redirect,
                    "jar_at_call": dict(self._jar),
                }
            )
            if url.startswith("https://auth.openai.com/oauth/authorize"):
                # Server redirects to landing page with query secrets and sets login_session cookie
                self._jar["login_session"] = "ls_from_authorize"
                return {
                    "id": len(self.requests),
                    "status": 302,
                    "headers": {"location": "/log-in-or-create-account?token=TOK_SECRET&code=CODE_SECRET"},
                    "body": "",
                    "jar": dict(self._jar),
                }
            if url.startswith("https://auth.openai.com/log-in-or-create-account"):
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "text/html"},
                    "body": '{"documentNavigationId":"nav_fwd_1"}',
                    "jar": dict(self._jar),
                }
            if url == "https://auth.openai.com/api/accounts/authorize/continue":
                self._jar["auth_step"] = "after_continue"
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps(
                        {"continue_url": "/email-verification", "page": {"type": "email_otp_verification"}}
                    ),
                    "jar": dict(self._jar),
                }
            if url == "https://auth.openai.com/api/accounts/passwordless/send-otp":
                # Trigger fallback to password signup lane so both lanes are exercised via forwarder
                return {
                    "id": len(self.requests),
                    "status": 400,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({"error": {"code": "passwordless_disabled"}}),
                    "jar": dict(self._jar),
                }
            if url == "https://auth.openai.com/api/accounts/user/register":
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({"continue_url": "https://auth.openai.com/email-verification"}),
                    "jar": dict(self._jar),
                }
            if url == "https://auth.openai.com/email-verification":
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "text/html"},
                    "body": '{"documentNavigationId":"nav_fwd_verify"}',
                    "jar": dict(self._jar),
                }
            if url == "https://auth.openai.com/api/accounts/email-otp/send":
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({"ok": True}),
                    "jar": dict(self._jar),
                }
            if url == "https://auth.openai.com/api/accounts/email-otp/validate":
                next_url = {
                    "signup": "https://auth.openai.com/about-you",
                    "login_direct": callback_url,
                    "login_redirect": resume_url,
                }[continuation]
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({"continue_url": next_url}),
                    "jar": dict(self._jar),
                }
            if url == resume_url:
                return {"status": 302, "headers": {"location": callback_url}, "jar": dict(self._jar)}
            if url == "https://auth.openai.com/about-you":
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "text/html"},
                    "body": '{"documentNavigationId":"nav_fwd_about"}',
                    "jar": dict(self._jar),
                }
            if url == "https://auth.openai.com/api/accounts/create_account":
                self._jar["oai-sc"] = "sc_from_forwarder"
                return {
                    "id": len(self.requests),
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({"continue_url": resume_url}),
                    "jar": dict(self._jar),
                }
            raise AssertionError(f"Unexpected forwarded request: {method} {url}")

        def close(self) -> None:
            self.closed = True

    class FakeSession:
        def __init__(self, *args, **kwargs) -> None:
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}
            self.cookies = _DomainAwareJar()
            self.closed = False
            created_sessions.append(self)

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            assert urlparse(url).hostname != "auth.openai.com", f"Auth URL bypassed forwarder: {url}"
            curl_calls.append(("GET", url))
            if url.endswith("/auth/login"):
                self.cookies.set("__Host-next-auth.csrf-token", "nextauth_only_secret", domain="chatgpt.com", path="/")
                return _FakeResp(200, text="ok", url=url)
            if url.endswith("/api/auth/csrf"):
                return _FakeResp(200, json_data={"csrfToken": "csrf_fwd"}, url=url)
            if "/api/auth/callback/openai" in url:
                assert url == callback_url
                assert allow_redirects is False
                assert self.cookies.get_by_name("__Secure-next-auth.state") == {"chatgpt.com": "state_fwd"}
                self.cookies.set("__Secure-next-auth.session-token.0", "sess_", domain="chatgpt.com")
                self.cookies.set("__Secure-next-auth.session-token.1", "fwd", domain="chatgpt.com")
                return _FakeResp(302, headers={"Location": "/"}, url=url)
            if url == f"{account_factory.CHATGPT_ORIGIN}/":
                return _FakeResp(200, text="home", url=url)
            if url.endswith("/api/auth/session"):
                assert self.cookies.get_by_name("__Secure-next-auth.session-token.1") == {"chatgpt.com": "fwd"}
                return _FakeResp(200, json_data={"accessToken": expected_token}, url=url)
            raise AssertionError(f"Unexpected curl GET {url}")

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            assert urlparse(url).hostname != "auth.openai.com", f"Auth URL bypassed forwarder: {url}"
            curl_calls.append(("POST", url))
            if url.endswith("/api/auth/signin/openai"):
                self.cookies.set("__Secure-next-auth.state", "state_fwd", domain="chatgpt.com")
                return _FakeResp(
                    200,
                    json_data={"url": "https://auth.openai.com/oauth/authorize?state=st_fwd"},
                    url=url,
                )
            raise AssertionError(f"Unexpected curl POST {url}")

        def close(self) -> None:
            self.closed = True

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(account_factory, "NodeForwarder", FakeForwarder)

    sentinel_round = {"n": 0}

    def _fake_sentinel(session, device_id, flow, proxy, **kw):
        sentinel_round["n"] += 1
        return {
            "token": '{"p":"primary"}',
            "so_token": '{"so":"secondary"}',
            "oai_sc": f"sc_round_{sentinel_round['n']}",
            "headers": {"OpenAI-Sentinel-Token": '{"p":"primary"}', "OAI-Telemetry": "[1,null]"},
        }

    monkeypatch.setattr(account_factory, "_sentinel_context", _fake_sentinel)
    monkeypatch.setattr(account_factory, "wait_for_otp", lambda *a, **kw: "778899")

    steps: list[tuple[str, str, str]] = []
    out = register_account(
        RegistrationConfig(
            email="fwd@example.com",
            password="ForwardPassword!1",
            proxy="http://proxy.local:8080",
            mail=MailConfig(mode="manual", otp="778899"),
            cf_clearance="cf_seed_val",
        ),
        step=lambda n, s, d: steps.append((n, s, d)),
    )

    assert out["success"] is True
    assert out["access_token"] == expected_token
    assert out["session_token"] == "sess_fwd"

    # Forwarder configured from env knobs + proxy env and closed cleanly
    assert len(created_forwarders) == 1
    fwd = created_forwarders[0]
    assert fwd.node_bin == "/custom/bin/node"
    assert fwd.script_path == "/custom/scripts/forward.mjs"
    assert fwd.env["HTTPS_PROXY"] == "http://proxy.local:8080"
    assert fwd.env["NODE_USE_ENV_PROXY"] == "1"
    assert fwd.closed is True
    assert created_sessions[0].closed is True

    # chatgpt.com calls remained on curl session
    curl_urls = [u for _, u in curl_calls]
    assert "https://chatgpt.com/auth/login" in curl_urls
    assert "https://chatgpt.com/api/auth/csrf" in curl_urls
    assert "https://chatgpt.com/api/auth/signin/openai" in curl_urls
    assert curl_urls.count(callback_url) == 1
    assert curl_urls.count("https://chatgpt.com/api/auth/session") == 1
    assert curl_urls.index(callback_url) < curl_urls.index("https://chatgpt.com/api/auth/session")

    # auth.openai.com calls all went through NodeForwarder
    fwd_paths = [(r["method"], urlparse(r["url"]).path) for r in fwd.requests]
    assert ("GET", "/oauth/authorize") in fwd_paths
    assert ("GET", "/log-in-or-create-account") in fwd_paths
    assert ("POST", "/api/accounts/authorize/continue") in fwd_paths
    assert ("POST", "/api/accounts/passwordless/send-otp") in fwd_paths
    assert ("POST", "/api/accounts/user/register") in fwd_paths
    assert ("GET", "/email-verification") in fwd_paths
    assert ("GET", "/api/accounts/email-otp/send") in fwd_paths
    assert ("POST", "/api/accounts/email-otp/validate") in fwd_paths
    assert fwd_paths.count(("GET", "/about-you")) == (continuation == "signup")
    assert fwd_paths.count(("POST", "/api/accounts/create_account")) == (continuation == "signup")
    assert fwd_paths.count(("GET", "/api/accounts/resume")) == (continuation != "login_direct")

    # Cookies synced: session -> forwarder (seeded + rotated oai-sc) and forwarder -> session
    synced_names = {name for name, _ in fwd.set_cookie_calls}
    assert "oai-did" in synced_names
    assert "cf_clearance" in synced_names
    assert "oai-sc" in synced_names
    # chatgpt.com-only NextAuth cookie must not leak into forwarder
    assert "__Host-next-auth.csrf-token" not in synced_names
    assert "__Secure-next-auth.state" not in synced_names

    cont_req = next(r for r in fwd.requests if r["url"].endswith("/api/accounts/authorize/continue"))
    assert cont_req["jar_at_call"]["login_session"] == "ls_from_authorize"
    assert cont_req["jar_at_call"]["oai-sc"] == "sc_round_1"
    assert json.loads(cont_req["body"]) == {"username": {"kind": "email", "value": "fwd@example.com"}}

    # Cookies returned by forwarder mirrored back onto curl session jar
    sess_jar = created_sessions[0].cookies
    assert sess_jar.get_by_name("login_session").get("auth.openai.com") == "ls_from_authorize"
    assert sess_jar.get_by_name("auth_step").get("auth.openai.com") == "after_continue"
    oai_sc_domains = sess_jar.get_by_name("oai-sc")
    if continuation == "signup":
        assert oai_sc_domains.get("auth.openai.com") == "sc_from_forwarder"
    assert "chatgpt.com" not in oai_sc_domains

    # Diagnostic step contains lane and sanitized final_url only (no tokens/codes/cookies)
    landing_steps = [(i, s, d) for i, (n, s, d) in enumerate(steps) if n == "authorize landing"]
    assert len(landing_steps) == 1
    landing_idx, status, detail = landing_steps[0]
    cont_idx = next(i for i, (n, _, _) in enumerate(steps) if n == "authorize continue")
    assert landing_idx < cont_idx
    assert status == "ok"
    assert detail == "lane=unknown; final_url=https://auth.openai.com/log-in-or-create-account"
    assert "TOK_SECRET" not in detail
    assert "CODE_SECRET" not in detail
    assert "ls_from_authorize" not in detail
    assert "778899" not in detail
    continuation_details = " ".join(detail for name, _, detail in steps if name == "account continue")
    assert "/api/auth/callback/openai" in continuation_details
    assert all(secret not in continuation_details for secret in ("CALLBACK_CODE", "CALLBACK_STATE", "RESUME_SECRET"))
