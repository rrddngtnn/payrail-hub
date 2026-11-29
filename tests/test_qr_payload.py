"""Tests for raw QR / mobile auth payload extraction and new built-in rail presets."""
from __future__ import annotations

import base64
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import qr_payload  # noqa: E402
from api_python.main import ExtractBody  # noqa: E402
from api_python.rail_specs import (  # noqa: E402
    GCASH_SPEC,
    KAKAOPAY_SPEC,
    NAVERPAY_SPEC,
    PAYPAL_SPEC,
    SPECS,
    get_spec,
)


def test_extract_qr_from_pix_intent_payload():
    intent = {
        "id": "pi_pix_1",
        "status": "requires_action",
        "next_action": {
            "type": "pix_display_qr_code",
            "pix_display_qr_code": {
                "data": "00020126580014BR.GOV.BCB.PIX0136abc-123",
                "expires_at": 1796000000,
                "hosted_instructions_url": "https://payments.stripe.com/qr/instructions/abc",
                "image_url_png": "https://qr.stripe.com/test.png",
                "image_url_svg": "https://qr.stripe.com/test.svg",
            },
        },
    }
    res = qr_payload.extract_qr_from_intent(intent)
    assert res["qr_data"] == "00020126580014BR.GOV.BCB.PIX0136abc-123"
    assert res["qr_image_url"] == "https://qr.stripe.com/test.png"
    assert res["qr_image_url_svg"] == "https://qr.stripe.com/test.svg"
    assert res["qr_expires_at"] == 1796000000


def test_extract_qr_from_upi_instructions_html():
    payload = {
        "type": "upi",
        "payment_method_type": "upi",
        "mobile_auth_url": "upi://mandate?ver=01&pa=openai.cb.cfp@axisbank&am=1999.00",
        "client_secret": "pi_upi1_secret_xyz",
        "publishable_key": "pk_live_123",
        "expires_at": 1796036723,
    }
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    html = f'<html><head><meta id="payload" data-message="{encoded}" /></head></html>'
    res = qr_payload.extract_qr_from_instructions_html(html)
    assert res["mobile_auth_url"] == payload["mobile_auth_url"]
    assert res["qr_data"] == payload["mobile_auth_url"]
    assert res["qr_expires_at"] == 1796036723
    assert res["_intent_client_secret"] == "pi_upi1_secret_xyz"
    assert res["_publishable_key"] == "pk_live_123"


def test_enrich_qr_payload_fetches_html_and_intent_for_qr_image():
    meta = {
        "type": "upi",
        "mobile_auth_url": "upi://mandate?pa=openai@axisbank",
        "client_secret": "pi_upi9_secret_abc",
        "publishable_key": "pk_live_9",
    }
    html = f'<meta id="payload" data-message="{base64.b64encode(json.dumps(meta).encode()).decode()}" />'
    pi_resp = {
        "id": "pi_upi9",
        "next_action": {
            "upi_handle_redirect_or_display_qr_code": {
                "qr_code": {
                    "data": "upi://mandate?pa=openai@axisbank",
                    "image_url_png": "https://qr.stripe.com/upi9.png",
                    "image_url_svg": "https://qr.stripe.com/upi9.svg",
                }
            }
        },
    }

    class _Client:
        def __init__(self):
            self.urls = []

        def request(self, method, url, **kw):
            self.urls.append(url)
            if "payments.stripe.com" in url:
                return 200, html, {}
            return 200, json.dumps(pi_resp), {}

    client = _Client()
    res = qr_payload.enrich_qr_payload(
        client,
        "https://payments.stripe.com/upi/instructions/CDQQARo",
        "",
    )
    assert res["mobile_auth_url"] == "upi://mandate?pa=openai@axisbank"
    assert res["qr_data"] == "upi://mandate?pa=openai@axisbank"
    assert res["qr_image_url"] == "https://qr.stripe.com/upi9.png"
    assert res["qr_image_url_svg"] == "https://qr.stripe.com/upi9.svg"
    assert "_intent_client_secret" not in res
    assert len(client.urls) == 2


def test_new_builtin_rail_presets_and_api_stripe_egress_fields():
    for rid, expected_spec in (
        ("gcash", GCASH_SPEC),
        ("paypal", PAYPAL_SPEC),
        ("kakaopay", KAKAOPAY_SPEC),
        ("naverpay", NAVERPAY_SPEC),
    ):
        assert rid in SPECS
        assert get_spec(rid) is expected_spec

    assert GCASH_SPEC.matches_payment_url("https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html?x=1")
    assert PAYPAL_SPEC.matches_payment_url("https://www.paypal.com/agreements/approve?ba_token=BA-123")
    assert KAKAOPAY_SPEC.matches_payment_url("https://pay.nicepay.co.kr/v1/checkout/pay/abc")
    assert NAVERPAY_SPEC.matches_payment_url("https://pay.nicepay.co.kr/v1/checkout/pay/xyz")

    body = ExtractBody(
        access_token="x" * 30,
        rail="gopay",
        direct_stripe=True,
        stripe_proxy="direct",
    )
    opts = body.to_options()
    assert opts["direct_stripe"] is True
    assert opts["stripe_proxy"] == "direct"
