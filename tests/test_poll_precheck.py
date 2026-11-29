"""Offline tests for api_python.poll_fallback, api_python.precheck, /api/precheck, and CLI --precheck."""
from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import poll_fallback, precheck  # noqa: E402
from api_python.poll_fallback import (  # noqa: E402
    StripePollFailure,
    build_intent_url,
    extract_intent_id,
    extract_intent_redirect,
    inspect_poll_payload,
)


def _make_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{hdr}.{body}.sig-placeholder-1234567890"


def _valid_jwt(email: str = "user@example.com", account_id: str = "acct_12345", ttl_sec: int = 3600) -> str:
    return _make_jwt(
        {
            "exp": int(time.time()) + ttl_sec,
            "https://api.openai.com/profile": {"email": email},
            "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
        }
    )


def _asgi_call(app, method: str, path: str, *, json_body: dict | None = None, headers: dict[str, str] | None = None):
    raw_body = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    hdr_list = [(b"host", b"localhost")]
    if json_body is not None:
        hdr_list.append((b"content-type", b"application/json"))
        hdr_list.append((b"content-length", str(len(raw_body)).encode()))
    for k, v in (headers or {}).items():
        hdr_list.append((k.lower().encode(), v.encode()))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": hdr_list,
        "client": ("127.0.0.1", 12345),
        "server": ("localhost", 8104),
    }

    async def run():
        sent = False
        status = 500
        resp_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg):
            nonlocal status, resp_headers
            if msg["type"] == "http.response.start":
                status = msg["status"]
                resp_headers = msg.get("headers", [])
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        await app(scope, receive, send)
        raw_out = b"".join(chunks).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw_out) if raw_out else {}
        except json.JSONDecodeError:
            parsed = raw_out
        return status, resp_headers, parsed

    return asyncio.run(run())


# ---------------------------------------------------------------------------
# #5 Poll fail-fast + intent fallback tests
# ---------------------------------------------------------------------------


def test_inspect_poll_payload_generic_decline_fail_fast():
    payload = {
        "id": "cs_live_123",
        "submission_attempt": {
            "state": "failed",
            "payment_error": {
                "code": "setup_attempt_failed",
                "decline_code": "generic_decline",
                "message": "Your payment method was declined.",
                "type": "card_error",
            },
        },
    }
    err = inspect_poll_payload(payload)
    assert isinstance(err, StripePollFailure)
    assert isinstance(err, RuntimeError)
    assert err.stage == "stripe_poll"
    assert err.reason_code == "payment_attempt_failed"
    assert err.payment_error["code"] == "setup_attempt_failed"
    assert err.payment_error["decline_code"] == "generic_decline"
    assert "setup_attempt_failed" in err.detail
    assert "generic_decline" in err.detail


@pytest.mark.parametrize(
    "state,expected_reason",
    [
        ("failed", "payment_attempt_failed"),
        ("declined", "payment_attempt_declined"),
        ("canceled", "payment_attempt_canceled"),
        ("CANCELLED", "payment_attempt_canceled"),
    ],
)
def test_inspect_poll_payload_terminal_states(state: str, expected_reason: str):
    payload = {
        "submission_attempt": {
            "state": state,
            "payment_error": {
                "error": {
                    "code": "payment_failed",
                    "decline_code": "do_not_honor",
                    "message": "Declined by issuer",
                }
            },
        }
    }
    err = inspect_poll_payload(payload)
    assert isinstance(err, StripePollFailure)
    assert err.reason_code == expected_reason
    assert err.payment_error["code"] == "payment_failed"
    assert err.payment_error["decline_code"] == "do_not_honor"


def test_inspect_poll_payload_non_terminal_returns_none():
    for payload in (
        None,
        "raw-text",
        {},
        {"submission_attempt": {"state": "processing"}},
        {"submission_attempt": {"state": "requires_approval"}},
        {"submission_attempt": {"state": "requires_action"}},
        {"submission_attempt": {"state": "succeeded"}},
        {"status": "open", "payment_intent": {"id": "pi_1", "status": "requires_payment_method"}},
    ):
        assert inspect_poll_payload(payload) is None


def test_inspect_poll_payload_expired_session():
    err = inspect_poll_payload({"id": "cs_live_1", "status": "expired"})
    assert isinstance(err, StripePollFailure)
    assert err.reason_code == "session_expired"


def test_extract_intent_id_variants():
    assert extract_intent_id({"payment_intent": {"id": "pi_3Abc123"}}) == ("payment_intent", "pi_3Abc123")
    assert extract_intent_id({"setup_intent": {"id": "seti_1Xyz999"}}) == ("setup_intent", "seti_1Xyz999")
    assert extract_intent_id({"payment_intent": "pi_plain_str"}) == ("payment_intent", "pi_plain_str")
    assert extract_intent_id({"submission_attempt": {"setup_intent": {"id": "seti_nested"}}}) == (
        "setup_intent",
        "seti_nested",
    )
    assert extract_intent_id({"object": "payment_intent", "id": "pi_direct"}) == ("payment_intent", "pi_direct")
    assert extract_intent_id({"status": "open"}) == ("", "")
    assert extract_intent_id("not-a-dict") == ("", "")


def test_build_intent_url_shapes():
    url_pi = build_intent_url("payment_intent", "pi_3Abc", "pk_live_abc", "pi_3Abc_secret_xyz")
    assert url_pi == "https://api.stripe.com/v1/payment_intents/pi_3Abc?key=pk_live_abc&client_secret=pi_3Abc_secret_xyz"

    url_seti = build_intent_url("setup_intent", "seti_1Xyz", "pk_live_abc")
    assert url_seti == "https://api.stripe.com/v1/setup_intents/seti_1Xyz?key=pk_live_abc"

    url_inferred = build_intent_url("", "seti_auto", "pk_live_abc", "seti_auto_secret_1")
    assert url_inferred == "https://api.stripe.com/v1/setup_intents/seti_auto?key=pk_live_abc&client_secret=seti_auto_secret_1"

    url_from_payload = build_intent_url(
        "payment_intent",
        "pi_from_payload",
        "pk_live_abc",
        payload={"payment_intent": {"id": "pi_from_payload", "client_secret": "pi_from_payload_secret_abc"}},
    )
    assert url_from_payload == (
        "https://api.stripe.com/v1/payment_intents/pi_from_payload"
        "?key=pk_live_abc&client_secret=pi_from_payload_secret_abc"
    )

    with pytest.raises(ValueError):
        build_intent_url("unknown_kind", "x_1", "pk_live_abc")
    with pytest.raises(ValueError):
        build_intent_url("payment_intent", "", "pk_live_abc")
    with pytest.raises(ValueError):
        build_intent_url("payment_intent", "pi_1", "")


def test_extract_intent_redirect_universal_structures_and_regex():
    # 1. next_action.redirect_to_url.url (Stripe authorize hop)
    p1 = {
        "id": "pi_1",
        "next_action": {
            "type": "redirect_to_url",
            "redirect_to_url": {
                "return_url": "https://chatgpt.com/checkout/success?checkout_session_id=cs_1",
                "url": "https://pm-redirects.stripe.com/authorize/acct_123/pa_nonce_abc",
            },
        },
    }
    assert extract_intent_redirect(p1) == "https://pm-redirects.stripe.com/authorize/acct_123/pa_nonce_abc"

    # 2. next_action.upi_handle_redirect_or_display_qr_code (hosted_instructions_url and qr_code.data)
    p2 = {
        "next_action": {
            "upi_handle_redirect_or_display_qr_code": {
                "hosted_instructions_url": "https://payments.stripe.com/upi/instructions/abc123",
                "qr_code": {"data": "upi://pay?pa=merchant@bank&am=10"},
            }
        }
    }
    assert extract_intent_redirect(p2) == "https://payments.stripe.com/upi/instructions/abc123"

    p2_qr_only = {
        "next_action": {
            "upi_handle_redirect_or_display_qr_code": {
                "qr_code": {"data": "upi://pay?pa=merchant@bank&am=10"},
            }
        }
    }
    assert extract_intent_redirect(p2_qr_only) == "upi://pay?pa=merchant@bank&am=10"

    # 2b. next_action.display_upi_qr_code
    p2_display = {
        "next_action": {
            "display_upi_qr_code": {
                "hosted_instructions_url": "https://payments.stripe.com/upi/instructions/display123",
                "qr_code": {"data": "upi://pay?pa=merchant@bank&am=20"},
            }
        }
    }
    assert extract_intent_redirect(p2_display) == "https://payments.stripe.com/upi/instructions/display123"

    p2_display_qr = {
        "next_action": {
            "display_upi_qr_code": {
                "qr_code": {"image_url_png": "https://payments.stripe.com/upi/qr/img.png"},
            }
        }
    }
    assert extract_intent_redirect(p2_display_qr) == "https://payments.stripe.com/upi/qr/img.png"

    # 3. Other rail next_action (e.g. Pix / iDEAL / Midtrans) — rail-agnostic
    p3 = {
        "next_action": {
            "pix_display_qr_code": {
                "hosted_instructions_url": "https://payments.stripe.com/pix/instructions/pix_999",
            }
        }
    }
    assert extract_intent_redirect(p3) == "https://payments.stripe.com/pix/instructions/pix_999"

    # 4. Case-insensitive regex fallback on raw text / non-standard fields
    assert (
        extract_intent_redirect("Redirect: HTTPS://PM-REDIRECTS.STRIPE.COM/authorize/acct_1/pa_nonce_2)")
        == "HTTPS://PM-REDIRECTS.STRIPE.COM/authorize/acct_1/pa_nonce_2"
    )
    assert (
        extract_intent_redirect({"blob": "open HTTPS://APP.MIDTRANS.COM/snap/v4/redirection/tok-77 now"})
        == "HTTPS://APP.MIDTRANS.COM/snap/v4/redirection/tok-77"
    )
    assert (
        extract_intent_redirect({"info": "visit https://gateway.example.net/payments/authorize?id=42"})
        == "https://gateway.example.net/payments/authorize?id=42"
    )

    # 5. Merchant return_url alone must NOT be misidentified as payment redirect
    p_return_only = {
        "return_url": "https://chatgpt.com/checkout/success?checkout_session_id=cs_1",
        "url": "https://api.stripe.com/v1/payment_intents/pi_1",
    }
    assert extract_intent_redirect(p_return_only) == ""


# ---------------------------------------------------------------------------
# #6 Account pre-check tests
# ---------------------------------------------------------------------------


def test_precheck_empty_and_expired_jwt_no_network(monkeypatch):
    called = []

    def fail_if_called(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("network must not be called")

    monkeypatch.setattr(precheck, "_http_get", fail_if_called)

    res_empty = asyncio.run(precheck.precheck_account("   "))
    assert res_empty["ok"] is False
    assert res_empty["token_ok"] is False
    assert res_empty["eligible"] is False
    assert res_empty["reason"] == "empty-token"
    assert res_empty["needs_proxy"] is False

    res_invalid = asyncio.run(precheck.precheck_account("not-a-valid-jwt-token"))
    assert res_invalid["ok"] is False
    assert res_invalid["token_ok"] is False
    assert res_invalid["eligible"] is False
    assert res_invalid["reason"] == "invalid-token-format"
    assert res_invalid["needs_proxy"] is False

    expired_jwt = _valid_jwt(email="expired@example.com", account_id="acct_exp", ttl_sec=-60)
    res_exp = asyncio.run(precheck.precheck_account(expired_jwt))
    assert res_exp["ok"] is False
    assert res_exp["token_ok"] is False
    assert res_exp["eligible"] is False
    assert res_exp["reason"] == "jwt-expired"
    assert res_exp["email"] == "expired@example.com"
    assert res_exp["account_id"] == "acct_exp"
    assert res_exp["needs_proxy"] is False
    assert called == []


def test_precheck_free_account_eligible(monkeypatch):
    calls: list[tuple[str, dict, str, float]] = []

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        calls.append((url, dict(headers), proxy, timeout))
        if "accounts/check" in url:
            return (200, json.dumps({"accounts": [{"plan_type": "free", "account_id": "acct_free_1"}]}))
        if "promo_campaign/check_coupon" in url:
            assert f"coupon={precheck.DEFAULT_COUPON}" in url
            assert "is_coupon_from_query_param=true" in url
            return (200, json.dumps({"state": "eligible"}))
        raise AssertionError(f"unexpected url: {url}")

    for k in list(os.environ):
        if k.startswith("PAYRAIL_PROMO"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(precheck, "_http_get", fake_get)
    monkeypatch.setenv("PAYRAIL_PRECHECK_TIMEOUT", "7")

    tok = _valid_jwt(email="free@example.com", account_id="acct_free_1")
    res = asyncio.run(precheck.precheck_account(tok, proxy="http://u:p@proxy.example:8080"))

    assert res == {
        "ok": True,
        "token_ok": True,
        "plan_type": "free",
        "already_paid": False,
        "coupon_state": "eligible",
        "eligible": True,
        "reason": "ok",
        "email": "free@example.com",
        "account_id": "acct_free_1",
        "needs_proxy": False,
    }
    assert len(calls) == 2
    assert calls[0][3] == 7.0
    assert calls[0][2] == "http://u:p@proxy.example:8080"
    assert calls[1][1]["Authorization"] == f"Bearer {tok}"


@pytest.mark.parametrize(
    "acct_payload,expected_plan",
    [
        ({"accounts": [{"plan_type": "plus"}]}, "plus"),
        ({"accounts": [{"subscription_plan": "pro"}]}, "pro"),
        ({"accounts": [{"plan": "team"}]}, "team"),
        (
            {
                "account_ordering": ["acct_1"],
                "accounts": {
                    "acct_1": {
                        "account": {"plan_type": "plus", "account_id": "acct_1"},
                        "entitlement": {"subscription_plan": "chatgptplusplan"},
                    }
                },
            },
            "plus",
        ),
    ],
)
def test_precheck_already_paid_plans(monkeypatch, acct_payload: dict, expected_plan: str):
    seen_urls: list[str] = []

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        seen_urls.append(url)
        return (200, json.dumps(acct_payload))

    monkeypatch.setattr(precheck, "_http_get", fake_get)

    res = asyncio.run(precheck.precheck_account(_valid_jwt()))
    assert res["ok"] is True
    assert res["token_ok"] is True
    assert res["plan_type"] == expected_plan
    assert res["already_paid"] is True
    assert res["eligible"] is False
    assert res["reason"] == "already-paid"
    assert res["needs_proxy"] is False
    # Coupon endpoint must not be hit once account is already paid
    assert len(seen_urls) == 1


def test_precheck_token_401(monkeypatch):
    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        return (401, json.dumps({"detail": "Unauthorized"}))

    monkeypatch.setattr(precheck, "_http_get", fake_get)

    res = asyncio.run(precheck.precheck_account(_valid_jwt()))
    assert res["ok"] is False
    assert res["token_ok"] is False
    assert res["eligible"] is False
    assert res["reason"] == "token-401"
    assert res["needs_proxy"] is False


def test_precheck_coupon_already_redeemed_and_not_eligible(monkeypatch):
    def make_fake(coupon_body: dict):
        def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
            if "accounts/check" in url:
                return (200, json.dumps({"accounts": [{"plan_type": "free"}]}))
            return (200, json.dumps(coupon_body))

        return fake_get

    monkeypatch.setattr(precheck, "_http_get", make_fake({"state": "already_redeemed"}))
    res1 = asyncio.run(precheck.precheck_account(_valid_jwt()))
    assert res1["ok"] is True
    assert res1["token_ok"] is True
    assert res1["coupon_state"] == "already_redeemed"
    assert res1["eligible"] is False
    assert res1["reason"] == "already-redeemed"

    monkeypatch.setattr(
        precheck,
        "_http_get",
        make_fake({"state": "not_eligible", "redemption": {"redeemed_by_user": True}}),
    )
    res2 = asyncio.run(precheck.precheck_account(_valid_jwt()))
    assert res2["coupon_state"] == "already_redeemed"
    assert res2["eligible"] is False
    assert res2["reason"] == "already-redeemed"

    monkeypatch.setattr(precheck, "_http_get", make_fake({"state": "not_eligible"}))
    res3 = asyncio.run(precheck.precheck_account(_valid_jwt()))
    assert res3["ok"] is True
    assert res3["coupon_state"] == "not_eligible"
    assert res3["eligible"] is False
    assert res3["reason"] == "not-eligible"


def test_precheck_coupon_check_failed_and_network_error(monkeypatch):
    def fake_coupon_500(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        if "accounts/check" in url:
            return (200, json.dumps({"accounts": [{"plan_type": "free"}]}))
        return (500, "internal error")

    monkeypatch.setattr(precheck, "_http_get", fake_coupon_500)
    res_500 = asyncio.run(precheck.precheck_account(_valid_jwt()))
    assert res_500["ok"] is False
    assert res_500["token_ok"] is True
    assert res_500["coupon_state"] == "offline"
    assert res_500["eligible"] is False
    assert res_500["reason"] == "coupon-check-failed"
    assert res_500["needs_proxy"] is True

    def fake_boom(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        raise TimeoutError("connect timed out")

    monkeypatch.setattr(precheck, "_http_get", fake_boom)
    res_net = asyncio.run(precheck.precheck_account(_valid_jwt()))
    assert res_net["ok"] is False
    assert res_net["eligible"] is False
    assert res_net["reason"] == "fetch-error"
    assert res_net["needs_proxy"] is True


def test_precheck_coupon_env_and_promo_id_alias(monkeypatch):
    seen_urls: list[str] = []

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        seen_urls.append(url)
        if "accounts/check" in url:
            return (200, json.dumps({"accounts": [{"plan_type": "free"}]}))
        return (200, json.dumps({"state": "eligible"}))

    for k in list(os.environ):
        if k.startswith("PAYRAIL_PROMO"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(precheck, "_http_get", fake_get)
    monkeypatch.setenv("PAYRAIL_PROMO", "global-promo")
    monkeypatch.setenv("PAYRAIL_PROMO_GOPAY", "gopay-promo")

    tok = _valid_jwt(email="alias@example.com")
    res_rail = asyncio.run(precheck.precheck_account(tok, rail="gopay"))
    assert res_rail["ok"] is True
    assert "coupon=gopay-promo" in seen_urls[-1]

    res_alias = asyncio.run(precheck.precheck_account(tok, promoId="alias-promo"))
    assert res_alias["ok"] is True
    assert "coupon=alias-promo" in seen_urls[-1]


def test_precheck_accepts_session_json(monkeypatch):
    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        if "accounts/check" in url:
            return (200, json.dumps({"accounts": [{"plan_type": "free"}]}))
        return (200, json.dumps({"state": "eligible"}))

    monkeypatch.setattr(precheck, "_http_get", fake_get)
    session_json = json.dumps({"accessToken": _valid_jwt(email="sess@example.com"), "user": {"email": "sess@example.com"}})
    res = asyncio.run(precheck.precheck_account(session_json))
    assert res["ok"] is True
    assert res["eligible"] is True
    assert res["email"] == "sess@example.com"


# ---------------------------------------------------------------------------
# FastAPI POST /api/precheck endpoint tests
# ---------------------------------------------------------------------------


def test_fastapi_precheck_endpoint_auth_csrf_and_response(monkeypatch):
    from api_python import db
    from api_python.security import hash_password

    def fake_get(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
        if "accounts/check" in url:
            return (200, json.dumps({"accounts": [{"plan_type": "free", "account_id": "acct_api"}]}))
        return (200, json.dumps({"state": "eligible"}))

    monkeypatch.setattr(precheck, "_http_get", fake_get)

    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("VERIFY_APP_ROOT", tmp)
        monkeypatch.setenv("PAYRAIL_DATABASE", os.path.join(tmp, "precheck.sqlite3"))
        monkeypatch.setenv("PAYRAIL_SECRET_KEY", "s" * 52)
        monkeypatch.setenv("PAYRAIL_PASSWORD_HASH", hash_password("secret-pass"))
        monkeypatch.setenv("PAYRAIL_ALLOWED_HOSTS", "localhost,127.0.0.1")
        monkeypatch.setenv("PAYRAIL_ALLOW_HTTP", "1")

        import api_python.main as main_mod

        importlib.reload(main_mod)
        db.init_database()

        tok = _valid_jwt(email="api@example.com", account_id="acct_api")

        # 1. Unauthenticated -> 401
        st, _, _ = _asgi_call(main_mod.app, "POST", "/api/precheck", json_body={"access_token": tok})
        assert st == 401

        # 2. Login
        st, hdrs, login_data = _asgi_call(main_mod.app, "POST", "/api/auth/login", json_body={"password": "secret-pass"})
        assert st == 200
        csrf = login_data["csrf_token"]
        cookie_hdr = "; ".join(v.decode().split(";", 1)[0] for k, v in hdrs if k.lower() == b"set-cookie")

        # 3. Missing CSRF -> 403
        st, _, _ = _asgi_call(
            main_mod.app,
            "POST",
            "/api/precheck",
            headers={"Cookie": cookie_hdr},
            json_body={"access_token": tok},
        )
        assert st == 403

        # 4. Short access_token (< 20 chars) -> 422
        st, _, _ = _asgi_call(
            main_mod.app,
            "POST",
            "/api/precheck",
            headers={"Cookie": cookie_hdr, "X-CSRF-Token": csrf},
            json_body={"access_token": "short"},
        )
        assert st == 422

        # 5. Valid precheck request -> 200 JSON
        st, _, body = _asgi_call(
            main_mod.app,
            "POST",
            "/api/precheck",
            headers={"Cookie": cookie_hdr, "X-CSRF-Token": csrf},
            json_body={"access_token": tok, "coupon": "plus-1-month-free"},
        )
        assert st == 200, body
        assert body["success"] is True
        assert body["ok"] is True
        assert body["token_ok"] is True
        assert body["eligible"] is True
        assert body["reason"] == "ok"
        assert body["email"] == "api@example.com"


# ---------------------------------------------------------------------------
# CLI --precheck and --coupon tests
# ---------------------------------------------------------------------------


def test_cli_precheck_eligible_and_ineligible_skip_extraction(monkeypatch, capsys):
    import scripts.run_upi_extract_local as cli

    def forbid_extract(*args, **kwargs):
        raise AssertionError("extract_upi_link must NOT be called during --precheck")

    monkeypatch.setattr(cli, "extract_upi_link", forbid_extract)
    monkeypatch.setattr(cli, "resolve_rail_proxy", lambda *a, **kw: "")

    with tempfile.TemporaryDirectory() as tmp:
        sess_path = os.path.join(tmp, "session.json")
        with open(sess_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"accessToken": _valid_jwt(email="cli@example.com")}))

        # Case A: eligible -> exit 0, compact JSON
        def fake_eligible(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
            if "accounts/check" in url:
                return (200, json.dumps({"accounts": [{"plan_type": "free"}]}))
            assert "coupon=custom-promo" in url
            return (200, json.dumps({"state": "eligible"}))

        monkeypatch.setattr(precheck, "_http_get", fake_eligible)
        monkeypatch.setattr(
            sys,
            "argv",
            ["run_upi_extract_local.py", "--session-file", sess_path, "--precheck", "--coupon", "custom-promo"],
        )
        code = cli.main()
        out = capsys.readouterr().out.strip()
        assert code == 0
        assert "\n" not in out
        parsed = json.loads(out)
        assert parsed["ok"] is True
        assert parsed["eligible"] is True
        assert parsed["reason"] == "ok"

        # Case B: already_paid -> exit 4, compact JSON
        def fake_plus(url: str, *, headers: dict, proxy: str = "", timeout: float = 12.0):
            return (200, json.dumps({"accounts": [{"plan_type": "plus"}]}))

        monkeypatch.setattr(precheck, "_http_get", fake_plus)
        monkeypatch.setattr(
            sys,
            "argv",
            ["run_upi_extract_local.py", "--session-file", sess_path, "--precheck"],
        )
        code2 = cli.main()
        out2 = capsys.readouterr().out.strip()
        assert code2 == 4
        parsed2 = json.loads(out2)
        assert parsed2["already_paid"] is True
        assert parsed2["eligible"] is False
        assert parsed2["reason"] == "already-paid"
