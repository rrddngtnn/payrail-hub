"""Universal modern checkout runtime helpers (attestation, Stripe fingerprint, redirect extraction).

Pure functions; no hardcoded rail lock-in. Every knob accepts per-request overrides,
per-rail env vars (`PAYRAIL_*_<RAIL>`), and global env vars (`PAYRAIL_*`).
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.request
from typing import Any

_ATTESTATION_RE = re.compile(r'"webDeploymentAttestation"\s*:\s*"([^"]+)"')
_ATTESTATION_ALT_RE = re.compile(r'[^A-Za-z0-9]webDeploymentAttestation[=:]\s*["\']?([A-Za-z0-9._-]+)')
_PM_REDIRECT_RE = re.compile(r'https?://pm-redirects\.stripe\.com/authorize/[^\s\"\'<>]+')
_STRIPE_HOOKS_REDIRECT_RE = re.compile(r'https?://hooks\.stripe\.com/redirect/[^\s\"\'<>]+')
_GENERIC_URL_RE = re.compile(r'https?://[^\s\"\'<>]+')
_LEGACY_ATTESTATION_ENV_KEYS = ("MIN_OAICS_ATTESTATION", "MIN_GCASH_ATTESTATION")
_META_REFRESH_RE = re.compile(r"(?i)url\s*=\s*['\"]?([^'\"\s>]+)")
_DEFAULT_STRIPE_VERSION = (
    "2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1"
)
_DEFAULT_STRIPE_RUNTIME_VERSION = "01fea00c60"
_STRIPE_JS_URL = "https://js.stripe.com/v3/"
_STRIPE_JS_BASIL_URL = "https://js.stripe.com/basil/stripe.js"
_STRIPE_JS_URLS = (_STRIPE_JS_URL, _STRIPE_JS_BASIL_URL)
_STRIPE_RUNTIME_VERSION_RE = re.compile(r'STRIPE_JS_BUILD_SALT\s+[0-9a-f]+\*/"([0-9a-f]{8,16})"')
_STRIPE_RUNTIME_VERSION_FALLBACK_RE = re.compile(r"STRIPE_JS_BUILD_SALT\s+([0-9a-z]{6,})")
_STRIPE_RUNTIME_VERSION_RES = (_STRIPE_RUNTIME_VERSION_RE, _STRIPE_RUNTIME_VERSION_FALLBACK_RE)
_STRIPE_RUNTIME_CACHE_TTL_SEC = 6 * 3600
_CACHED_STRIPE_RUNTIME_VERSION: str | None = None
_CACHED_STRIPE_RUNTIME_VERSION_AT: float = 0.0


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


def attestation_from_env(rail_id: str = "", override: str = "") -> str:
    """Resolve attestation: override > PAYRAIL_ATTESTATION_<RAIL> > PAYRAIL_ATTESTATION > legacy fallbacks."""
    if override and "." in str(override).strip():
        return str(override).strip()
    rid = str(rail_id or "").strip().upper()
    keys = []
    if rid:
        keys.append(f"PAYRAIL_ATTESTATION_{rid}")
    keys.append("PAYRAIL_ATTESTATION")
    keys.extend(_LEGACY_ATTESTATION_ENV_KEYS)
    for key in keys:
        value = str(os.environ.get(key) or "").strip()
        if value and "." in value:
            return value
    return ""


def jwt_account_id(token: str) -> str:
    try:
        payload = str(token or "").split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        auth = claims.get("https://api.openai.com/auth") or {}
        return str(auth.get("chatgpt_account_id") or "").strip() if isinstance(auth, dict) else ""
    except Exception:
        return ""


def _env_with_rail(base_key: str, rail_id: str = "") -> str:
    rid = str(rail_id or "").strip().upper()
    if rid:
        val = str(os.environ.get(f"{base_key}_{rid}") or "").strip()
        if val:
            return val
    return str(os.environ.get(base_key) or "").strip()


def discover_stripe_runtime_version(
    *,
    rail_id: str = "",
    force_refresh: bool = False,
    timeout: float = 5.0,
) -> str:
    """Discover the current Stripe.js runtime build hash with per-process cache.

    Precedence: PAYRAIL_STRIPE_RUNTIME_VERSION_<RAIL> > PAYRAIL_STRIPE_RUNTIME_VERSION
    > cached discovered value > fetched from https://js.stripe.com/v3/ or
    https://js.stripe.com/basil/stripe.js > default fallback.
    Offline-safe: network/parse failures return the default without raising.
    """
    global _CACHED_STRIPE_RUNTIME_VERSION, _CACHED_STRIPE_RUNTIME_VERSION_AT
    env_ver = _env_with_rail("PAYRAIL_STRIPE_RUNTIME_VERSION", rail_id)
    if env_ver:
        return env_ver
    cache_fresh = (
        _CACHED_STRIPE_RUNTIME_VERSION_AT == 0.0
        or (time.monotonic() - _CACHED_STRIPE_RUNTIME_VERSION_AT) < _STRIPE_RUNTIME_CACHE_TTL_SEC
    )
    if _CACHED_STRIPE_RUNTIME_VERSION and not force_refresh and cache_fresh:
        return _CACHED_STRIPE_RUNTIME_VERSION
    for url in _STRIPE_JS_URLS:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "*/*",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(2 * 1024 * 1024)
            text = raw.decode("utf-8", errors="ignore")
            for pattern in _STRIPE_RUNTIME_VERSION_RES:
                match = pattern.search(text)
                if match:
                    _CACHED_STRIPE_RUNTIME_VERSION = match.group(1)
                    _CACHED_STRIPE_RUNTIME_VERSION_AT = time.monotonic()
                    return _CACHED_STRIPE_RUNTIME_VERSION
        except Exception:
            continue
    _CACHED_STRIPE_RUNTIME_VERSION = _DEFAULT_STRIPE_RUNTIME_VERSION
    _CACHED_STRIPE_RUNTIME_VERSION_AT = time.monotonic()
    return _CACHED_STRIPE_RUNTIME_VERSION


def apply_runtime_fingerprint(
    confirm_form: dict[str, str],
    *,
    rail_id: str = "",
    overrides: dict[str, Any] | None = None,
) -> None:
    """Inject Stripe.js anti-bot fields: per-request overrides > per-rail env > global env > default."""
    ov = overrides if isinstance(overrides, dict) else {}

    for field, ov_key, env_key in (
        ("js_checksum", "stripe_js_checksum", "PAYRAIL_STRIPE_JS_CHECKSUM"),
        ("rv_timestamp", "stripe_rv_timestamp", "PAYRAIL_STRIPE_RV_TIMESTAMP"),
    ):
        value = str(ov.get(ov_key) or ov.get(field) or _env_with_rail(env_key, rail_id) or "").strip()
        if value:
            confirm_form[field] = value

    version = str(
        ov.get("stripe_runtime_version")
        or _env_with_rail("PAYRAIL_STRIPE_RUNTIME_VERSION", rail_id)
        or confirm_form.get("version")
        or discover_stripe_runtime_version(rail_id=rail_id)
    ).strip()
    if version:
        confirm_form["version"] = version

    stripe_ver = str(
        ov.get("stripe_version")
        or _env_with_rail("PAYRAIL_STRIPE_VERSION", rail_id)
        or confirm_form.get("_stripe_version")
        or _DEFAULT_STRIPE_VERSION
    ).strip()
    if stripe_ver:
        confirm_form["_stripe_version"] = stripe_ver


def extract_redirect_candidate(payload: Any, spec: Any = None) -> str:
    """Extract a payment redirect URL for any rail spec from an OAICS/custom response."""
    try:
        text = json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload
    except Exception:
        text = str(payload or "")
    if spec is not None and getattr(spec, "url_patterns", None):
        for pat in spec.url_patterns:
            m = pat.search(text) if isinstance(pat, re.Pattern) else re.search(pat, text, re.I)
            if m:
                return m.group(0)
    match = _PM_REDIRECT_RE.search(text) or _STRIPE_HOOKS_REDIRECT_RE.search(text)
    if match:
        return match.group(0)
    for m in _GENERIC_URL_RE.finditer(text):
        u = m.group(0)
        if not u.startswith("https://chatgpt.com/"):
            return u
    return ""


def extract_gopay_redirect(payload: Any) -> str:
    """Backwards-compatible alias for extract_redirect_candidate."""
    return extract_redirect_candidate(payload, None)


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
