"""GoPay modern checkout helpers — ported from yb1320057104/tilian:gopay_engine/gopay_custom_flow.py.

Pure functions; no side effects beyond the HTTP calls the caller asks for.
Designed to plug into payrail-hub's `_run_upi_attempt` / `_run_upi_india_phase`.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

_ATTESTATION_RE = re.compile(r'"webDeploymentAttestation"\s*:\s*"([^"]+)"')
_ATTESTATION_ALT_RE = re.compile(r'[^A-Za-z0-9]webDeploymentAttestation[=:]\s*["\']?([A-Za-z0-9._-]+)')
_OAICS_GOPAY_CUSTOM_METHOD_ID = "gopay"
_PM_REDIRECT_RE = re.compile(r'https?://pm-redirects\.stripe\.com/authorize/[^\s\"\'<>]+')
_MIDTRANS_REDIRECT_RE = re.compile(
    r'https?://app\.midtrans\.com/snap/v[34]/redirection/[0-9a-fA-F-]{36}'
)
_MIDTRANS_ANY_RE = re.compile(r'https?://app\.midtrans\.com/[^\s\"\'<>]+')
_META_REFRESH_RE = re.compile(r"(?i)url\s*=\s*['\"]?([^'\"\s>]+)")
_CHATGPT_CLIENT_VERSION = "prod-180ca8b8699a733aef330b7026892aee9bf85fbe"
_CHATGPT_CLIENT_BUILD = "9758774"
_STRIPE_VERSION = "2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1"
_STRIPE_RUNTIME_VERSION = "b0f5e7abe5"


def extract_attestation(html: str) -> str:
    """Read webDeploymentAttestation from chatgpt.com HTML/RSC payload."""
    text = str(html or "")
    for pattern in (_ATTESTATION_RE, _ATTESTATION_ALT_RE):
        match = pattern.search(text)
        if match:
            value = match.group(1).strip()
            if value and "." in value:
                return value
    return ""


def attestation_from_env() -> str:
    for key in ("MIN_GCASH_ATTESTATION", "MIN_OAICS_ATTESTATION", "PAYRAIL_ATTESTATION"):
        value = str(os.environ.get(key) or "").strip()
        if value and "." in value:
            return value
    return ""


def jwt_account_id(token: str) -> str:
    try:
        payload = str(token or "").split(".")[1]
        payload += "=" * (-len(payload) % 4)
        import base64
        claims = json.loads(base64.urlsafe_b64decode(payload))
        auth = claims.get("https://api.openai.com/auth") or {}
        return str(auth.get("chatgpt_account_id") or "").strip() if isinstance(auth, dict) else ""
    except Exception:
        return ""


def apply_runtime_fingerprint(confirm_form: dict[str, str]) -> None:
    """Inject HAR-proven Stripe.js anti-bot fields (not bound to cs/time)."""
    for key in ("js_checksum", "rv_timestamp"):
        value = str(os.environ.get("PAYRAIL_STRIPE_" + key.upper()) or "").strip()
        if value:
            confirm_form[key] = value
    confirm_form["version"] = str(os.environ.get("PAYRAIL_STRIPE_RUNTIME_VERSION") or _STRIPE_RUNTIME_VERSION).strip()
    confirm_form["_stripe_version"] = str(os.environ.get("PAYRAIL_STRIPE_VERSION") or _STRIPE_VERSION).strip()


def extract_gopay_redirect(payload: Any) -> str:
    try:
        text = json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload
    except Exception:
        text = str(payload or "")
    match = _PM_REDIRECT_RE.search(text) or _MIDTRANS_REDIRECT_RE.search(text) or _MIDTRANS_ANY_RE.search(text)
    return match.group(0) if match else ""


def meta_refresh_target(html: str) -> str:
    match = _META_REFRESH_RE.search(str(html or ""))
    return match.group(1).strip() if match else ""


def expected_amount_minor(payload: dict) -> int | None:
    total = payload.get("total_summary") if isinstance(payload, dict) else None
    if isinstance(total, dict) and total.get("due") is not None:
        try:
            return int(total["due"])
        except (TypeError, ValueError):
            pass
    invoice = payload.get("invoice") if isinstance(payload, dict) else None
    if isinstance(invoice, dict) and invoice.get("amount_due") is not None:
        try:
            return int(invoice["amount_due"])
        except (TypeError, ValueError):
            pass
    return None
