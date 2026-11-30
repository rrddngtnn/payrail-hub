"""OAICS deferred-intent confirm wiring checks."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import http_client, oaics_flow, proxy_routing, stripe_pages_flow, upi_link_service as svc  # noqa: E402
from api_python.rail_specs import GOPAY_SPEC  # noqa: E402


class _FakeClient:
    def __init__(self, payload: dict | None = None):
        self.calls: list[tuple[str, str, dict]] = []
        self.payload = payload or {"status": "success"}
        self.ua = "Mozilla/5.0 test"
        self.accept_language = "en-ID,id;q=0.9"
        self.sec_ch_ua = '"Google Chrome";v="136", "Chromium";v="136", "Not.A/Brand";v="99"'
        self.sec_ch_ua_platform = '"Windows"'

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        return 200, __import__("json").dumps(self.payload), {}


def test_apply_proxy_empty_string_clears_base_proxy():
    client = http_client.UpiHttpClient("http://user:pass@example.invalid:8080", region="ID")
    try:
        assert client.proxy == "http://user:pass@example.invalid:8080"
        assert client._apply_proxy("") == ""
        assert client.proxy == ""
        assert not client.session.proxies
        assert client._apply_proxy(None) == "http://user:pass@example.invalid:8080"
    finally:
        client.close()


def test_resolve_stripe_proxy_routes(monkeypatch):
    assert proxy_routing._resolve_stripe_proxy("http://regional.invalid") == "http://regional.invalid"
    assert proxy_routing._resolve_stripe_proxy("http://regional.invalid", options={"direct_stripe": True}) == ""
    assert proxy_routing._resolve_stripe_proxy("http://regional.invalid", options={"stripeProxy": "http://stripe.invalid"}) == "http://stripe.invalid"
    assert proxy_routing._resolve_stripe_proxy("http://regional.invalid", options={"stripe_proxy": "direct"}) == ""
    monkeypatch.setenv("PAYRAIL_STRIPE_PROXY_GOPAY", "http://env.invalid")
    assert proxy_routing._resolve_stripe_proxy("http://regional.invalid", spec=GOPAY_SPEC) == "http://env.invalid"
    monkeypatch.delenv("PAYRAIL_STRIPE_PROXY_GOPAY")


def test_oaics_confirm_checkout_uses_confirm_token_field(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(oaics_flow, "_oaics_headers", lambda *a, **k: {})
    oaics_flow._oaics_confirm_checkout(
        client, "token", "oaics_1", "openai_llc", "ctoken_1",
        "https://chatgpt.com/checkout/verify", 34900000,
        "https://chatgpt.com/checkout/openai_llc/oaics_1", "http://regional.invalid",
        spec=GOPAY_SPEC,
    )
    method, url, kwargs = client.calls[0]
    assert method == "POST"
    assert url.endswith("/backend-api/payments/checkout/confirm")
    assert kwargs["json_body"] == {
        "checkout_session_id": "oaics_1",
        "confirm_token": "ctoken_1",
        "selected_payment_method_type": "gopay",
    }


def test_oaics_confirm_stripe_intent_form_and_endpoint():
    redirect = "https://pm-redirects.stripe.com/authorize/acct_1/pa_nonce_1"
    payload = {
        "status": "requires_action",
        "next_action": {"type": "redirect_to_url", "redirect_to_url": {"url": redirect}},
    }
    client = _FakeClient(payload)
    found, intent_id = oaics_flow._oaics_confirm_stripe_intent(
        client, "pi_123", "pi_123_secret_abc", "ctoken_1",
        "https://chatgpt.com/checkout/verify", "pk_live_1",
        "stripe-js-id-1", "2025-03-31.basil", "", spec=GOPAY_SPEC,
    )
    assert found == redirect
    assert intent_id == "pi_123"
    method, url, kwargs = client.calls[0]
    assert method == "POST"
    assert url == "https://api.stripe.com/v1/payment_intents/pi_123/confirm"
    assert kwargs["proxy"] == ""
    assert kwargs["form"]["confirmation_token"] == "ctoken_1"
    assert kwargs["form"]["client_secret"] == "pi_123_secret_abc"
    assert kwargs["form"]["key"] == "pk_live_1"
    assert kwargs["form"]["client_attribution_metadata[merchant_integration_source]"] == "l1"


def test_cli_adds_repo_root_for_sentinel_quickjs():
    cli_path = os.path.join(os.path.dirname(__file__), "..", "scripts", "run_upi_extract_local.py")
    src = open(cli_path, encoding="utf-8").read()
    assert "sys.path.insert(0, ROOT)" in src
    assert "sys.path.insert(0, os.path.join(ROOT, 'api_python'))" in src


def test_unusual_activity_is_retryable_with_fresh_sid():
    exc = RuntimeError("checkout create failed: HTTP 400 {\"detail\":\"Our systems have detected unusual activity. Please try again later.\"}")
    assert svc._is_rebuild_retryable(exc) is True
    base = "http://res-id-Lsid-123456789-TTL-3600:pass@proxy.invalid:443"
    rotated = proxy_routing._proxy_with_fresh_sid(base)
    assert rotated != base
    assert "-Lsid-" in rotated and "-TTL-3600" in rotated


def test_cs_phase_honors_separate_stripe_client_signature():
    import inspect
    sig = inspect.signature(stripe_pages_flow._run_upi_india_phase)
    assert "stripe_client" in sig.parameters
    assert "stripe_proxy" in sig.parameters


def test_br_cpf_tax_id_generated_and_sent_in_confirmation_token():
    from api_python.identity import env_billing_identity
    from api_python.rail_specs import PIX_SPEC

    billing = env_billing_identity("BR", env_prefix="PIX_BILLING_", seed="pix-test-1")
    assert len(billing.tax_id) == 11 and billing.tax_id.isdigit()
    # Verify mod-11 check digits
    digits = [int(c) for c in billing.tax_id]
    r1 = (sum(d * w for d, w in zip(digits[:9], range(10, 1, -1))) * 10) % 11
    assert digits[9] == (0 if r1 >= 10 else r1)
    r2 = (sum(d * w for d, w in zip(digits[:10], range(11, 1, -1))) * 10) % 11
    assert digits[10] == (0 if r2 >= 10 else r2)

    client = _FakeClient({"id": "ctoken_pix_1"})
    ctok = oaics_flow._oaics_confirmation_token(
        client, "pk_live_1", billing, "test@example.com",
        "https://chatgpt.com/checkout/verify", "js-1", "es-1", "cfg-1", "",
        spec=PIX_SPEC,
    )
    assert ctok == "ctoken_pix_1"
    form = client.calls[0][2]["form"]
    assert form["payment_method_data[billing_details][tax_id]"] == billing.tax_id


def test_oaics_b_runs_confirm_then_custom_payment_method_start(monkeypatch):
    from api_python.rail_specs import build_custom_spec

    spec = build_custom_spec(country="PH", currency="PHP", payment_method_type="gcash")
    assert spec.matches_payment_url("https://pay.nicepay.co.kr/v1/checkout/pay/abc")

    responses = [
        (200, {"using_automatic_tax": True}),
        (200, {"status": "success"}),
        (200, {"status": "requires_action", "next_action": {"url": "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html?x=1"}}),
    ]
    calls = []

    class _SeqClient(_FakeClient):
        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            st, body = responses.pop(0)
            return st, __import__("json").dumps(body), {}

    monkeypatch.setattr(oaics_flow, "_oaics_headers", lambda *a, **k: {})
    monkeypatch.setattr(oaics_flow, "_jwt_email", lambda t: "user@example.com")
    client = _SeqClient()
    steps = []
    res = oaics_flow._run_oaics_custom_method_path(
        client, "tok", "oaics_ph1", "openai_llc", "http://ph.invalid",
        {"custom_payment_methods": [{"id": "cpmt_gcash_1", "options": {"type": "static"}}]},
        lambda n, s, d: steps.append((n, s, d)), steps,
        spec=spec, opts={},
    )
    assert res["success"] is True
    assert res["long_url"].startswith("https://m.gcash.com/")
    assert calls[1][1].endswith("/backend-api/payments/checkout/confirm")
    assert calls[1][2]["json_body"] == {
        "checkout_session_id": "oaics_ph1",
        "selected_payment_method_type": "cpmt_gcash_1",
    }
    assert calls[2][1].endswith("/backend-api/payments/checkout/custom_payment_method/start")
    assert calls[2][2]["json_body"] == {
        "checkout_session_id": "oaics_ph1",
        "custom_payment_method_type_id": "cpmt_gcash_1",
    }


def test_setup_intent_uses_setup_intents_endpoint():
    client = _FakeClient({"status": "requires_action"})
    oaics_flow._oaics_confirm_stripe_intent(
        client, "seti_9", "seti_9_secret_abc", "ctoken_2",
        "https://chatgpt.com/checkout/verify", "pk_live_1",
        "stripe-js-id-2", "2025-03-31.basil", "", spec=GOPAY_SPEC,
        intent_type="setup_intent",
    )
    assert client.calls[0][1] == "https://api.stripe.com/v1/setup_intents/seti_9/confirm"


def test_oaics_flow_owns_symbols_without_aliases_on_upi_link_service():
    moved = (
        "_import_oaics_runtime",
        "_oaics_headers",
        "_oaics_amount_minor",
        "_usable_custom_methods",
        "_explicit_custom_method_override",
        "_match_custom_method",
        "_resolve_oaics_cpmt_id",
        "_fetch_oaics_state",
        "_oaics_submit_taxes",
        "_oaics_elements_session",
        "_oaics_confirmation_token",
        "_oaics_confirm_checkout",
        "_oaics_confirm_stripe_intent",
        "_run_oaics_elements_path",
        "_run_oaics_custom_method_path",
        "_run_oaics_flow",
    )
    for name in moved:
        assert hasattr(oaics_flow, name), f"missing {name} on oaics_flow"
        assert not hasattr(svc, name), f"unexpected alias {name} on upi_link_service"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            if name == "test_resolve_stripe_proxy_routes":
                class _Monkeypatch:
                    def setenv(self, key, val):
                        os.environ[key] = val

                    def delenv(self, key):
                        os.environ.pop(key, None)

                fn(_Monkeypatch())
            else:
                fn()
            print(f"PASS {name}")
