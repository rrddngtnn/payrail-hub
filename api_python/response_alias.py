"""Additive response alias helpers for extraction results.

Adds schema-compatible alias keys to an extraction result dict without
removing or mutating any existing keys. Rail-agnostic: inspects fields in
the result and uses host/scheme detection for provider-specific aliases.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

_UPI_NEXT_ACTION_KEYS = (
    "upi_handle_redirect_or_display_qr_code",
    "display_upi_qr_code",
)


def _clean_str(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip()


def _set_if_missing(target: dict[str, Any], key: str, value: Any) -> None:
    if key in target or value is None:
        return
    if isinstance(value, str) and not value.strip():
        return
    target[key] = value


def _url_parts(url: str) -> tuple[str, str, str]:
    if not url:
        return "", "", ""
    try:
        parsed = urlparse(url)
        return (
            (parsed.scheme or "").lower(),
            (parsed.hostname or "").lower(),
            (parsed.path or "").lower(),
        )
    except Exception:
        return "", "", ""


def _is_midtrans_host(host: str) -> bool:
    return host == "midtrans.com" or host.endswith(".midtrans.com")


def _is_upi_hosted_url(url: str) -> bool:
    scheme, host, path = _url_parts(url)
    return scheme in ("http", "https") and host == "payments.stripe.com" and "/upi/" in path


def _find_next_action(result: dict[str, Any]) -> dict[str, Any] | None:
    na = result.get("next_action")
    if isinstance(na, dict):
        return na
    for container_key in ("payment_intent", "setup_intent", "intent"):
        sub = result.get(container_key)
        if isinstance(sub, dict) and isinstance(sub.get("next_action"), dict):
            return sub["next_action"]
    return None


def _extract_next_action_type(next_action: dict[str, Any] | None) -> str:
    if not isinstance(next_action, dict):
        return ""
    explicit = _clean_str(next_action.get("type"))
    if explicit:
        return explicit
    for key in (*_UPI_NEXT_ACTION_KEYS, "redirect_to_url"):
        if isinstance(next_action.get(key), dict):
            return key
    return ""


def _extract_qr_fields(
    result: dict[str, Any],
    next_action: dict[str, Any] | None,
    *,
    action_keys: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Return (qr_data, qr_image_url) from nested next_action or top-level keys."""
    qr_data = ""
    qr_image = ""

    def _consume_qr_dict(qr_obj: Any) -> None:
        nonlocal qr_data, qr_image
        if not isinstance(qr_obj, dict):
            return
        if not qr_data:
            qr_data = _clean_str(qr_obj.get("data"))
        if not qr_image:
            for field in ("image_url_png", "image_url_svg", "image_url"):
                cand = _clean_str(qr_obj.get(field))
                if cand:
                    qr_image = cand
                    break

    if isinstance(next_action, dict):
        keys_to_check = action_keys or tuple(
            k for k, v in next_action.items() if k != "type" and isinstance(v, dict)
        )
        for key in keys_to_check:
            sub = next_action.get(key)
            if isinstance(sub, dict):
                _consume_qr_dict(sub.get("qr_code"))

    _consume_qr_dict(result.get("qr_code"))

    if not qr_data:
        qr_data = _clean_str(result.get("qr_data"))
    if not qr_image:
        for field in ("qr_image_url", "qr_image_url_png", "qr_image_url_svg"):
            cand = _clean_str(result.get(field))
            if cand:
                qr_image = cand
                break

    return qr_data, qr_image


def apply_extract_aliases(
    result: dict[str, Any],
    rail_id: str = "",
    *,
    spec: Any = None,
) -> dict[str, Any]:
    """Return a shallow copy of ``result`` with additive schema-compatible aliases.

    Existing keys (including ``long_url`` and any pre-populated alias keys) are
    preserved intact and ``result`` is never mutated in place.
    """
    if not isinstance(result, dict):
        return result

    out: dict[str, Any] = dict(result)

    eff_rail = (
        _clean_str(rail_id).lower()
        or _clean_str(getattr(spec, "rail_id", "")).lower()
        or _clean_str(result.get("rail_id")).lower()
    )
    eff_pmt = _clean_str(getattr(spec, "payment_method_type", "")).lower()

    long_url = _clean_str(result.get("long_url"))
    scheme, host, _ = _url_parts(long_url)
    is_midtrans = _is_midtrans_host(host)
    is_gopay = eff_rail == "gopay" or eff_pmt == "gopay"

    # Amount alias (preserves 0)
    if "amount" in result and result["amount"] is not None:
        raw_amount = result["amount"]
        if not (isinstance(raw_amount, str) and not raw_amount.strip()):
            _set_if_missing(out, "amount_total", raw_amount)

    # Promo flag alias (only when present in result)
    if "promo_applied" not in out:
        if "coupon_applied" in result and result["coupon_applied"] is not None:
            out["promo_applied"] = result["coupon_applied"]
        elif isinstance(result.get("promo"), dict) and result["promo"].get("applied") is not None:
            out["promo_applied"] = result["promo"]["applied"]

    # Rail-agnostic next_action_type
    next_action = _find_next_action(result)
    next_action_type = _extract_next_action_type(next_action)
    if next_action_type:
        _set_if_missing(out, "next_action_type", next_action_type)

    # GoPay / Midtrans aliases
    if long_url and (is_gopay or is_midtrans):
        _set_if_missing(out, "gopay_redirect_url", long_url)
        if is_midtrans:
            _set_if_missing(out, "midtrans_snap_url", long_url)

    if is_gopay or is_midtrans:
        gp_qr_data, gp_qr_image = _extract_qr_fields(result, next_action)
        _set_if_missing(out, "gopay_qr_data", gp_qr_data)
        _set_if_missing(out, "gopay_qr_image_url", gp_qr_image)

    # UPI aliases
    upi_action: dict[str, Any] | None = None
    if isinstance(next_action, dict):
        for key in _UPI_NEXT_ACTION_KEYS:
            candidate = next_action.get(key)
            if isinstance(candidate, dict):
                upi_action = candidate
                break

    raw_qr_data = _clean_str(result.get("qr_data"))
    is_upi_url = scheme == "upi" or _is_upi_hosted_url(long_url)
    is_upi = (
        eff_rail == "upi"
        or eff_pmt == "upi"
        or is_upi_url
        or upi_action is not None
        or "upi" in next_action_type.lower()
        or raw_qr_data.lower().startswith("upi://")
    )

    if is_upi:
        upi_hosted = ""
        if upi_action is not None:
            upi_hosted = _clean_str(upi_action.get("hosted_instructions_url"))
        if not upi_hosted:
            upi_hosted = (
                _clean_str(result.get("hosted_instructions_url"))
                or _clean_str(result.get("hosted_url"))
            )
        if not upi_hosted and _is_upi_hosted_url(long_url):
            upi_hosted = long_url
        _set_if_missing(out, "upi_hosted_url", upi_hosted)

        upi_qr_data, upi_qr_image = _extract_qr_fields(
            result,
            next_action,
            action_keys=_UPI_NEXT_ACTION_KEYS,
        )
        if not upi_qr_data and scheme == "upi":
            upi_qr_data = long_url
        _set_if_missing(out, "upi_qr_data", upi_qr_data)
        _set_if_missing(out, "upi_qr_image_url", upi_qr_image)

        upi_redirect = long_url
        if not upi_redirect and isinstance(next_action, dict):
            redir_obj = next_action.get("redirect_to_url")
            if isinstance(redir_obj, dict):
                upi_redirect = _clean_str(redir_obj.get("url"))
        if not upi_redirect:
            upi_redirect = upi_hosted or upi_qr_data
        _set_if_missing(out, "upi_redirect_url", upi_redirect)

    return out
