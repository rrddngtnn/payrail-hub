"""Fail-fast Stripe poll inspection and PaymentIntent/SetupIntent redirect fallback.

Universal, rail-agnostic helpers for analyzing Stripe ``payment_pages`` and
``payment_intents`` / ``setup_intents`` payloads:

- ``StripePollFailure``: structured fail-fast exception when a submission attempt
  reaches a terminal failure state (e.g. ``failed``, ``declined``, ``canceled``).
- ``inspect_poll_payload``: inspects a Stripe poll response and returns a
  ``StripePollFailure`` (or ``None`` if polling may continue).
- ``extract_intent_id``: extracts ``(kind, intent_id)`` from a ``payment_pages``
  or intent payload.
- ``build_intent_url``: constructs the Stripe ``/v1/payment_intents/{id}`` or
  ``/v1/setup_intents/{id}`` lookup URL.
- ``extract_intent_redirect``: walks ``next_action`` fields and falls back to
  case-insensitive payment redirect URL matching across any rail.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlencode

FAILED_SUBMISSION_STATES = frozenset({"failed", "declined", "canceled", "cancelled"})

_STATE_TO_REASON: dict[str, str] = {
    "failed": "payment_attempt_failed",
    "declined": "payment_attempt_declined",
    "canceled": "payment_attempt_canceled",
    "cancelled": "payment_attempt_canceled",
}

_SKIP_URL_KEYS = frozenset(
    {
        "return_url",
        "cancel_url",
        "success_url",
        "callback_url",
        "webhook_url",
        "doc_url",
        "request_log_url",
        "terms_of_service_url",
        "privacy_policy_url",
    }
)

_STRIPE_REDIRECT_RE = re.compile(
    r"https?://(?:pm-redirects\.stripe\.com/authorize|hooks\.stripe\.com/redirect)/[^\s\"'<>\\]+",
    re.I,
)

_PSP_REDIRECT_RE = re.compile(
    r"https?://(?:"
    r"(?:app|api|simulator)\.(?:sandbox\.)?midtrans\.com|"
    r"(?:pay|checkout|api)\.[a-z0-9.-]*razorpay\.com|"
    r"[a-z0-9.-]*\.payu\.in|"
    r"pay\.ideal\.nl|"
    r"[a-z0-9.-]*\.adyen\.com|"
    r"(?:test-)?payment\.momo\.vn|m\.momo\.vn|"
    r"[a-z0-9.-]*\.gcash\.com|"
    r"[a-z0-9.-]*\.kakaopay\.com|"
    r"(?:www\.)?paypal\.com|"
    r"payments\.stripe\.com|"
    r"checkout\.stripe\.com/c/pay"
    r")/[^\s\"'<>\\]+",
    re.I,
)

_PAYMENT_SCHEME_RE = re.compile(
    r"\b(?:upi|gojek|gopay|momo|gcash|kakaotalk|paytmmp|phonepe|tez|duitnow|promptpay)://[^\s\"'<>\\]+",
    re.I,
)

_GENERIC_PAYMENT_URL_RE = re.compile(
    r"https?://[^\s\"'<>\\]+/(?:pay|payment|payments|checkout|authorize|redirect|redirection|v\d+/redirect|qr|voucher|instructions)(?:[/?#][^\s\"'<>\\]*)?",
    re.I,
)

_NON_REDIRECT_URL_RE = re.compile(
    r"^https?://(?:api\.stripe\.com/v1/|chatgpt\.com/checkout/(?:success|cancel)|chat\.openai\.com/checkout/(?:success|cancel))",
    re.I,
)

_ANY_URI_RE = re.compile(r"^[a-z][a-z0-9+.-]*://\S+$", re.I)


class StripePollFailure(RuntimeError):
    """Raised (or returned by ``inspect_poll_payload``) on terminal Stripe failure."""

    def __init__(
        self,
        message: str = "",
        *,
        stage: str = "stripe_poll",
        reason_code: str = "payment_attempt_failed",
        detail: str = "",
        payment_error: dict[str, Any] | None = None,
    ) -> None:
        self.stage = str(stage or "stripe_poll")
        self.reason_code = str(reason_code or "payment_attempt_failed")
        self.detail = str(detail or message or "")
        self.payment_error: dict[str, Any] = (
            dict(payment_error) if isinstance(payment_error, dict) else {}
        )
        super().__init__(message or self.detail or f"{self.stage}: {self.reason_code}")


def _clean_url_candidate(raw: str) -> str:
    return str(raw or "").strip().rstrip(".,;)]}")


def _extract_nested_payment_error(
    payload: dict[str, Any],
    submission_attempt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect and normalize ``payment_error`` fields from Stripe poll responses."""
    candidates: list[dict[str, Any]] = []

    def _add(obj: Any) -> None:
        if isinstance(obj, dict) and obj:
            candidates.append(obj)
            for sub_key in ("error", "payment_error", "last_payment_error", "last_setup_error"):
                sub = obj.get(sub_key)
                if isinstance(sub, dict) and sub:
                    candidates.append(sub)
            for intent_key, err_key in (
                ("payment_intent", "last_payment_error"),
                ("setup_intent", "last_setup_error"),
            ):
                intent = obj.get(intent_key)
                if isinstance(intent, dict):
                    sub = intent.get(err_key)
                    if isinstance(sub, dict) and sub:
                        candidates.append(sub)

    if isinstance(submission_attempt, dict):
        _add(submission_attempt.get("payment_error"))
        _add(submission_attempt.get("error"))
    _add(payload.get("payment_error"))
    _add(payload.get("error"))
    for intent_key, err_key in (
        ("payment_intent", "last_payment_error"),
        ("setup_intent", "last_setup_error"),
    ):
        intent = payload.get(intent_key)
        if isinstance(intent, dict):
            _add(intent.get(err_key))

    if not candidates:
        return {}

    merged: dict[str, Any] = dict(candidates[0])
    for field in ("code", "decline_code", "message", "type", "doc_url", "param"):
        if not merged.get(field):
            for cand in candidates:
                val = cand.get(field)
                if isinstance(val, str) and val.strip():
                    merged[field] = val.strip()
                    break
    return merged


def _format_failure_detail(state: str, payment_error: dict[str, Any]) -> str:
    parts: list[str] = []
    if state:
        parts.append(f"state={state}")
    for key in ("code", "decline_code", "message"):
        val = str(payment_error.get(key) or "").strip()
        if val:
            parts.append(f"{key}={val}")
    return "; ".join(parts) if parts else "stripe payment attempt failed"


def inspect_poll_payload(payload: Any) -> StripePollFailure | None:
    """Return ``StripePollFailure`` when a Stripe poll payload is terminally failed.

    Returns ``None`` when the payload is non-terminal (e.g. ``processing``,
    ``requires_action``, ``requires_approval``, ``succeeded``) or not a dict.
    """
    if not isinstance(payload, dict):
        return None

    submission = payload.get("submission_attempt")
    if isinstance(submission, dict):
        sub_state = str(submission.get("state") or "").strip().lower()
        if sub_state in FAILED_SUBMISSION_STATES:
            payment_error = _extract_nested_payment_error(payload, submission)
            reason_code = _STATE_TO_REASON.get(sub_state, "payment_attempt_failed")
            detail = _format_failure_detail(sub_state, payment_error)
            return StripePollFailure(
                f"stripe poll {reason_code}: {detail}",
                stage="stripe_poll",
                reason_code=reason_code,
                detail=detail,
                payment_error=payment_error,
            )

    top_state = str(payload.get("state") or "").strip().lower()
    if top_state in FAILED_SUBMISSION_STATES:
        payment_error = _extract_nested_payment_error(payload)
        reason_code = _STATE_TO_REASON.get(top_state, "payment_attempt_failed")
        detail = _format_failure_detail(top_state, payment_error)
        return StripePollFailure(
            f"stripe poll {reason_code}: {detail}",
            stage="stripe_poll",
            reason_code=reason_code,
            detail=detail,
            payment_error=payment_error,
        )

    top_status = str(payload.get("status") or "").strip().lower()
    if top_status == "expired":
        payment_error = _extract_nested_payment_error(payload)
        detail = _format_failure_detail("expired", payment_error)
        return StripePollFailure(
            f"stripe poll session_expired: {detail}",
            stage="stripe_poll",
            reason_code="session_expired",
            detail=detail,
            payment_error=payment_error,
        )

    if isinstance(payload.get("error"), dict) and not payload.get("id") and not submission:
        payment_error = _extract_nested_payment_error(payload)
        detail = _format_failure_detail("error", payment_error)
        return StripePollFailure(
            f"stripe poll stripe_api_error: {detail}",
            stage="stripe_poll",
            reason_code="stripe_api_error",
            detail=detail,
            payment_error=payment_error,
        )

    return None


def _intent_from_value(kind: str, value: Any) -> tuple[str, str]:
    if isinstance(value, dict):
        iid = str(value.get("id") or "").strip()
        if iid:
            return (kind, iid)
    elif isinstance(value, str):
        iid = value.strip()
        if iid:
            return (kind, iid)
    return ("", "")


def extract_intent_id(payload: Any) -> tuple[str, str]:
    """Locate ``(kind, intent_id)`` from a Stripe ``payment_pages`` or intent payload.

    Returns ``("payment_intent", "pi_...")``, ``("setup_intent", "seti_...")``,
    or ``("", "")`` if none is present.
    """
    if not isinstance(payload, dict):
        return ("", "")

    for kind in ("payment_intent", "setup_intent"):
        found = _intent_from_value(kind, payload.get(kind))
        if found[1]:
            return found

    for key, kind in (("payment_intent_id", "payment_intent"), ("setup_intent_id", "setup_intent")):
        iid = str(payload.get(key) or "").strip()
        if iid:
            return (kind, iid)

    obj_type = str(payload.get("object") or "").strip().lower()
    top_id = str(payload.get("id") or "").strip()
    if obj_type == "payment_intent" and top_id:
        return ("payment_intent", top_id)
    if obj_type == "setup_intent" and top_id:
        return ("setup_intent", top_id)
    if top_id.startswith("pi_"):
        return ("payment_intent", top_id)
    if top_id.startswith("seti_"):
        return ("setup_intent", top_id)

    for key, value in payload.items():
        if key in ("payment_intent", "setup_intent"):
            continue
        if isinstance(value, dict):
            found = extract_intent_id(value)
            if found[1]:
                return found
        elif isinstance(value, list):
            for item in value:
                found = extract_intent_id(item)
                if found[1]:
                    return found

    return ("", "")


def extract_intent_client_secret(payload: Any) -> str:
    """Locate ``client_secret`` on a ``payment_intent`` or ``setup_intent`` payload."""
    if not isinstance(payload, dict):
        return ""
    for kind in ("payment_intent", "setup_intent"):
        obj = payload.get(kind)
        if isinstance(obj, dict):
            secret = str(obj.get("client_secret") or "").strip()
            if secret:
                return secret
    secret = str(payload.get("client_secret") or "").strip()
    if secret:
        return secret
    for value in payload.values():
        if isinstance(value, dict):
            found = extract_intent_client_secret(value)
            if found:
                return found
    return ""


def build_intent_url(
    kind: str,
    intent_id: str,
    pk: str,
    client_secret: str = "",
    *,
    payload: Any = None,
) -> str:
    """Build the Stripe API intent lookup URL for PaymentIntent or SetupIntent."""
    iid = str(intent_id or "").strip()
    key = str(pk or "").strip()
    secret = str(client_secret or "").strip()
    if not secret and payload is not None:
        secret = extract_intent_client_secret(payload)
    norm_kind = str(kind or "").strip().lower()

    if not iid:
        raise ValueError("intent_id is required")
    if not key:
        raise ValueError("pk is required")

    if not norm_kind:
        if iid.startswith("pi_"):
            norm_kind = "payment_intent"
        elif iid.startswith("seti_"):
            norm_kind = "setup_intent"

    if norm_kind in ("payment_intent", "payment_intents", "pi"):
        endpoint = "payment_intents"
    elif norm_kind in ("setup_intent", "setup_intents", "seti"):
        endpoint = "setup_intents"
    else:
        raise ValueError(f"unsupported intent kind: {kind!r}")

    params: list[tuple[str, str]] = [("key", key)]
    if secret:
        params.append(("client_secret", secret))
    return f"https://api.stripe.com/v1/{endpoint}/{quote(iid, safe='')}?{urlencode(params)}"


def _is_usable_redirect(url: str) -> bool:
    cand = _clean_url_candidate(url)
    if not cand or _NON_REDIRECT_URL_RE.match(cand):
        return False
    return bool(_ANY_URI_RE.match(cand))


def _match_payment_url_in_text(text: str) -> str:
    if not text:
        return ""
    for regex in (_STRIPE_REDIRECT_RE, _PSP_REDIRECT_RE, _PAYMENT_SCHEME_RE, _GENERIC_PAYMENT_URL_RE):
        for match in regex.finditer(text):
            cand = _clean_url_candidate(match.group(0))
            if cand and not _NON_REDIRECT_URL_RE.match(cand):
                return cand
    return ""


def _extract_from_next_action(next_action: dict[str, Any]) -> str:
    redirect_to_url = next_action.get("redirect_to_url")
    if isinstance(redirect_to_url, dict):
        url = _clean_url_candidate(str(redirect_to_url.get("url") or ""))
        if _is_usable_redirect(url):
            return url

    for upi_key in ("upi_handle_redirect_or_display_qr_code", "display_upi_qr_code"):
        upi_action = next_action.get(upi_key)
        if isinstance(upi_action, dict):
            hosted = _clean_url_candidate(str(upi_action.get("hosted_instructions_url") or ""))
            if _is_usable_redirect(hosted):
                return hosted
            qr_code = upi_action.get("qr_code")
            if isinstance(qr_code, dict):
                for qfield in ("data", "image_url_png", "image_url_svg"):
                    qr_val = _clean_url_candidate(str(qr_code.get(qfield) or ""))
                    if _is_usable_redirect(qr_val):
                        return qr_val

    for key, sub in next_action.items():
        if key in _SKIP_URL_KEYS or key in (
            "type",
            "redirect_to_url",
            "upi_handle_redirect_or_display_qr_code",
            "display_upi_qr_code",
        ):
            continue
        if isinstance(sub, dict):
            for field in (
                "hosted_instructions_url",
                "hosted_voucher_url",
                "redirect_url",
                "mobile_app_redirect_url",
                "native_url",
                "stripe_js",
                "url",
            ):
                cand = _clean_url_candidate(str(sub.get(field) or ""))
                if _is_usable_redirect(cand):
                    return cand
            qr_code = sub.get("qr_code")
            if isinstance(qr_code, dict):
                for qfield in ("data", "image_url_png", "image_url_svg"):
                    qcand = _clean_url_candidate(str(qr_code.get(qfield) or ""))
                    if _is_usable_redirect(qcand):
                        return qcand
        elif isinstance(sub, str):
            found = _match_payment_url_in_text(sub)
            if found:
                return found

    return ""


def _walk_structured_redirect(value: Any) -> str:
    if isinstance(value, dict):
        next_action = value.get("next_action")
        if isinstance(next_action, dict):
            found = _extract_from_next_action(next_action)
            if found:
                return found

        for field in ("hosted_instructions_url", "hosted_voucher_url"):
            cand = _clean_url_candidate(str(value.get(field) or ""))
            if _is_usable_redirect(cand):
                return cand

        for key, item in value.items():
            if key in _SKIP_URL_KEYS:
                continue
            if isinstance(item, (dict, list)):
                found = _walk_structured_redirect(item)
                if found:
                    return found
    elif isinstance(value, list):
        for item in value:
            found = _walk_structured_redirect(item)
            if found:
                return found
    return ""


def _walk_regex_redirect(value: Any) -> str:
    if isinstance(value, str):
        return _match_payment_url_in_text(value)
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _SKIP_URL_KEYS:
                continue
            found = _walk_regex_redirect(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _walk_regex_redirect(item)
            if found:
                return found
    return ""


def extract_intent_redirect(payload: Any) -> str:
    """Extract a payment redirect or QR/instructions URL from a Stripe intent payload.

    Walks ``next_action`` structures first (``redirect_to_url.url``,
    ``upi_handle_redirect_or_display_qr_code``, ``hosted_instructions_url``,
    ``qr_code.data``, and other rail action objects), then falls back to
    case-insensitive matching for Stripe/PSP/generic payment redirect URLs.
    """
    if isinstance(payload, str):
        return _match_payment_url_in_text(payload)
    if not isinstance(payload, (dict, list)):
        return ""
    found = _walk_structured_redirect(payload)
    if found:
        return found
    return _walk_regex_redirect(payload)
