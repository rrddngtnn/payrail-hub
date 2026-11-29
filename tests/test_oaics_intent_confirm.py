"""OAICS deferred-intent confirm wiring checks."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import upi_link_service as svc  # noqa: E402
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
    client = svc.UpiHttpClient("http://user:pass@example.invalid:8080", region="ID")
    try:
        assert client.proxy == "http://user:pass@example.invalid:8080"
        assert client._apply_proxy("") == ""
        assert client.proxy == ""
        assert not client.session.proxies
        assert client._apply_proxy(None) == "http://user:pass@example.invalid:8080"
    finally:
        client.close()


def test_resolve_stripe_proxy_routes(monkeypatch):
    assert svc._resolve_stripe_proxy("http://regional.invalid") == "http://regional.invalid"
    assert svc._resolve_stripe_proxy("http://regional.invalid", options={"direct_stripe": True}) == ""
    assert svc._resolve_stripe_proxy("http://regional.invalid", options={"stripeProxy": "http://stripe.invalid"}) == "http://stripe.invalid"
    assert svc._resolve_stripe_proxy("http://regional.invalid", options={"stripe_proxy": "direct"}) == ""
    monkeypatch.setenv("PAYRAIL_STRIPE_PROXY_GOPAY", "http://env.invalid")
    assert svc._resolve_stripe_proxy("http://regional.invalid", spec=GOPAY_SPEC) == "http://env.invalid"
    monkeypatch.delenv("PAYRAIL_STRIPE_PROXY_GOPAY")


def test_oaics_confirm_checkout_uses_confirm_token_field(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(svc, "_oaics_headers", lambda *a, **k: {})
    svc._oaics_confirm_checkout(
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
    found, intent_id = svc._oaics_confirm_stripe_intent(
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
    rotated = svc._proxy_with_fresh_sid(base)
    assert rotated != base
    assert "-Lsid-" in rotated and "-TTL-3600" in rotated


def test_cs_phase_honors_separate_stripe_client_signature():
    import inspect
    sig = inspect.signature(svc._run_upi_india_phase)
    assert "stripe_client" in sig.parameters
    assert "stripe_proxy" in sig.parameters


def test_setup_intent_uses_setup_intents_endpoint():
    client = _FakeClient({"status": "requires_action"})
    svc._oaics_confirm_stripe_intent(
        client, "seti_9", "seti_9_secret_abc", "ctoken_2",
        "https://chatgpt.com/checkout/verify", "pk_live_1",
        "stripe-js-id-2", "2025-03-31.basil", "", spec=GOPAY_SPEC,
        intent_type="setup_intent",
    )
    assert client.calls[0][1] == "https://api.stripe.com/v1/setup_intents/seti_9/confirm"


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
