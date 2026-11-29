"""Raw QR and mobile payment payload extraction from Stripe intents and instruction pages.

Zero-dependency helper that extracts scannable QR data (Pix EMV strings,
UPI ``upi://mandate`` / ``upi://pay`` deep links) and hosted QR image URLs
from either a Stripe PaymentIntent/SetupIntent JSON payload or a hosted
``payments.stripe.com/{upi|qr}/instructions/...`` HTML document.
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any
from urllib.parse import urlencode, urlparse

_DATA_MESSAGE_RE = re.compile(r'data-message=["\']([^"\']+)["\']', re.I)

_QR_ACTION_KEYS = (
    "pix_display_qr_code",
    "upi_handle_redirect_or_display_qr_code",
    "display_upi_qr_code",
    "promptpay_display_qr_code",
    "paynow_display_qr_code",
    "wechat_pay_display_qr_code",
    "alipay_handle_redirect",
)


def _clean(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return ""
    return str(val).strip()


def _is_stripe_instructions_url(url: str) -> bool:
    u = _clean(url)
    if not u:
        return False
    try:
        parsed = urlparse(u)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    return host == "payments.stripe.com" and ("/instructions/" in path)


def extract_qr_from_intent(payload: Any) -> dict[str, Any]:
    """Extract QR fields from a Stripe PaymentIntent / SetupIntent dict."""
    out: dict[str, Any] = {}
    if not isinstance(payload, dict):
        return out

    na = payload.get("next_action")
    if not isinstance(na, dict):
        return out

    def _consume_container(obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        qr_sub = obj.get("qr_code") if isinstance(obj.get("qr_code"), dict) else None
        for src in (qr_sub, obj):
            if not isinstance(src, dict):
                continue
            if not out.get("qr_data"):
                cand = _clean(src.get("data"))
                if cand:
                    out["qr_data"] = cand
            if not out.get("qr_image_url"):
                for k in ("image_url_png", "image_url_svg", "image_url"):
                    cand = _clean(src.get(k))
                    if cand:
                        out["qr_image_url"] = cand
                        break
            if not out.get("qr_image_url_svg"):
                cand = _clean(src.get("image_url_svg"))
                if cand:
                    out["qr_image_url_svg"] = cand
            if not out.get("mobile_auth_url"):
                for k in ("mobile_auth_url", "upi_intent_url"):
                    cand = _clean(src.get(k))
                    if cand:
                        out["mobile_auth_url"] = cand
                        break
            if "qr_expires_at" not in out:
                exp = src.get("expires_at")
                if isinstance(exp, (int, float)) and exp > 0:
                    out["qr_expires_at"] = int(exp)

    for key in _QR_ACTION_KEYS:
        if isinstance(na.get(key), dict):
            _consume_container(na[key])

    for key, val in na.items():
        if key == "type" or key in _QR_ACTION_KEYS or not isinstance(val, dict):
            continue
        _consume_container(val)

    if out.get("qr_data") and not out.get("mobile_auth_url"):
        if str(out["qr_data"]).lower().startswith("upi://"):
            out["mobile_auth_url"] = out["qr_data"]
    if out.get("mobile_auth_url") and not out.get("qr_data"):
        out["qr_data"] = out["mobile_auth_url"]
    return out


def extract_qr_from_instructions_html(html: str) -> dict[str, Any]:
    """Decode ``<meta id="payload" data-message="...">`` from Stripe hosted QR HTML."""
    out: dict[str, Any] = {}
    if not html:
        return out
    match = _DATA_MESSAGE_RE.search(html)
    if not match:
        return out
    raw_b64 = match.group(1).strip()
    try:
        padded = raw_b64 + "=" * (-len(raw_b64) % 4)
        decoded = base64.b64decode(padded).decode("utf-8", errors="replace")
        data = json.loads(decoded)
    except Exception:
        return out
    if not isinstance(data, dict):
        return out

    mobile_auth = _clean(data.get("mobile_auth_url"))
    if mobile_auth:
        out["mobile_auth_url"] = mobile_auth
        out["qr_data"] = mobile_auth

    qr_obj = data.get("qr_code") if isinstance(data.get("qr_code"), dict) else {}
    if qr_obj:
        if not out.get("qr_data") and _clean(qr_obj.get("data")):
            out["qr_data"] = _clean(qr_obj.get("data"))
        for k in ("image_url_png", "image_url_svg", "image_url"):
            if not out.get("qr_image_url") and _clean(qr_obj.get(k)):
                out["qr_image_url"] = _clean(qr_obj.get(k))
                break
        if _clean(qr_obj.get("image_url_svg")):
            out["qr_image_url_svg"] = _clean(qr_obj.get("image_url_svg"))

    exp = data.get("expires_at") or data.get("expires_after_timestamp")
    if isinstance(exp, (int, float)) and exp > 0:
        out["qr_expires_at"] = int(exp)

    csec = _clean(data.get("client_secret"))
    pk = _clean(data.get("publishable_key"))
    if csec and "_secret_" in csec:
        out["_intent_client_secret"] = csec
    if pk:
        out["_publishable_key"] = pk
    return out


def _strip_internal(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if not k.startswith("_") and v not in ("", None)}


def enrich_qr_payload(
    client: Any,
    long_url: str,
    stripe_proxy: str,
    *,
    intent_payload: dict[str, Any] | None = None,
    stripe_headers: dict[str, str] | None = None,
    nav_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Best-effort extraction of ``qr_data``, ``qr_image_url``, and ``mobile_auth_url``.

    Never raises; returns only populated public keys.
    """
    merged: dict[str, Any] = {}
    try:
        if isinstance(intent_payload, dict):
            merged.update(extract_qr_from_intent(intent_payload))
    except Exception:
        pass

    need_more = not (merged.get("qr_data") and merged.get("qr_image_url"))
    if not need_more or client is None or not _is_stripe_instructions_url(long_url):
        return _strip_internal(merged)

    html_info: dict[str, Any] = {}
    try:
        st, text, _ = client.request(
            "GET",
            long_url,
            headers=nav_headers or {"accept": "text/html,application/xhtml+xml"},
            allow_redirects=False,
            proxy=stripe_proxy,
            timeout=15.0,
        )
        if st == 200 and text:
            html_info = extract_qr_from_instructions_html(text)
            for k, v in html_info.items():
                if not k.startswith("_") and k not in merged and v not in ("", None):
                    merged[k] = v
    except Exception:
        pass

    csec = str(html_info.get("_intent_client_secret") or "")
    pk = str(html_info.get("_publishable_key") or "")
    if (not merged.get("qr_data") or not merged.get("qr_image_url")) and csec and pk and "_secret_" in csec:
        try:
            intent_id = csec.split("_secret_", 1)[0]
            kind = "setup_intents" if intent_id.startswith("seti_") else "payment_intents"
            qs = urlencode({"client_secret": csec, "key": pk})
            url = f"https://api.stripe.com/v1/{kind}/{intent_id}?{qs}"
            st, text, _ = client.request(
                "GET",
                url,
                headers=stripe_headers or {"accept": "application/json"},
                proxy=stripe_proxy,
                timeout=15.0,
            )
            if st == 200 and text:
                pi_data = json.loads(text)
                for k, v in extract_qr_from_intent(pi_data).items():
                    if k not in merged and v not in ("", None):
                        merged[k] = v
        except Exception:
            pass

    return _strip_internal(merged)
