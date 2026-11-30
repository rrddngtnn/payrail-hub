"""Offline tests for auto-rotate SID proxy retries and payrail_extract CLI rename."""
from __future__ import annotations

import base64
import importlib
import json
import os
import ssl
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import precheck, proxy_routing, upi_link_service as svc  # noqa: E402


def _make_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{hdr}.{body}.sig-test-placeholder"


def _valid_jwt(email: str = "retry@example.com", account_id: str = "acct_retry_01", ttl_sec: int = 3600) -> str:
    return _make_jwt(
        {
            "exp": int(time.time()) + ttl_sec,
            "https://api.openai.com/profile": {"email": email},
            "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
        }
    )


class _FakeCurlError(RuntimeError):
    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# proxy_routing.is_retryable_proxy_error classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Failed to perform, curl: (56) CONNECT tunnel failed, response 502"),
        RuntimeError("Received HTTP code 502 from proxy after CONNECT"),
        RuntimeError("Proxy CONNECT 502 Bad Gateway"),
        RuntimeError("Failed to perform, curl: (56) Recv failure: Connection reset by peer"),
        _FakeCurlError("recv failure", 56),
        ssl.SSLCertVerificationError("certificate verify failed: unable to get local issuer certificate"),
        RuntimeError("Failed to perform, curl: (60) SSL certificate problem: self-signed certificate"),
        _FakeCurlError("peer failed verification", 60),
        TimeoutError("connect timed out"),
        RuntimeError("Failed to perform, curl: (28) Operation timed out after 12000 milliseconds"),
        RuntimeError("Network request failed (chrome136): Read timed out"),
        _FakeCurlError("operation timed out", 28),
    ],
)
def test_is_retryable_proxy_error_positive_cases(exc: BaseException):
    assert proxy_routing.is_retryable_proxy_error(exc) is True


def test_is_retryable_proxy_error_follows_exception_cause():
    try:
        try:
            raise TimeoutError("proxy timed out")
        except TimeoutError as inner:
            raise RuntimeError("Network request failed (chrome136): opaque wrapper") from inner
    except RuntimeError as outer:
        assert proxy_routing.is_retryable_proxy_error(outer) is True


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("HTTP 400 Bad Request"),
        RuntimeError("HTTP 401 Unauthorized"),
        RuntimeError("HTTP 400: session timeout"),
        RuntimeError("HTTP 401: token timeout"),
        RuntimeError("token-401"),
        RuntimeError("HTTP 403 Forbidden"),
        RuntimeError("HTTP 500 Internal Server Error"),
        RuntimeError("HTTP 502 Bad Gateway"),
        RuntimeError("CONNECT tunnel failed, response 407"),
        ValueError("malformed json payload"),
    ],
)
def test_is_retryable_proxy_error_rejects_non_retryable_errors(exc: BaseException):
    assert proxy_routing.is_retryable_proxy_error(exc) is False


# ---------------------------------------------------------------------------
# precheck SID rotation retries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: RuntimeError("curl: (56) CONNECT tunnel failed, response 502"),
        lambda: _FakeCurlError("curl: (56) Recv failure", 56),
        lambda: ssl.SSLCertVerificationError("SSL certificate verify failed"),
        lambda: TimeoutError("connect timed out"),
    ],
)
def test_precheck_rotates_sid_on_retryable_proxy_errors_and_reuses_working_sid(monkeypatch, exc_factory):
    base_proxy = "http://res-id-Lsid-111111111-TTL-3600:pw@proxy.invalid:443"
    seen_proxies: list[tuple[str, str]] = []
    acct_calls = {"n": 0}

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        seen_proxies.append((url, proxy))
        if "accounts/check" in url:
            acct_calls["n"] += 1
            if acct_calls["n"] == 1:
                raise exc_factory()
            return (200, json.dumps({"accounts": [{"plan_type": "free", "account_id": "acct_retry_01"}]}))
        return (200, json.dumps({"state": "eligible"}))

    monkeypatch.setattr(precheck, "_http_get", fake_get)
    res = precheck.precheck_account_sync(_valid_jwt(), proxy=base_proxy, coupon="plus-1-month-free")

    assert res["ok"] is True
    assert res["eligible"] is True
    assert len(seen_proxies) == 3
    # Attempt 1 used base_proxy, attempt 2 rotated SID, coupon check reused working rotated SID
    assert seen_proxies[0][1] == base_proxy
    assert seen_proxies[1][1] != base_proxy
    assert "res-id-Lsid-" in seen_proxies[1][1]
    assert seen_proxies[2][1] == seen_proxies[1][1]


def test_precheck_preserves_proxy_on_first_attempt_success(monkeypatch):
    base_proxy = "http://res-id-Lsid-222222222-TTL-3600:pw@proxy.invalid:443"
    seen: list[str] = []

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        seen.append(proxy)
        if "accounts/check" in url:
            return (200, json.dumps({"accounts": [{"plan_type": "free"}]}))
        return (200, json.dumps({"state": "eligible"}))

    monkeypatch.setattr(precheck, "_http_get", fake_get)
    res = precheck.precheck_account_sync(_valid_jwt(), proxy=base_proxy, coupon="plus-1-month-free")
    assert res["ok"] is True
    assert seen == [base_proxy, base_proxy]


def test_precheck_caps_retries_at_three_attempts(monkeypatch):
    base_proxy = "http://user-sid-initial1-t-5:pw@proxy.invalid:8000"
    seen: list[str] = []

    def always_timeout(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        seen.append(proxy)
        raise TimeoutError("operation timed out")

    monkeypatch.setattr(precheck, "_http_get", always_timeout)
    res = precheck.precheck_account_sync(_valid_jwt(), proxy=base_proxy, coupon="plus-1-month-free")

    assert res["ok"] is False
    assert res["reason"] == "fetch-error"
    assert res["needs_proxy"] is True
    assert len(seen) == precheck.PRECHECK_PROXY_RETRY_ATTEMPTS == 3
    assert seen[0] == base_proxy
    assert seen[1] != base_proxy
    assert seen[2] != base_proxy
    assert len(set(seen)) == 3


@pytest.mark.parametrize("status_code", [400, 401])
def test_precheck_does_not_retry_http_400_or_401(monkeypatch, status_code: int):
    base_proxy = "http://user-sid-fixed123-t-5:pw@proxy.invalid:8000"
    seen: list[str] = []

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        seen.append(proxy)
        return (status_code, json.dumps({"detail": "application error"}))

    monkeypatch.setattr(precheck, "_http_get", fake_get)
    res = precheck.precheck_account_sync(_valid_jwt(), proxy=base_proxy, coupon="plus-1-month-free")

    assert res["ok"] is False
    assert len(seen) == 1
    assert seen[0] == base_proxy
    if status_code == 401:
        assert res["reason"] == "token-401"
    else:
        assert res["reason"] == "fetch-error"


@pytest.mark.parametrize("msg", ["HTTP 400 Bad Request", "HTTP 401 Unauthorized"])
def test_precheck_does_not_retry_application_error_exceptions(monkeypatch, msg: str):
    base_proxy = "http://user-sid-fixed456-t-5:pw@proxy.invalid:8000"
    seen: list[str] = []

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        seen.append(proxy)
        raise RuntimeError(msg)

    monkeypatch.setattr(precheck, "_http_get", fake_get)
    res = precheck.precheck_account_sync(_valid_jwt(), proxy=base_proxy, coupon="plus-1-month-free")
    assert res["ok"] is False
    assert len(seen) == 1
    assert seen[0] == base_proxy


def test_check_promos_sync_and_fallback_rotate_sid_on_proxy_failure(monkeypatch):
    base_proxy = "http://user_$RAND:pw@proxy.invalid:7778"
    calls: list[tuple[str, str]] = []
    coupon_tries = {"n": 0}

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        calls.append((url, proxy))
        if "accounts/check" in url:
            return (200, json.dumps({"accounts": [{"plan_type": "free"}]}))
        coupon_tries["n"] += 1
        if coupon_tries["n"] == 1:
            raise RuntimeError("curl: (56) Recv failure")
        return (200, json.dumps({"state": "eligible"}))

    monkeypatch.setattr(precheck, "_http_get", fake_get)
    res = precheck.check_promos_sync(_valid_jwt(), ["plus-1-month-free"], proxy=base_proxy)
    assert res["success"] is True
    assert res["promos"][0]["eligible"] is True
    assert len(calls) == 3
    assert calls[1][1] == base_proxy
    assert calls[2][1] != base_proxy
    assert "$RAND" not in calls[2][1]


# ---------------------------------------------------------------------------
# resolve_upi_access_token & _refresh_session_metadata SID rotation retries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: RuntimeError("Network request failed (chrome136): curl: (56) CONNECT tunnel failed, response 502"),
        lambda: RuntimeError("Network request failed (chrome136): curl: (56) Recv failure"),
        lambda: RuntimeError("Network request failed (chrome136): curl: (60) SSL certificate problem"),
        lambda: RuntimeError("Network request failed (chrome136): Operation timed out"),
    ],
)
def test_resolve_upi_access_token_rotates_sid_on_me_proxy_failure(monkeypatch, exc_factory):
    base_proxy = "http://res-in-Lsid-333333333-TTL-3600:pw@proxy.invalid:443"
    jwt_val = _valid_jwt()
    seen_proxies: list[str] = []

    class FakeClient:
        def __init__(self, proxy, **kwargs):
            self.base_proxy = proxy
            self.proxy = proxy
            self.ua = "Mozilla/5.0 test"
            self.accept_language = "en-IN,en;q=0.9"
            self.locale = "en-IN"
            self.sec_ch_ua = '"Chromium";v="136"'
            self.sec_ch_ua_platform = '"Windows"'
            self.device_id = "did-resolve-1"
            self.oai_session_id = "sid-resolve-1"
            self.session = SimpleNamespace(cookies={})
            self.closed = False

        def request(self, method, url, *, headers=None, proxy=None, **kwargs):
            seen_proxies.append(proxy)
            if len(seen_proxies) == 1:
                raise exc_factory()
            return (200, "{}", {})

        def close(self):
            self.closed = True

    monkeypatch.setattr(svc.http_client, "UpiHttpClient", FakeClient)
    resolved = svc.resolve_upi_access_token(jwt_val, proxy=base_proxy, region="IN")

    assert resolved == jwt_val
    assert len(seen_proxies) == 2
    assert seen_proxies[0] == base_proxy
    assert seen_proxies[1] != base_proxy
    assert "res-in-Lsid-" in seen_proxies[1]


def test_resolve_upi_access_token_caps_retries_and_skips_400_401(monkeypatch):
    base_proxy = "http://u-sid-orig1111-t-5:pw@proxy.invalid:8000"
    jwt_val = _valid_jwt()

    # Case 1: Exhausts 3 attempts on persistent timeout and raises
    timeout_proxies: list[str] = []

    class TimeoutClient:
        def __init__(self, proxy, **kwargs):
            self.base_proxy = proxy
            self.proxy = proxy
            self.ua = "Mozilla/5.0 test"
            self.accept_language = "en-IN,en;q=0.9"
            self.locale = "en-IN"
            self.sec_ch_ua = '"Chromium";v="136"'
            self.sec_ch_ua_platform = '"Windows"'
            self.device_id = "did-to-1"
            self.oai_session_id = "sid-to-1"
            self.session = SimpleNamespace(cookies={})

        def request(self, method, url, *, headers=None, proxy=None, **kwargs):
            timeout_proxies.append(proxy)
            raise TimeoutError("connect timed out")

        def close(self):
            pass

    monkeypatch.setattr(svc.http_client, "UpiHttpClient", TimeoutClient)
    with pytest.raises(TimeoutError):
        svc.resolve_upi_access_token(jwt_val, proxy=base_proxy, region="IN")
    assert len(timeout_proxies) == svc.RESOLVE_TOKEN_PROXY_RETRY_ATTEMPTS == 3
    assert len(set(timeout_proxies)) == 3

    # Case 2: HTTP 400 / 401 responses do NOT retry or rotate SID
    for code in (400, 401):
        status_proxies: list[str] = []

        class StatusClient(TimeoutClient):
            def request(self, method, url, *, headers=None, proxy=None, **kwargs):
                status_proxies.append(proxy)
                return (code, '{"detail":"bad"}', {})

        monkeypatch.setattr(svc.http_client, "UpiHttpClient", StatusClient)
        out = svc.resolve_upi_access_token(jwt_val, proxy=base_proxy, region="IN")
        assert out == jwt_val
        assert status_proxies == [base_proxy]

    # Case 3: Application HTTP 400/401 exception does NOT retry
    err_proxies: list[str] = []

    class AppErrClient(TimeoutClient):
        def request(self, method, url, *, headers=None, proxy=None, **kwargs):
            err_proxies.append(proxy)
            raise RuntimeError("HTTP 401 Unauthorized")

    monkeypatch.setattr(svc.http_client, "UpiHttpClient", AppErrClient)
    with pytest.raises(RuntimeError, match="HTTP 401"):
        svc.resolve_upi_access_token(jwt_val, proxy=base_proxy, region="IN")
    assert err_proxies == [base_proxy]


def test_refresh_session_metadata_rotates_sid_and_skips_401(monkeypatch):
    import curl_cffi.requests as curl_requests

    base_proxy = "http://res-id-Lsid-444444444-TTL-3600:pw@proxy.invalid:443"
    fresh_jwt = _valid_jwt(email="fresh@example.com", account_id="acct_fresh_01")
    seen_proxies: list[str] = []

    class FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.trust_env = True
            self.cookies = SimpleNamespace(set=lambda *a, **kw: None, items=lambda: [])
            self.closed = False

        def get(self, url, headers=None, proxies=None, timeout=30):
            p = (proxies or {}).get("https", "")
            seen_proxies.append(p)
            if len(seen_proxies) == 1:
                raise RuntimeError("curl: (56) CONNECT tunnel failed, response 502")
            return FakeResp(
                200,
                {
                    "accessToken": fresh_jwt,
                    "user": {"email": "fresh@example.com"},
                    "account": {"id": "acct_fresh_01", "planType": "free"},
                },
            )

        def close(self):
            self.closed = True

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    meta = svc._refresh_session_metadata("sess-cookie-val", base_proxy, "did-refresh-1")
    assert meta["accessToken"] == fresh_jwt
    assert meta["email"] == "fresh@example.com"
    assert len(seen_proxies) == 2
    assert seen_proxies[0] == base_proxy
    assert seen_proxies[1] != base_proxy
    assert "res-id-Lsid-" in seen_proxies[1]

    # HTTP 401 must NOT retry
    seen_401: list[str] = []

    class FakeSession401(FakeSession):
        def get(self, url, headers=None, proxies=None, timeout=30):
            seen_401.append((proxies or {}).get("https", ""))
            return FakeResp(401, {"detail": "unauthorized"})

    monkeypatch.setattr(curl_requests, "Session", FakeSession401)
    assert svc._refresh_session_metadata("sess-cookie-val", base_proxy, "did-refresh-1") == {}
    assert seen_401 == [base_proxy]


# ---------------------------------------------------------------------------
# CLI rename references (scripts/payrail_extract.py)
# ---------------------------------------------------------------------------


def test_payrail_extract_cli_rename_and_references():
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    scripts_dir = os.path.join(repo_root, "scripts")

    # Renamed CLI script exists, is importable, and no forwarding shim remains
    py_scripts = sorted(f for f in os.listdir(scripts_dir) if f.endswith(".py"))
    assert py_scripts == ["create_account.py", "payrail_extract.py"]

    mod = importlib.import_module("scripts.payrail_extract")
    assert callable(getattr(mod, "main", None))
    assert callable(getattr(mod, "_mask_proxy_url", None))

    # pyproject.toml console script points to scripts.payrail_extract:main
    pyproject_src = open(os.path.join(repo_root, "pyproject.toml"), encoding="utf-8").read()
    assert 'payrail-extract = "scripts.payrail_extract:main"' in pyproject_src

    # README references scripts/payrail_extract.py
    readme_src = open(os.path.join(repo_root, "README.md"), encoding="utf-8").read()
    assert "scripts/payrail_extract.py" in readme_src
