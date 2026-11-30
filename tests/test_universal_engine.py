"""Tests for universal engine flexibility: proxy rewrite/precedence, locales, DB rail_id, API routing."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def _clear_proxy_env():
    for k in list(os.environ):
        if k.startswith(("PAYRAIL_PROXY", "UPI_LINK_", "IDEAL_LINK_", "PIX_LINK_", "GOPAY_LINK_", "MOMO_LINK_", "OPENAI_PAY_")):
            os.environ.pop(k, None)


def test_proxy_for_region_dataimpulse_and_generic():
    from api_python.upi_link_service import proxy_for_region, _proxy_with_fresh_sid

    di = "http://user__cr.in;sessttl.30:pass@gw.example.com:10000"
    assert proxy_for_region(di, "NL") == "http://user__cr.nl;sessttl.30:pass@gw.example.com:10000"
    assert proxy_for_region(di, "BR") == "http://user__cr.br;sessttl.30:pass@gw.example.com:10000"

    di2 = "http://user;cr.in:pass@gw.example.com:10000"
    assert proxy_for_region(di2, "VN") == "http://user;cr.vn:pass@gw.example.com:10000"

    ts = "http://USER-zone-custom-region-IN-st-mh-sid-123:pass@proxy.example.com:10000"
    assert proxy_for_region(ts, "NL") == "http://USER-zone-custom-region-NL-sid-123:pass@proxy.example.com:10000"

    ipr = "http://u:p@geo.iproyal.com:12321_country-region-IN"
    assert "region-br" in proxy_for_region(ipr, "BR")

    static = "http://u:p@1.2.3.4:8080"
    assert proxy_for_region(static, "NL") == static

    lsid = "http://res-any-Lsid-889963333-TTL-3600:pw@aliyun.dennak.com:443"
    rewritten = proxy_for_region(lsid, "ID")
    assert "-Lsid-" in rewritten and "-TTL-3600" in rewritten
    assert "res-id-Lsid-" in rewritten
    assert proxy_for_region(lsid, "ID") != rewritten
    assert _proxy_with_fresh_sid(rewritten).split("-Lsid-")[1].split("-TTL-")[0].isdigit()


def test_resolve_rail_proxy_precedence():
    from api_python.upi_link_service import resolve_rail_proxy

    with tempfile.TemporaryDirectory() as empty_root:
        prev_root = os.environ.get("VERIFY_APP_ROOT")
        os.environ["VERIFY_APP_ROOT"] = empty_root
        _clear_proxy_env()
        try:
            os.environ["PAYRAIL_PROXY"] = "http://u__cr.in:p@gw.example.com:10000"
            assert resolve_rail_proxy("ideal") == "http://u__cr.nl:p@gw.example.com:10000"
            assert resolve_rail_proxy("pix") == "http://u__cr.br:p@gw.example.com:10000"

            os.environ["IDEAL_LINK_PROXY"] = "http://dedicated:p@nl.example.com:9000"
            assert resolve_rail_proxy("ideal") == "http://dedicated:p@nl.example.com:9000"

            os.environ["PAYRAIL_PROXY_IDEAL"] = "http://canon:p@nl2.example.com:9000"
            assert resolve_rail_proxy("ideal") == "http://canon:p@nl2.example.com:9000"
        finally:
            _clear_proxy_env()
            if prev_root is None:
                os.environ.pop("VERIFY_APP_ROOT", None)
            else:
                os.environ["VERIFY_APP_ROOT"] = prev_root


def _clear_payrail_override_env() -> dict[str, str]:
    saved: dict[str, str] = {}
    for k in list(os.environ):
        if k.startswith((
            "PAYRAIL_AMOUNT_MAX",
            "PAYRAIL_PROMO",
            "PAYRAIL_PLAN_NAME",
            "PAYRAIL_RETURN_URL_HOST",
            "PAYRAIL_CHECKOUT_UI_MODE",
            "PAYRAIL_CUSTOM_METHOD_ID",
        )):
            saved[k] = os.environ.pop(k)
    return saved


def test_spec_amount_max_and_promo_overrides():
    from api_python.rail_specs import GOPAY_SPEC, UPI_SPEC

    saved = _clear_payrail_override_env()
    try:
        assert UPI_SPEC.resolve_amount_max() == 50000
        assert GOPAY_SPEC.resolve_amount_max() is None

        os.environ["PAYRAIL_AMOUNT_MAX_UPI"] = "none"
        os.environ["PAYRAIL_AMOUNT_MAX_GOPAY"] = "50000000"
        os.environ["PAYRAIL_PROMO_UPI"] = "off"
        os.environ["PAYRAIL_PLAN_NAME"] = "chatgptproplan"
        assert UPI_SPEC.resolve_amount_max() is None
        assert GOPAY_SPEC.resolve_amount_max() == 50000000
        assert UPI_SPEC.resolve_promo_campaign() is None
        assert UPI_SPEC.resolve_promotion_region() is None
        body = UPI_SPEC.checkout_body()
        assert body["plan_name"] == "chatgptproplan"
        assert "promo_campaign" not in body
    finally:
        for k in ("PAYRAIL_AMOUNT_MAX_UPI", "PAYRAIL_AMOUNT_MAX_GOPAY", "PAYRAIL_PROMO_UPI", "PAYRAIL_PLAN_NAME"):
            os.environ.pop(k, None)
        os.environ.update(saved)


def test_http_client_country_locales():
    from api_python.http_client import UpiHttpClient

    for cc, expected_locale in (("IN", "en-IN"), ("NL", "en-NL"), ("BR", "pt-BR"), ("ID", "en-ID"), ("VN", "vi-VN")):
        c = UpiHttpClient("", region=cc)
        try:
            assert c.locale == expected_locale, f"{cc}: {c.locale}"
            assert expected_locale.split("-")[0] in c.accept_language
        finally:
            c.close()


def test_db_rail_id_migration_and_filtering():
    from api_python import db, upi_link_admin_service as admin

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "legacy.sqlite3")
        # Seed a legacy table WITHOUT rail_id column to verify ALTER TABLE migration
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE settings (id TEXT PRIMARY KEY, content TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE upi_link_extractions (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                promo_state TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                long_url TEXT,
                long_url_masked TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT 'INR',
                result_message TEXT NOT NULL DEFAULT '',
                result_message_raw TEXT,
                steps_json TEXT,
                debug_json TEXT,
                fail_stage TEXT NOT NULL DEFAULT '',
                amount INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO upi_link_extractions (id, job_id, email, status) VALUES ('oldjob1', 'oldjob1', 'old@example.com', 'completed');
        """)
        conn.commit()
        conn.close()

        prev = os.environ.get("PAYRAIL_DATABASE")
        os.environ["PAYRAIL_DATABASE"] = db_path
        try:
            db.init_database()
            admin.insert_upi_link_record(job_id="j_ideal", rail_id="ideal", user_id="owner", email="nl@example.com", currency="EUR", status="processing")
            admin.finalize_upi_link_record("j_ideal", rail_id="ideal", status="completed", currency="EUR", long_url="https://hooks.stripe.com/redirect/test", amount=2000)

            all_recs = admin.list_upi_link_records()
            assert all_recs["total"] == 2
            ideal_recs = admin.list_upi_link_records(rail="ideal")
            assert ideal_recs["total"] == 1
            assert ideal_recs["items"][0]["rail_id"] == "ideal"
            assert ideal_recs["items"][0]["currency"] == "EUR"
            upi_recs = admin.list_upi_link_records(rail="upi")
            assert upi_recs["total"] == 1
            assert upi_recs["items"][0]["id"] == "oldjob1"
        finally:
            if prev is None:
                os.environ.pop("PAYRAIL_DATABASE", None)
            else:
                os.environ["PAYRAIL_DATABASE"] = prev


def _asgi_call(app, method: str, path: str, *, query: str = "", json_body: dict | None = None, headers: dict[str, str] | None = None):
    import asyncio
    import json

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
        "query_string": query.encode(),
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


def test_fastapi_multi_rail_endpoints():
    from api_python import db
    from api_python.security import hash_password

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "api.sqlite3")
        _clear_proxy_env()
        os.environ["VERIFY_APP_ROOT"] = tmp
        os.environ["PAYRAIL_DATABASE"] = db_path
        os.environ["PAYRAIL_SECRET_KEY"] = "t" * 52
        os.environ["PAYRAIL_PASSWORD_HASH"] = hash_password("pass123")
        os.environ["PAYRAIL_ALLOWED_HOSTS"] = "localhost,127.0.0.1"
        os.environ["PAYRAIL_ALLOW_HTTP"] = "1"
        try:
            import importlib
            import api_python.main as main_mod
            importlib.reload(main_mod)
            db.init_database()

            # Unauthenticated access must be rejected with 401
            st_unauth, _, _ = _asgi_call(main_mod.app, "GET", "/api/config")
            assert st_unauth == 401, f"expected 401 unauth, got {st_unauth}"
            st_unauth_rails, _, _ = _asgi_call(main_mod.app, "GET", "/api/rails")
            assert st_unauth_rails == 401, f"expected 401 unauth rails, got {st_unauth_rails}"

            st, hdrs, data = _asgi_call(main_mod.app, "POST", "/api/auth/login", json_body={"password": "pass123"})
            assert st == 200, f"login failed: {st} {data}"
            csrf = data["csrf_token"]
            cookies = []
            for k, v in hdrs:
                if k.lower() == b"set-cookie":
                    cookies.append(v.decode().split(";", 1)[0])
            cookie_hdr = "; ".join(cookies)
            assert "payrail_session=" in cookie_hdr

            # Missing or bad CSRF token must be rejected with 403
            st_nocsrf, _, _ = _asgi_call(
                main_mod.app,
                "POST",
                "/api/extract",
                headers={"Cookie": cookie_hdr},
                json_body={"access_token": "a.b.c" + "x" * 25, "rail": "ideal"},
            )
            assert st_nocsrf == 403, f"expected 403 without CSRF, got {st_nocsrf}"
            st_badcsrf, _, _ = _asgi_call(
                main_mod.app,
                "POST",
                "/api/extract",
                headers={"Cookie": cookie_hdr, "X-CSRF-Token": "wrong-token"},
                json_body={"access_token": "a.b.c" + "x" * 25, "rail": "ideal"},
            )
            assert st_badcsrf == 403, f"expected 403 with bad CSRF, got {st_badcsrf}"

            st, _, rails_data = _asgi_call(main_mod.app, "GET", "/api/rails", headers={"Cookie": cookie_hdr})
            assert st == 200, rails_data
            rail_ids = [item["rail_id"] for item in rails_data["rails"]]
            assert sorted(rail_ids) == ["gcash", "gopay", "ideal", "kakaopay", "momo", "naverpay", "paypal", "pix", "upi"]

            st, _, cfg_data = _asgi_call(main_mod.app, "GET", "/api/config", headers={"Cookie": cookie_hdr})
            assert st == 200
            assert len(cfg_data["rails"]) == 9

            # Unsupported rail -> 400
            st, _, _ = _asgi_call(
                main_mod.app,
                "POST",
                "/api/extract",
                headers={"Cookie": cookie_hdr, "X-CSRF-Token": csrf},
                json_body={"access_token": "a.b.c" + "x" * 25, "rail": "unknown"},
            )
            assert st == 400

            # Valid rail without proxy -> 503
            st, _, _ = _asgi_call(
                main_mod.app,
                "POST",
                "/api/extract",
                headers={"Cookie": cookie_hdr, "X-CSRF-Token": csrf},
                json_body={"access_token": "a.b.c" + "x" * 25, "rail": "ideal"},
            )
            assert st == 503

            # Cookie-array JSON and raw cookie string must pass input format gate (not 400)
            os.environ["PAYRAIL_PROXY_IDEAL"] = "http://u:p@nl.example.com:9000"
            try:
                for sample in (
                    '[{"name":"__Secure-next-auth.session-token","value":"' + "x" * 30 + '"}]',
                    "__Secure-next-auth.session-token=" + "y" * 30 + "; Path=/",
                ):
                    st_fmt, _, body_fmt = _asgi_call(
                        main_mod.app,
                        "POST",
                        "/api/extract",
                        headers={"Cookie": cookie_hdr, "X-CSRF-Token": csrf},
                        json_body={"access_token": sample, "rail": "ideal"},
                    )
                    assert "cookie export" not in str(body_fmt), f"format check rejected {sample[:20]}: {st_fmt} {body_fmt}"
            finally:
                os.environ.pop("PAYRAIL_PROXY_IDEAL", None)

            st, _, recs_data = _asgi_call(main_mod.app, "GET", "/api/records", query="rail=ideal", headers={"Cookie": cookie_hdr})
            assert st == 200
            assert recs_data["total"] == 0
        finally:
            _clear_proxy_env()
            for k in ("VERIFY_APP_ROOT", "PAYRAIL_DATABASE", "PAYRAIL_SECRET_KEY", "PAYRAIL_PASSWORD_HASH", "PAYRAIL_ALLOWED_HOSTS", "PAYRAIL_ALLOW_HTTP"):
                os.environ.pop(k, None)


def test_sentinel_quickjs_sanitized_env_and_toggle():
    from pathlib import Path
    import sentinel_quickjs
    from api_python.upi_link_service import _import_build_sentinel_token

    os.environ["PAYRAIL_SECRET_KEY"] = "super-secret-value"
    os.environ["UPI_LINK_PROXY"] = "http://user:pass@proxy:1000"
    try:
        env = sentinel_quickjs._sanitized_node_env(Path("/tmp/sdk.js"), Path("/tmp/q.js"), 10000)
        assert "PAYRAIL_SECRET_KEY" not in env
        assert "UPI_LINK_PROXY" not in env
        assert env["OPENAI_SENTINEL_SDK_FILE"] == "/tmp/sdk.js"
        assert env["OPENAI_SENTINEL_VM_TIMEOUT_MS"] == "10000"
    finally:
        os.environ.pop("PAYRAIL_SECRET_KEY", None)
        os.environ.pop("UPI_LINK_PROXY", None)

    prev = os.environ.get("PAYRAIL_QUICKJS_SENTINEL")
    os.environ["PAYRAIL_QUICKJS_SENTINEL"] = "0"
    try:
        assert _import_build_sentinel_token() is None
    finally:
        if prev is None:
            os.environ.pop("PAYRAIL_QUICKJS_SENTINEL", None)
        else:
            os.environ["PAYRAIL_QUICKJS_SENTINEL"] = prev


def test_stale_job_does_not_execute_worker():
    from api_python import db, job_queue, upi_link_admin_service as admin, upi_link_service as svc

    with tempfile.TemporaryDirectory() as tmp:
        prev_root = os.environ.get("VERIFY_APP_ROOT")
        prev_db = os.environ.get("PAYRAIL_DATABASE")
        os.environ["VERIFY_APP_ROOT"] = tmp
        os.environ["PAYRAIL_DATABASE"] = os.path.join(tmp, "stale.sqlite3")
        try:
            db.init_database()
            jid = "deadbeef" * 4
            admin.insert_upi_link_record(job_id=jid, rail_id="ideal", status="failed", fail_stage="stale_timeout", result_message="Job timed out")
            job_queue._set_job({"job_id": jid, "rail_id": "ideal", "status": "failed", "error": "Job timed out", "created_at": 1.0, "updated_at": 1.0})
            # _run_job must exit immediately without touching the already-failed DB record
            svc._run_job(jid, "invalid-token", "http://unused:1", "owner")
            rec = admin.list_upi_link_records(rail="ideal")["items"][0]
            assert rec["status"] == "failed"
            assert rec["fail_stage"] == "stale_timeout"
        finally:
            if prev_root is None:
                os.environ.pop("VERIFY_APP_ROOT", None)
            else:
                os.environ["VERIFY_APP_ROOT"] = prev_root
            if prev_db is None:
                os.environ.pop("PAYRAIL_DATABASE", None)
            else:
                os.environ["PAYRAIL_DATABASE"] = prev_db


def test_token_and_session_cookie_parsing():
    import json
    from api_python.upi_link_service import _extract_session_token_from_raw, normalize_access_token

    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1MSJ9.sigpart1234567890"
    assert normalize_access_token(jwt) == jwt
    assert normalize_access_token(f"Bearer {jwt}") == jwt
    assert normalize_access_token(json.dumps({"accessToken": jwt, "sessionToken": "sess_abc"})) == jwt
    assert _extract_session_token_from_raw(json.dumps({"accessToken": jwt, "sessionToken": "sess_abc"})) == "sess_abc"

    # sessionToken-only JSON must NOT leak sessionToken or email as accessToken
    only_sess = json.dumps({"user": {"email": "u@example.com"}, "sessionToken": "sess_only_123"})
    assert normalize_access_token(only_sess) == ""
    assert _extract_session_token_from_raw(only_sess) == "sess_only_123"

    # Browser cookie-export JSON array
    cookie_export = json.dumps([
        {"name": "oai-did", "value": "did-1"},
        {"name": "__Secure-next-auth.session-token", "value": "cookie_tok_xyz"},
    ])
    assert normalize_access_token(cookie_export) == ""
    assert _extract_session_token_from_raw(cookie_export) == "cookie_tok_xyz"

    # Raw Cookie header string
    cookie_hdr = "oai-did=123; __Secure-next-auth.session-token=hdr_tok_999; Path=/"
    assert normalize_access_token(cookie_hdr) == ""
    assert _extract_session_token_from_raw(cookie_hdr) == "hdr_tok_999"


def test_gopay_approve_pool_defaults_disabled_and_fresh_sid():
    from api_python.proxy_routing import _proxy_with_fresh_sid
    from api_python.rail_specs import GOPAY_SPEC
    from api_python.stripe_pages_flow import _approve_pool

    for key in ("PAYRAIL_APPROVE_POOL_KEEP", "PAYRAIL_APPROVE_POOL_MAX"):
        os.environ.pop(key, None)
    assert _approve_pool({}, {}, "", GOPAY_SPEC, lambda *a, **k: None)[0] is False

    proxy = "http://u:p__cr.id;sessttl.30:pass@gw.example.com:10000"
    assert _proxy_with_fresh_sid(proxy) == proxy
    sid_proxy = "http://u:zone-custom-region-ID-st-abc123-sid-old123:pass@gw.example.com:10000"
    fresh = _proxy_with_fresh_sid(sid_proxy)
    assert "-sid-old123" not in fresh
    assert "-sid-" in fresh and "-t-" not in fresh


def test_gopay_midtrans_redirect_chain_and_action_extraction():
    from api_python.rail_specs import GOPAY_SPEC
    from api_python.stripe_pages_flow import (
        _extract_redirect_url,
        _find_upi_action_url,
        _resolve_external_redirect,
    )

    pm_url = "https://pm-redirects.stripe.com/authorize/acct_123/sa_nonce_xyz"
    midtrans_url = "https://app.midtrans.com/snap/v4/redirection/43046030-b1b4-4c94-98e6-213ce776b082"

    # 1. setup_intent.next_action.redirect_to_url must be extracted for GOPAY_SPEC
    poll_payload = {
        "setup_intent": {
            "status": "requires_action",
            "next_action": {
                "type": "redirect_to_url",
                "redirect_to_url": {"url": pm_url},
            },
        }
    }
    assert _find_upi_action_url(poll_payload, GOPAY_SPEC) == pm_url
    assert _extract_redirect_url(poll_payload, GOPAY_SPEC) == pm_url

    # 2. _resolve_external_redirect must NOT stop on pm-redirects / hooks.stripe.com;
    #    it must chase 302 hops all the way to Midtrans Snap v4!
    class _FakeClient:
        ua = "Mozilla/5.0"
        accept_language = "en-ID,id;q=0.9"
        sec_ch_ua = '"Chromium";v="136"'
        sec_ch_ua_platform = '"Windows"'

        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = []

        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            return self.responses.pop(0)

    c1 = _FakeClient([
        (302, "", {"location": pm_url}),
        (302, "", {"location": midtrans_url}),
    ])
    resolved = _resolve_external_redirect(
        c1,
        "https://hooks.stripe.com/redirect/authenticate/src_123",
        "http://proxy:8080",
        spec=GOPAY_SPEC,
    )
    assert resolved == midtrans_url, f"expected midtrans URL, got {resolved!r}"
    assert len(c1.calls) == 2

    # 3. Also handles HTML meta-refresh / JS location redirect to Midtrans
    c2 = _FakeClient([
        (200, f'<html><meta http-equiv="refresh" content="0;url={midtrans_url}"></html>', {}),
    ])
    resolved2 = _resolve_external_redirect(c2, pm_url, "http://proxy:8080", spec=GOPAY_SPEC)
    assert resolved2 == midtrans_url, f"expected midtrans meta-refresh URL, got {resolved2!r}"


def test_gopay_modern_runtime_helpers_and_id_provinces():
    from api_python.gopay_runtime import apply_runtime_fingerprint, extract_attestation, extract_gopay_redirect
    from api_python.identity import generate_billing_identity
    from api_python.stripe_pages_flow import _stripe_confirm_return_url, _stripe_poll_form

    saved = _clear_payrail_override_env()
    try:
        ident = generate_billing_identity("ID", seed="gopay-test")
        assert ident.state in ("DKI Jakarta", "Jawa Barat", "Jawa Timur", "DI Yogyakarta", "Sumatera Utara", "Jawa Tengah")
        assert len(ident.postal) == 5

        ret = _stripe_confirm_return_url("cs_live_123", "openai_ie", "https://checkout.stripe.com/c/pay/cs_live_123", rail_id="gopay")
        assert ret.startswith("https://pay.openai.com/c/pay/cs_live_123")
        assert "success_return_url=" in ret

        poll = _stripe_poll_form("pk_live_x", elements_session_id="elements_session_abc", stripe_js_id="js_123", locale="id")
        assert poll["elements_session_client[session_id]"] == "elements_session_abc"
        assert poll["elements_session_client[stripe_js_id]"] == "js_123"
        assert poll["elements_session_client[locale]"] == "id"

        assert extract_attestation('<html>"webDeploymentAttestation":"abc123.sig456"</html>') == "abc123.sig456"
        assert extract_gopay_redirect({"redirect": "https://app.midtrans.com/snap/v4/redirection/43046030-b1b4-4c94-98e6-213ce776b082"}).startswith("https://app.midtrans.com/snap/v4/redirection/")

        os.environ["PAYRAIL_STRIPE_JS_CHECKSUM"] = "chk_1"
        os.environ["PAYRAIL_STRIPE_RV_TIMESTAMP"] = "rv_1"
        try:
            from unittest.mock import patch
            with patch("api_python.gopay_runtime.urllib.request.urlopen", side_effect=OSError("offline")):
                form = {}
                apply_runtime_fingerprint(form)
                assert form["js_checksum"] == "chk_1"
                assert form["rv_timestamp"] == "rv_1"
                assert form["version"]
        finally:
            os.environ.pop("PAYRAIL_STRIPE_JS_CHECKSUM", None)
            os.environ.pop("PAYRAIL_STRIPE_RV_TIMESTAMP", None)
    finally:
        os.environ.update(saved)


def test_universal_custom_spec_overrides_and_no_hardcode():
    from api_python.gopay_runtime import apply_runtime_fingerprint, attestation_from_env
    from api_python.identity import env_billing_identity
    from api_python.proxy_routing import _proxy_with_fresh_sid, proxy_for_region
    from api_python.rail_specs import GOPAY_SPEC, build_custom_spec
    from api_python.stripe_pages_flow import _resolve_pool_config, _stripe_confirm_return_url

    saved = _clear_payrail_override_env()
    try:
        # 1. Arbitrary custom rail (e.g. KR/KRW/kakao_pay) without touching code
        kr = build_custom_spec(
            country="KR",
            currency="KRW",
            payment_method_type="kakao_pay",
            options={
                "promo_campaign_id": "plus-1-month-free",
                "promotion_region": "JP",
                "amount_max": 0,
                "return_url_host": "pay.openai.com",
                "custom_method_id": "cpmt_kakao_custom",
                "checkout_ui_mode": "hosted",
            },
        )
        assert kr.country == "KR" and kr.currency == "KRW" and kr.payment_method_type == "kakao_pay"
        assert kr.resolve_promo_campaign() == "plus-1-month-free"
        assert kr.resolve_promotion_region() == "JP"
        assert kr.resolve_amount_max() == 0
        assert kr.resolve_return_url_host() == "pay.openai.com"
        assert kr.resolve_custom_method_id() == "cpmt_kakao_custom"
        body = kr.checkout_body(plan_name="chatgptgoplan")
        assert body["plan_name"] == "chatgptgoplan"
        assert body["checkout_ui_mode"] == "hosted"
        assert body["billing_details"] == {"country": "KR", "currency": "KRW"}

        # 2. Per-request overrides on built-in rail must NOT mutate global spec
        custom_gp = GOPAY_SPEC.with_overrides({"promo_campaign_id": "go-1-month-free", "return_url_host": "off"})
        assert GOPAY_SPEC.resolve_promo_campaign() is None
        assert custom_gp.resolve_promo_campaign() == "go-1-month-free"
        assert custom_gp.resolve_return_url_host() == ""
        assert _stripe_confirm_return_url("cs_1", "openai_ie", "https://checkout.stripe.com/c/pay/cs_1", return_url_host="pay.openai.com").startswith("https://pay.openai.com/")

        # 3. Billing identity works for arbitrary unlisted ISO countries + per-request overrides
        kr_bill = env_billing_identity("KR", "CUSTOM_BILLING_", overrides={"name": "Minsoo Kim", "city": "Seoul", "postal": "04524"})
        assert kr_bill.country == "KR" and kr_bill.name == "Minsoo Kim" and kr_bill.city == "Seoul" and kr_bill.postal == "04524"

        # 4. Universal proxy SID & region templates ($RAND, {country}, session-xxx, country-XX)
        assert "$RAND" not in _proxy_with_fresh_sid("http://B_87916_ID___30_$RAND:p@gate3.ipweb.cc:7778")
        assert "session-old1" not in _proxy_with_fresh_sid("http://u-session-old1:p@gw.example.com:8000")
        assert proxy_for_region("http://u-$COUNTRY-{cc}:p@gw:80", "KR") == "http://u-KR-kr:p@gw:80"
        assert proxy_for_region("http://u-country-IN:p@gw:80", "ID") == "http://u-country-ID:p@gw:80"

        # 5. Pool config precedence: per-request options > per-rail env > global env
        os.environ["PAYRAIL_APPROVE_POOL_KEEP"] = "5"
        os.environ["PAYRAIL_APPROVE_POOL_MAX"] = "100"
        os.environ["PAYRAIL_APPROVE_POOL_KEEP_GOPAY"] = "12"
        try:
            assert _resolve_pool_config(GOPAY_SPEC) == (12, 100)
            assert _resolve_pool_config(GOPAY_SPEC, {"pool_keep": 25, "pool_max": 300}) == (25, 300)
        finally:
            for k in ("PAYRAIL_APPROVE_POOL_KEEP", "PAYRAIL_APPROVE_POOL_MAX", "PAYRAIL_APPROVE_POOL_KEEP_GOPAY"):
                os.environ.pop(k, None)

        # 6. Per-request fingerprint + attestation overrides beat env
        os.environ["PAYRAIL_STRIPE_JS_CHECKSUM"] = "env_chk"
        os.environ["PAYRAIL_ATTESTATION"] = "env.att"
        try:
            from unittest.mock import patch
            with patch("api_python.gopay_runtime.urllib.request.urlopen", side_effect=OSError("offline")):
                form = {}
                apply_runtime_fingerprint(form, rail_id="gopay", overrides={"stripe_js_checksum": "req_chk"})
                assert form["js_checksum"] == "req_chk"
                assert attestation_from_env("gopay", override="req.att") == "req.att"
                assert attestation_from_env("gopay") == "env.att"
        finally:
            os.environ.pop("PAYRAIL_STRIPE_JS_CHECKSUM", None)
            os.environ.pop("PAYRAIL_ATTESTATION", None)
    finally:
        os.environ.update(saved)


def _mock_urlopen_response(body: bytes):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _n=-1):
            return body

    return _Resp()


def test_sentinel_sdk_version_discovery_and_cache():
    from unittest.mock import patch
    import sentinel_quickjs

    prev_env = os.environ.pop("PAYRAIL_SENTINEL_VERSION", None)
    sentinel_quickjs._CACHED_SENTINEL_VERSION = None
    try:
        html = b'<script src="https://sentinel.openai.com/sentinel/20260999abcd/sdk.js"></script>'
        with patch("sentinel_quickjs.urllib.request.urlopen", return_value=_mock_urlopen_response(html)) as m_open:
            assert sentinel_quickjs.discover_sentinel_version() == "20260999abcd"
            assert sentinel_quickjs.discover_sentinel_version() == "20260999abcd"
            assert m_open.call_count == 1

        # Env override takes precedence over cache
        os.environ["PAYRAIL_SENTINEL_VERSION"] = "20261111ffff"
        assert sentinel_quickjs.discover_sentinel_version() == "20261111ffff"
        os.environ.pop("PAYRAIL_SENTINEL_VERSION", None)

        # Offline fallback on network error
        sentinel_quickjs._CACHED_SENTINEL_VERSION = None
        with patch("sentinel_quickjs.urllib.request.urlopen", side_effect=OSError("no network")):
            assert sentinel_quickjs.discover_sentinel_version() == sentinel_quickjs.DEFAULT_SENTINEL_VERSION
    finally:
        sentinel_quickjs._CACHED_SENTINEL_VERSION = None
        if prev_env is not None:
            os.environ["PAYRAIL_SENTINEL_VERSION"] = prev_env


def test_sentinel_regex_patch_discovery_new_and_legacy_sdk():
    import json
    import subprocess
    from pathlib import Path
    import sentinel_quickjs

    script_path = Path(sentinel_quickjs._quickjs_script_path())
    assert script_path.exists()

    # Synthetic 20260810913b-like SDK with minified identifiers E/O/je/Rn/qt/Mt/D
    synthetic_new_sdk = (
        "var SentinelSDK=function(t){"
        "var m=new Map;"
        "function O(){this.cachedProof=null;this.inited=false;}"
        "O.prototype.getRequirementsToken=async function(){return 'req_p:'+globalThis.location.origin+':'+globalThis.document.referrer;};"
        "O.prototype.getEnforcementToken=async function(c){return 'enf_p:'+(c&&c.token||'');};"
        "var E=new O;"
        "function D(p,r){E.bound={p:p,r:r};return p;}"
        "async function Rn(c,dx){return 'turnstile:'+dx+':'+(E.bound&&E.bound.r||'');}"
        "async function qt(snap){return 'so_snap:'+snap;}"
        "function Mt(){return 'collected';}"
        "async function helper(c,r){var a=c.dx?await Rn(c,c.dx):null;D(E.cachedProof);if(!r.snapshot_dx)return null;try{return await qt(r.snapshot_dx)}catch(e){return null}}"
        "function startCollector(){globalThis.sessionObserverCollectorActive=!0,void Mt();}"
        "async function init(flow){E.inited=true;E.cachedProof={flow:flow,snapshot_dx:'sdx_1'};return E.cachedProof;}"
        "async function soTok(flow){if(!E.inited||!E.cachedProof)return null;return await qt(E.cachedProof.snapshot_dx)+':'+flow+':'+globalThis.document.URL;}"
        "async function je(flow){return 'tok:'+flow;}"
        "return t.init=init,t.sessionObserverToken=soTok,t.token=je,t}({});"
    )

    # Synthetic legacy SDK with P/_/ye/_n/D and no snapshot/collector functions
    synthetic_old_sdk = (
        "var SentinelSDK=function(t){"
        "function _(){}"
        "_.prototype.getRequirementsToken=async function(){return 'legacy_req_p';};"
        "_.prototype.getEnforcementToken=async function(){return 'legacy_enf_p';};"
        "var P=new _;"
        "function D(x,y){P.b=y;}"
        "async function _n(c,dx){return 'legacy_t:'+dx;}"
        "async function runTurn(c){D(P.cachedProof);return c.dx?await _n(c,c.dx):null;}"
        "async function ye(flow){return 'legacy_tok:'+flow;}"
        "return t.token=ye,t}({});"
    )

    with tempfile.TemporaryDirectory() as tmp:
        new_sdk_file = Path(tmp) / "sdk_new.js"
        old_sdk_file = Path(tmp) / "sdk_old.js"
        new_sdk_file.write_text(synthetic_new_sdk, encoding="utf-8")
        old_sdk_file.write_text(synthetic_old_sdk, encoding="utf-8")

        # 1. Inspect discovered symbols via Node
        inspect_code = (
            "const fs=require('fs');"
            "globalThis.__skip_autorun=true;"
            "eval(fs.readFileSync(process.argv[1],'utf8'));"
            "const newSrc=fs.readFileSync(process.argv[2],'utf8');"
            "const oldSrc=fs.readFileSync(process.argv[3],'utf8');"
            "const newPatch=globalThis.__patchSdkSource(newSrc);"
            "const oldPatch=globalThis.__patchSdkSource(oldSrc);"
            "process.stdout.write(JSON.stringify({newSyms:newPatch.symbols,oldSyms:oldPatch.symbols,newPatched:newPatch.source,oldPatched:oldPatch.source}));"
        )
        proc = subprocess.run(
            [sentinel_quickjs._resolve_node_binary(), "-e", inspect_code, str(script_path), str(new_sdk_file), str(old_sdk_file)],
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        info = json.loads(proc.stdout)
        assert info["newSyms"] == {"turnstile": "Rn", "soSnap": "qt", "soCollect": "Mt", "bindProof": "D"}
        assert info["oldSyms"] == {"turnstile": "_n", "soSnap": None, "soCollect": None, "bindProof": "D"}
        assert "t.__debug_n=Rn,t.__debug_soSnap=qt,t.__debug_soCollect=Mt,t.__debug_bindProof=D" in info["newPatched"]
        assert "__debug_soSnap" not in info["oldPatched"]
        assert "__debug_soCollect" not in info["oldPatched"]

        # 2. Execute requirements, solve, and observer end-to-end on new SDK
        req_out = sentinel_quickjs._run_quickjs_action(
            action="requirements",
            sdk_file=new_sdk_file,
            quickjs_script=script_path,
            payload={"device_id": "dev-1", "page_url": "https://chatgpt.com/checkout/test"},
            timeout_ms=10000,
        )
        assert req_out["request_p"] == "req_p:https://chatgpt.com:https://chatgpt.com/checkout/test"

        # Default page_url should be https://chatgpt.com/
        req_default = sentinel_quickjs._run_quickjs_action(
            action="requirements",
            sdk_file=new_sdk_file,
            quickjs_script=script_path,
            payload={"device_id": "dev-1"},
            timeout_ms=10000,
        )
        assert req_default["request_p"] == "req_p:https://chatgpt.com:https://chatgpt.com/"

        solve_out = sentinel_quickjs._run_quickjs_action(
            action="solve",
            sdk_file=new_sdk_file,
            quickjs_script=script_path,
            payload={
                "device_id": "dev-1",
                "request_p": "rp_123",
                "challenge": {"token": "c_tok", "turnstile": {"dx": "dx_val"}},
            },
            timeout_ms=10000,
        )
        assert solve_out["final_p"] == "enf_p:c_tok"
        assert solve_out["t"] == "turnstile:dx_val:rp_123"

        # Observer action must call init(flow) before sessionObserverToken(flow)
        obs_out = sentinel_quickjs._run_quickjs_action(
            action="observer",
            sdk_file=new_sdk_file,
            quickjs_script=script_path,
            payload={"device_id": "dev-1", "flow": "checkout_session_approval", "page_url": "https://chatgpt.com/pay"},
            timeout_ms=10000,
        )
        assert obs_out["so_token"] == "so_snap:sdx_1:checkout_session_approval:https://chatgpt.com/pay"

        # 3. Legacy SDK backwards compatibility
        legacy_req = sentinel_quickjs._run_quickjs_action(
            action="requirements",
            sdk_file=old_sdk_file,
            quickjs_script=script_path,
            payload={"device_id": "dev-legacy"},
            timeout_ms=10000,
        )
        assert legacy_req["request_p"] == "legacy_req_p"

        legacy_solve = sentinel_quickjs._run_quickjs_action(
            action="solve",
            sdk_file=old_sdk_file,
            quickjs_script=script_path,
            payload={"device_id": "dev-legacy", "request_p": "lrp", "challenge": {"turnstile": {"dx": "ldx"}}},
            timeout_ms=10000,
        )
        assert legacy_solve["final_p"] == "legacy_enf_p"
        assert legacy_solve["t"] == "legacy_t:ldx"


def test_stripe_runtime_version_discovery_and_fingerprint():
    from unittest.mock import patch
    from api_python import gopay_runtime

    prev_env = os.environ.pop("PAYRAIL_STRIPE_RUNTIME_VERSION", None)
    gopay_runtime._CACHED_STRIPE_RUNTIME_VERSION = None
    try:
        js_body = b'/*STRIPE_JS_BUILD_SALT deadbeef01*/"12ab34cd56";console.log(1);'
        with patch("api_python.gopay_runtime.urllib.request.urlopen", return_value=_mock_urlopen_response(js_body)) as m_open:
            assert gopay_runtime.discover_stripe_runtime_version() == "12ab34cd56"
            assert gopay_runtime.discover_stripe_runtime_version() == "12ab34cd56"
            assert m_open.call_count == 1

            form: dict[str, str] = {}
            gopay_runtime.apply_runtime_fingerprint(form)
            assert form["version"] == "12ab34cd56"

            # User-supplied version and explicit override take precedence
            form_existing = {"version": "user_ver_1"}
            gopay_runtime.apply_runtime_fingerprint(form_existing)
            assert form_existing["version"] == "user_ver_1"

            form_override: dict[str, str] = {}
            gopay_runtime.apply_runtime_fingerprint(form_override, overrides={"stripe_runtime_version": "ov_ver_2"})
            assert form_override["version"] == "ov_ver_2"

        # Env override takes precedence over cache
        os.environ["PAYRAIL_STRIPE_RUNTIME_VERSION"] = "env_ver_3"
        assert gopay_runtime.discover_stripe_runtime_version() == "env_ver_3"
        os.environ.pop("PAYRAIL_STRIPE_RUNTIME_VERSION", None)

        # Offline fallback on network failure
        gopay_runtime._CACHED_STRIPE_RUNTIME_VERSION = None
        with patch("api_python.gopay_runtime.urllib.request.urlopen", side_effect=OSError("offline")):
            assert gopay_runtime.discover_stripe_runtime_version() == gopay_runtime._DEFAULT_STRIPE_RUNTIME_VERSION
            form_fallback: dict[str, str] = {}
            gopay_runtime.apply_runtime_fingerprint(form_fallback)
            assert form_fallback["version"] == gopay_runtime._DEFAULT_STRIPE_RUNTIME_VERSION
    finally:
        gopay_runtime._CACHED_STRIPE_RUNTIME_VERSION = None
        if prev_env is not None:
            os.environ["PAYRAIL_STRIPE_RUNTIME_VERSION"] = prev_env


def test_sentinel_proxy_fetch_helper_and_kwargs_forwarding():
    import subprocess
    from pathlib import Path
    from unittest.mock import patch
    import sentinel_quickjs

    # 1. Verify proxyFetch helper is present and wrapper JS parses cleanly in Node
    wrapper = sentinel_quickjs._WRAPPER_JS
    assert "function proxyFetch(" in wrapper
    assert "method: 'CONNECT'" in wrapper
    assert "Proxy-Authorization" in wrapper
    assert "delete payload.proxy;" in wrapper

    with tempfile.TemporaryDirectory() as tmp:
        wrapper_file = Path(tmp) / "wrapper.js"
        wrapper_file.write_text(wrapper, encoding="utf-8")
        proc = subprocess.run(
            [sentinel_quickjs._resolve_node_binary(), "--check", str(wrapper_file)],
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert proc.returncode == 0, f"wrapper JS syntax error: {proc.stderr}"

    # 2. Verify get_sentinel_so_token_via_quickjs forwards page_url and proxy (explicit & from session.proxies)
    captured: list[dict] = []

    class _FakeSession:
        proxies = {"https": "http://sess_u:sess_p@proxy.local:8080"}

    def _fake_run(*, action, sdk_file, quickjs_script, payload, timeout_ms):
        captured.append({"action": action, "payload": dict(payload)})
        return {
            "so_token": {
                "so": "so_tok_1",
                "c": "c_shared_1",
                "id": payload["device_id"],
                "flow": payload["flow"],
            }
        }

    with patch("sentinel_quickjs.discover_sentinel_version", return_value="20260810913b"), \
         patch("sentinel_quickjs._ensure_sdk_file", return_value=Path("/tmp/fake_sdk.js")), \
         patch("sentinel_quickjs._run_quickjs_action", side_effect=_fake_run):
        res1 = sentinel_quickjs.get_sentinel_so_token_via_quickjs(
            _FakeSession(),
            "did-1",
            flow="checkout_session_approval",
            page_url="https://chatgpt.com/checkout",
            expected_c="c_shared_1",
        )
        assert res1 == '{"so":"so_tok_1","c":"c_shared_1","id":"did-1","flow":"checkout_session_approval"}'
        assert captured[-1]["action"] == "observer"
        assert captured[-1]["payload"]["page_url"] == "https://chatgpt.com/checkout"
        assert captured[-1]["payload"]["proxy"] == "http://sess_u:sess_p@proxy.local:8080"

        res2 = sentinel_quickjs.get_sentinel_so_token_via_quickjs(
            _FakeSession(),
            "did-2",
            flow="checkout_session_approval",
            proxy="http://explicit:pw@other.local:9090",
            expected_c="c_shared_1",
        )
        assert res2 == '{"so":"so_tok_1","c":"c_shared_1","id":"did-2","flow":"checkout_session_approval"}'
        assert captured[-1]["payload"]["page_url"] == "https://chatgpt.com/"
        assert captured[-1]["payload"]["proxy"] == "http://explicit:pw@other.local:9090"


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    raise SystemExit(1 if failures else 0)
