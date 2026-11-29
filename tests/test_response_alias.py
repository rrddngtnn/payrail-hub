"""Offline tests for additive extraction response aliases."""
from __future__ import annotations

import copy
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python.rail_specs import GOPAY_SPEC, IDEAL_SPEC, UPI_SPEC  # noqa: E402
from api_python.response_alias import apply_extract_aliases  # noqa: E402


def test_gopay_midtrans_url_adds_redirect_snap_and_amount_aliases():
    url = "https://app.midtrans.com/snap/v4/redirection/43046030-b1b4-4c94-98e6-213ce776b082"
    src = {
        "success": True,
        "ok": True,
        "long_url": url,
        "cs_id": "oaics_123",
        "billing_country": "ID",
        "currency": "IDR",
        "amount": 329000,
        "rail_id": "gopay",
        "qr_data": "00020101021226610016ID.CO.GOJEK.WWW",
        "qr_image_url": "https://api.midtrans.com/v2/qris/abc/qr-code",
    }

    out = apply_extract_aliases(src, rail_id="gopay")

    assert out["long_url"] == url
    assert out["gopay_redirect_url"] == url
    assert out["midtrans_snap_url"] == url
    assert out["gopay_qr_data"] == "00020101021226610016ID.CO.GOJEK.WWW"
    assert out["gopay_qr_image_url"] == "https://api.midtrans.com/v2/qris/abc/qr-code"
    assert out["amount_total"] == 329000
    assert "promo_applied" not in out
    assert "upi_redirect_url" not in out


def test_midtrans_host_detection_works_without_gopay_rail_id():
    url = "https://app.sandbox.midtrans.com/snap/v4/redirection/11111111-2222-3333-4444-555555555555"
    out = apply_extract_aliases({"long_url": url, "amount": 150000})

    assert out["long_url"] == url
    assert out["gopay_redirect_url"] == url
    assert out["midtrans_snap_url"] == url
    assert out["amount_total"] == 150000
    assert "gopay_qr_data" not in out
    assert "gopay_qr_image_url" not in out


def test_gopay_non_midtrans_url_via_spec_sets_gopay_redirect_only():
    url = "https://pm-redirects.stripe.com/authorize/acct_123/pa_nonce_abc"
    out = apply_extract_aliases({"long_url": url}, spec=GOPAY_SPEC)

    assert out["long_url"] == url
    assert out["gopay_redirect_url"] == url
    assert "midtrans_snap_url" not in out


def test_upi_next_action_fields_and_zero_amount_promo():
    hosted = "https://payments.stripe.com/upi/instructions/upi_inst_123"
    qr_uri = "upi://pay?pa=stripe@icici&pn=OpenAI&am=0.00&cu=INR"
    qr_png = "https://qr.stripe.com/upi_inst_123.png"
    src = {
        "success": True,
        "ok": True,
        "long_url": hosted,
        "cs_id": "cs_live_upi_1",
        "currency": "INR",
        "amount": 0,
        "promo_applied": True,
        "next_action": {
            "type": "upi_handle_redirect_or_display_qr_code",
            "upi_handle_redirect_or_display_qr_code": {
                "hosted_instructions_url": hosted,
                "qr_code": {
                    "data": qr_uri,
                    "image_url_png": qr_png,
                    "image_url_svg": "https://qr.stripe.com/upi_inst_123.svg",
                },
            },
        },
    }

    out = apply_extract_aliases(src, spec=UPI_SPEC)

    assert out["long_url"] == hosted
    assert out["amount"] == 0
    assert out["amount_total"] == 0
    assert out["promo_applied"] is True
    assert out["next_action_type"] == "upi_handle_redirect_or_display_qr_code"
    assert out["upi_redirect_url"] == hosted
    assert out["upi_hosted_url"] == hosted
    assert out["upi_qr_data"] == qr_uri
    assert out["upi_qr_image_url"] == qr_png
    assert "gopay_redirect_url" not in out
    assert "midtrans_snap_url" not in out


def test_upi_display_qr_code_and_scheme_detection():
    qr_uri = "upi://pay?pa=merchant@bank&tn=Plus"
    src = {
        "long_url": qr_uri,
        "coupon_applied": False,
        "next_action": {
            "display_upi_qr_code": {
                "hosted_instructions_url": "https://payments.stripe.com/upi/instructions/disp_1",
                "qr_code": {
                    "image_url_svg": "https://qr.stripe.com/disp_1.svg",
                },
            },
        },
    }

    out = apply_extract_aliases(src)

    assert out["next_action_type"] == "display_upi_qr_code"
    assert out["upi_redirect_url"] == qr_uri
    assert out["upi_qr_data"] == qr_uri
    assert out["upi_hosted_url"] == "https://payments.stripe.com/upi/instructions/disp_1"
    assert out["upi_qr_image_url"] == "https://qr.stripe.com/disp_1.svg"
    assert out["promo_applied"] is False


def test_generic_rail_pass_through_without_provider_leakage():
    ideal_src = {
        "success": True,
        "ok": True,
        "long_url": "https://hooks.stripe.com/redirect/authenticate/src_123",
        "cs_id": "cs_live_nl_1",
        "billing_country": "NL",
        "currency": "EUR",
        "amount": 2000,
        "rail_id": "ideal",
        "qr_data": "non-gopay-non-upi-qr",
    }

    out = apply_extract_aliases(ideal_src, spec=IDEAL_SPEC)

    assert out["long_url"] == ideal_src["long_url"]
    assert out["amount_total"] == 2000
    for unexpected in (
        "gopay_redirect_url",
        "midtrans_snap_url",
        "gopay_qr_data",
        "gopay_qr_image_url",
        "upi_redirect_url",
        "upi_qr_data",
        "upi_qr_image_url",
        "upi_hosted_url",
        "promo_applied",
        "next_action_type",
    ):
        assert unexpected not in out

    minimal = {"success": True, "long_url": "https://m.momo.vn/pay/abc", "rail_id": "momo"}
    out_min = apply_extract_aliases(minimal, rail_id="momo")
    assert out_min == minimal
    assert out_min is not minimal


def test_no_mutation_of_original_dict_or_existing_keys():
    url = "https://app.midtrans.com/snap/v4/redirection/99999999-aaaa-bbbb-cccc-dddddddddddd"
    original = {
        "success": True,
        "long_url": url,
        "gopay_redirect_url": "https://existing.example/keep-me",
        "gopay_qr_data": "existing-qr",
        "gopay_qr_image_url": "https://existing.example/qr.png",
        "amount": 1000,
        "amount_total": 950,
        "promo_applied": False,
        "qr_data": "ignored-because-existing-kept",
    }
    snapshot = copy.deepcopy(original)

    out = apply_extract_aliases(original, rail_id="gopay")

    assert original == snapshot
    assert out is not original
    assert out["long_url"] == url
    assert out["gopay_redirect_url"] == "https://existing.example/keep-me"
    assert out["midtrans_snap_url"] == url
    assert out["gopay_qr_data"] == "existing-qr"
    assert out["gopay_qr_image_url"] == "https://existing.example/qr.png"
    assert out["amount"] == 1000
    assert out["amount_total"] == 950
    assert out["promo_applied"] is False


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
