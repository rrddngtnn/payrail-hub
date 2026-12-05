"""Protocol account provisioning for PayRail Hub.

Creates a ChatGPT account over HTTP (no browser rendering), waits for the email
OTP from a manual value, an HTTP hook, or an IMAP mailbox, then captures the
resulting ``accessToken`` via the next-auth callback. Intended to be chained
straight into the existing precheck/extraction engine.
"""
from __future__ import annotations

import html as html_lib
import imaplib
import json
import random
import re
import string
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

try:  # package import
    from . import config as app_config
    from .mail_providers import MailboxHandle, NormalizedMessage, get_adapter
    from .node_forwarder import NodeForwarder
    from .session_auth import SESSION_COOKIE_NAMES, _reassemble_chunked_session_cookies
except ImportError:  # flat import
    import config as app_config  # type: ignore[no-redef]
    from mail_providers import MailboxHandle, NormalizedMessage, get_adapter
    from node_forwarder import NodeForwarder
    from session_auth import SESSION_COOKIE_NAMES, _reassemble_chunked_session_cookies

AUTH_ORIGIN = "https://auth.openai.com"
CHATGPT_ORIGIN = "https://chatgpt.com"
CALLBACK_URL = f"{CHATGPT_ORIGIN}/api/auth/callback/openai"
CLIENT_ID = "app_X8zY6vW2pQ9tR3dE7nK1jL5gH"
SCOPE = "openid email profile offline_access model.request model.read organization.read organization.write"

_OTP_RE = re.compile(r"(?<!#)\b(\d{6})\b")
_LABELED_OTP_RE = re.compile(
    r"(?:verification\s+code|verify\s+code|one[- ]time\s+(?:code|passcode|password)|"
    r"security\s+code|chatgpt\s+code|openai\s+code|login\s+code|sign[- ]?in\s+code|"
    r"passcode|otp|your\s+code|code)"
    r"(?:\s+is)?[\s:=#\-]*(\d{6})\b",
    re.I,
)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.I | re.S)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CHROME_MAJOR_RE = re.compile(r"Chrome/(\d+)")
_NAV_ID_RE = re.compile(r'(?:documentNavigationId|navigationId)["\']?\s*[:=]\s*["\']([A-Za-z0-9._-]{4,128})["\']', re.I)
_SAFE_NAV_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_IGNORED_CODE_KEYS = frozenset({
    "id", "uid", "uuid", "message_id", "messageid", "message-id", "msgid",
    "status", "status_code", "timestamp", "created_at", "updated_at",
    "received_at", "receiveddatetime", "port", "count", "total", "code_id",
    "email", "address", "from", "to", "sender", "recipient", "recipients",
    "torecipients", "from_address", "to_address", "sender_email",
    "recipient_email", "mail_from", "delivered_to",
})
_CODE_KEYS = (
    "verification_code", "verificationcode", "verify_code", "verifycode", "mail_code",
    "mailcode", "otp", "one_time_code", "onetimecode", "code",
)
_TEXT_KEYS = (
    "bodypreview", "text_content", "html_content", "content", "text", "html", "raw", "body", "message", "subject",
)
_MESSAGE_ID_KEYS = frozenset({"message_id", "messageid", "message-id", "msgid", "id", "uid"})
_SENDER_KEYS = frozenset({"from", "sender", "from_address", "sender_email", "mail_from"})
_RECIPIENT_KEYS = frozenset({
    "to", "recipient", "recipients", "torecipients", "to_address", "recipient_email", "email", "delivered_to",
})
_COOKIE_DOMAINS = ("chatgpt.com", ".openai.com")
_OAI_SC_COOKIE_DOMAINS = ("auth.openai.com", ".auth.openai.com")
_CHATGPT_TARGET_PATH_PREFIXES = ("/api/auth/", "/backend-api/", "/public-api/")
_REGION_LOCALES = {
    "IN": ("en-IN,en;q=0.9,hi;q=0.8", "en-IN"),
    "VN": ("vi-VN,vi;q=0.9,en;q=0.8", "vi-VN"),
    "NL": ("en-NL,nl;q=0.9,en;q=0.8", "en-NL"),
    "BR": ("pt-BR,pt;q=0.9,en;q=0.8", "pt-BR"),
    "ID": ("en-ID,id;q=0.9,en;q=0.8", "en-ID"),
    "PH": ("en-PH,en;q=0.9", "en-PH"),
    "TH": ("th-TH,th;q=0.9,en;q=0.8", "th-TH"),
    "US": ("en-US,en;q=0.9", "en-US"),
    "GB": ("en-GB,en;q=0.9", "en-GB"),
    "DE": ("de-DE,de;q=0.9,en;q=0.8", "de-DE"),
    "FR": ("fr-FR,fr;q=0.9,en;q=0.8", "fr-FR"),
    "JP": ("ja-JP,ja;q=0.9,en;q=0.8", "ja-JP"),
    "KR": ("ko-KR,ko;q=0.9,en;q=0.8", "ko-KR"),
}
_SESSION_POLL_ROUNDS = 15
_SESSION_POLL_DELAY_SEC = 2.0
_AUTH_CONTINUE_MAX_HOPS = 10
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_FIRST_NAMES = ("Aarav", "Dewi", "Lars", "Maya", "Rizky", "Sanne", "Arjun", "Linh", "Noah", "Priya")
_LAST_NAMES = ("Sharma", "Santoso", "Jansen", "Nguyen", "Patel", "Wijaya", "Visser", "Kumar", "Hartono", "Silva")


@dataclass(frozen=True)
class MailConfig:
    mode: str = "manual"          # manual | api | imap
    otp: str = ""
    api_url: str = ""
    api_method: str = "POST"
    api_key: str = ""
    api_provider: str = "generic"
    api_query_params: dict[str, str] = field(default_factory=dict)
    api_keyword: str = ""
    api_wait_ms: int = 0
    excluded_otps: tuple[str, ...] = ()
    seen_message_ids: tuple[str, ...] = ()
    baseline_code: str = ""
    sender_contains: str = ""
    recipient_contains: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_mailbox: str = "INBOX"
    timeout: float = 90.0
    provider_options: dict[str, Any] = field(default_factory=dict)
    providers: tuple[str, ...] = ()
    provider_options_by_provider: dict[str, dict[str, Any]] = field(default_factory=dict)
    resend_path: str = ""
    resend_method: str = "POST"
    resend_body_template: dict[str, Any] | str | None = None


@dataclass(frozen=True)
class RegistrationConfig:
    email: str = ""
    password: str = ""
    proxy: str = ""
    region: str = "ID"
    mail: MailConfig = field(default_factory=MailConfig)
    name: str = ""
    birthdate: str = "1994-05-20"
    otp_validate_flow: str = "authorize_continue"
    document_navigation_id: str = ""
    cookie_stable_id: str = ""
    cookie_obi: str = ""
    cookie_rg_context: str = ""
    cookie_iss_context: str = ""
    cf_clearance: str = ""
    cf_bm: str = ""
    cfuvid: str = ""
    cflb: str = ""


def _gen_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*.-"
    chars = [
        random.choice(string.ascii_lowercase),
        random.choice(string.ascii_uppercase),
        random.choice(string.digits),
        random.choice("!@#$%^&*.-"),
    ]
    chars += [random.choice(alphabet) for _ in range(max(0, length - 4))]
    random.shuffle(chars)
    return "".join(chars)


def _random_profile() -> tuple[str, str]:
    return (f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}", "1994-05-20")


def _b64url_no_pad(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _pkce() -> tuple[str, str]:
    verifier = _b64url_no_pad(uuid.uuid4().bytes + uuid.uuid4().bytes)
    import hashlib

    challenge = _b64url_no_pad(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def _code_allowed(value: str, *, excluded: tuple[str, ...] = (), baseline: str = "") -> str:
    code = str(value or "").strip()
    if not code or code == str(baseline or "").strip():
        return ""
    if code in {str(x).strip() for x in (excluded or ())}:
        return ""
    return code


def _extract_address_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        parts: list[str] = []
        for sub in value.values():
            text = _extract_address_text(sub)
            if text:
                parts.append(text)
        return " ".join(parts)
    if isinstance(value, (list, tuple)):
        parts = [_extract_address_text(item) for item in value]
        return " ".join(p for p in parts if p)
    return ""


def _dict_rejected_by_filters(
    obj: dict[str, Any],
    *,
    seen_ids: set[str],
    sender_contains: str,
    recipient_contains: str,
) -> bool:
    lower_items = {str(k).strip().lower(): v for k, v in obj.items()}
    if seen_ids:
        for key in _MESSAGE_ID_KEYS:
            val = lower_items.get(key)
            if isinstance(val, (str, int)) and not isinstance(val, bool):
                norm = str(val).strip().lower()
                if norm and (norm in seen_ids or norm.strip("<>") in seen_ids):
                    return True
    if sender_contains:
        sender_vals = [_extract_address_text(lower_items[k]) for k in _SENDER_KEYS if k in lower_items]
        sender_vals = [s for s in sender_vals if s]
        if sender_vals and not any(sender_contains in s.lower() for s in sender_vals):
            return True
    if recipient_contains:
        recip_vals = [_extract_address_text(lower_items[k]) for k in _RECIPIENT_KEYS if k in lower_items]
        recip_vals = [r for r in recip_vals if r]
        if recip_vals and not any(recipient_contains in r.lower() for r in recip_vals):
            return True
    return False


def _strip_html_for_otp(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    if "<" in raw:
        raw = _SCRIPT_STYLE_RE.sub(" ", raw)
        raw = _HTML_COMMENT_RE.sub(" ", raw)
        raw = _HTML_TAG_RE.sub(" ", raw)
    return html_lib.unescape(raw)


def _extract_labeled_code(
    text: str,
    *,
    excluded: tuple[str, ...] = (),
    baseline: str = "",
) -> str:
    cleaned = _strip_html_for_otp(text)
    if not cleaned:
        return ""
    for match in _LABELED_OTP_RE.finditer(cleaned):
        allowed = _code_allowed(match.group(1), excluded=excluded, baseline=baseline)
        if allowed:
            return allowed
    return ""


def _extract_unlabeled_code(
    text: str,
    *,
    excluded: tuple[str, ...] = (),
    baseline: str = "",
) -> str:
    cleaned = _strip_html_for_otp(text)
    if not cleaned:
        return ""
    for match in _OTP_RE.finditer(cleaned):
        allowed = _code_allowed(match.group(1), excluded=excluded, baseline=baseline)
        if allowed:
            return allowed
    return ""


def _extract_code_from_text(
    text: str,
    *,
    excluded: tuple[str, ...] = (),
    baseline: str = "",
) -> str:
    return (
        _extract_labeled_code(text, excluded=excluded, baseline=baseline)
        or _extract_unlabeled_code(text, excluded=excluded, baseline=baseline)
    )


def _extract_imap_message_code(
    *,
    subject: str,
    body_text: str,
    excluded: tuple[str, ...] = (),
    baseline: str = "",
) -> str:
    return (
        _extract_labeled_code(body_text, excluded=excluded, baseline=baseline)
        or _extract_labeled_code(subject, excluded=excluded, baseline=baseline)
        or _extract_unlabeled_code(body_text, excluded=excluded, baseline=baseline)
        or _extract_unlabeled_code(subject, excluded=excluded, baseline=baseline)
    )


def _message_timestamp(date_header: str) -> float | None:
    raw = str(date_header or "").strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _find_code(
    value: Any,
    *,
    excluded: tuple[str, ...] = (),
    baseline: str = "",
    seen_message_ids: tuple[str, ...] = (),
    sender_contains: str = "",
    recipient_contains: str = "",
    _ignore_keys: bool = True,
) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        if 100000 <= value <= 999999:
            return _code_allowed(str(value), excluded=excluded, baseline=baseline)
        return ""
    if isinstance(value, str):
        return _extract_code_from_text(value, excluded=excluded, baseline=baseline)
    seen_ids = {str(x).strip().lower().strip("<>") for x in (seen_message_ids or ()) if str(x).strip()}
    sender_needle = str(sender_contains or "").strip().lower()
    recipient_needle = str(recipient_contains or "").strip().lower()
    if isinstance(value, dict):
        if _dict_rejected_by_filters(
            value,
            seen_ids=seen_ids,
            sender_contains=sender_needle,
            recipient_contains=recipient_needle,
        ):
            return ""
        by_lower: dict[str, list[Any]] = {}
        for key, item in value.items():
            by_lower.setdefault(str(key).strip().lower(), []).append(item)

        kwargs = {
            "excluded": excluded,
            "baseline": baseline,
            "seen_message_ids": seen_message_ids,
            "sender_contains": sender_contains,
            "recipient_contains": recipient_contains,
            "_ignore_keys": _ignore_keys,
        }
        visited: set[str] = set()
        for tier in (_CODE_KEYS, _TEXT_KEYS):
            for key_name in tier:
                if key_name in by_lower:
                    visited.add(key_name)
                    for item in by_lower[key_name]:
                        found = _find_code(item, **kwargs)
                        if found:
                            return found
        for key, item in value.items():
            lower_key = str(key).strip().lower()
            if lower_key in visited:
                continue
            if _ignore_keys and lower_key in _IGNORED_CODE_KEYS:
                continue
            found = _find_code(item, **kwargs)
            if found:
                return found
        return ""
    if isinstance(value, (list, tuple)):
        for item in value:
            found = _find_code(
                item,
                excluded=excluded,
                baseline=baseline,
                seen_message_ids=seen_message_ids,
                sender_contains=sender_contains,
                recipient_contains=recipient_contains,
                _ignore_keys=_ignore_keys,
            )
            if found:
                return found
    return ""


def fetch_otp_imap(config: MailConfig, email: str, *, since_ts: float) -> str:
    if not config.imap_host or not config.imap_user:
        return ""
    conn = imaplib.IMAP4_SSL(config.imap_host, int(config.imap_port or 993), timeout=15)
    try:
        conn.login(config.imap_user, config.imap_password)
        conn.select(config.imap_mailbox or "INBOX")
        criteria = f'(UNSEEN SINCE "{time.strftime("%d-%b-%Y", time.localtime(since_ts - 60))}")'
        use_uid = False
        typ, data = "", []
        if hasattr(conn, "uid"):
            for search_criteria in (criteria, "ALL"):
                try:
                    typ, data = conn.uid("SEARCH", None, search_criteria)
                    if typ == "OK" and data and data[0]:
                        use_uid = True
                        break
                except Exception:
                    typ, data = "", []
        if not use_uid:
            typ, data = conn.search(None, criteria)
            if typ != "OK" or not data or not data[0]:
                typ, data = conn.search(None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return ""
        seen_ids = {str(x).strip().lower().strip("<>") for x in (config.seen_message_ids or ()) if str(x).strip()}
        ids = (data[0] or b"").split()[-20:]
        for mid in reversed(ids):
            mid_str = mid.decode("ascii", errors="ignore").strip() if isinstance(mid, bytes) else str(mid).strip()
            if mid_str and mid_str.lower() in seen_ids:
                continue
            if use_uid:
                st, msg_data = conn.uid("FETCH", mid, "(BODY.PEEK[])")
            else:
                st, msg_data = conn.fetch(mid, "(RFC822)")
            if st != "OK" or not msg_data:
                continue
            raw_bytes = None
            for part in msg_data:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    raw_bytes = bytes(part[1])
                    break
            if not raw_bytes:
                continue
            msg = BytesParser(policy=policy.default).parsebytes(raw_bytes)
            msg_id_hdr = str(msg.get("Message-ID", "") or "").strip().lower().strip("<>")
            if msg_id_hdr and msg_id_hdr in seen_ids:
                continue
            msg_ts = _message_timestamp(str(msg.get("Date", "") or ""))
            if since_ts and msg_ts is not None and msg_ts < float(since_ts):
                continue
            sender = str(msg.get("From", "") or "")
            recipient = str(msg.get("To", "") or "")
            if config.sender_contains and config.sender_contains.lower() not in sender.lower():
                continue
            if config.recipient_contains and config.recipient_contains.lower() not in recipient.lower():
                continue
            subject = str(msg.get("Subject", "") or "")
            payload = msg.get_body(preferencelist=("plain", "html"))
            text = payload.get_content() if payload is not None else ""
            code = _extract_imap_message_code(
                subject=subject,
                body_text=str(text or ""),
                excluded=tuple(config.excluded_otps or ()),
                baseline=str(config.baseline_code or ""),
            )
            if code:
                return code
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return ""


def _otp_filters(config: MailConfig) -> dict[str, Any]:
    return {
        "excluded": tuple(config.excluded_otps or ()),
        "baseline": str(config.baseline_code or ""),
        "seen_message_ids": tuple(config.seen_message_ids or ()),
        "sender_contains": str(config.sender_contains or ""),
        "recipient_contains": str(config.recipient_contains or ""),
    }


def _resolve_mail_providers(config: MailConfig) -> tuple[str, ...]:
    """Return the ordered, deduplicated list of mail providers configured for API mode."""
    if (config.mode or "manual").strip().lower() != "api":
        return ()
    raw_list = [str(p or "").strip().lower() for p in (config.providers or ()) if str(p or "").strip()]
    if raw_list:
        seen: set[str] = set()
        ordered: list[str] = []
        for name in raw_list:
            if name not in seen:
                seen.add(name)
                ordered.append(name)
        return tuple(ordered)
    single = str(config.api_provider or "generic").strip().lower() or "generic"
    return (single,)


def _provider_specific_options(config: MailConfig, provider: str) -> dict[str, Any]:
    """Merge shared ``provider_options`` with per-provider overrides for ``provider``."""
    target = str(provider or "").strip().lower()
    merged: dict[str, Any] = dict(config.provider_options or {})
    by_provider = config.provider_options_by_provider or {}
    if isinstance(by_provider, Mapping) and target:
        for key, val in by_provider.items():
            if str(key or "").strip().lower() == target and isinstance(val, Mapping):
                merged.update(dict(val))
    return merged


def _mail_config_for_provider(config: MailConfig, provider: str) -> MailConfig:
    """Build a single-provider ``MailConfig`` with per-provider option overrides applied."""
    target = str(provider or "").strip().lower() or "generic"
    merged = _provider_specific_options(config, target)
    updates: dict[str, Any] = {
        "api_provider": target,
        "provider_options": merged,
        "providers": (),
        "provider_options_by_provider": {},
    }
    if merged.get("api_url"):
        updates["api_url"] = str(merged["api_url"]).strip()
    if merged.get("api_method"):
        updates["api_method"] = str(merged["api_method"]).strip().upper()
    if merged.get("api_key"):
        updates["api_key"] = str(merged["api_key"]).strip()
    if merged.get("timeout") not in (None, ""):
        updates["timeout"] = float(merged["timeout"])
    if merged.get("resend_path"):
        updates["resend_path"] = str(merged["resend_path"]).strip()
    if merged.get("resend_method"):
        updates["resend_method"] = str(merged["resend_method"]).strip().upper()
    if "resend_body_template" in merged and merged["resend_body_template"] is not None:
        updates["resend_body_template"] = merged["resend_body_template"]
    return replace(config, **updates)


def _adapter_options(config: MailConfig) -> dict[str, Any]:
    opts: dict[str, Any] = _provider_specific_options(config, config.api_provider)
    if config.api_url and not opts.get("api_base"):
        opts["api_base"] = config.api_url
    if config.api_key and not opts.get("api_key"):
        opts["api_key"] = config.api_key
    if config.imap_host and not opts.get("imap_host"):
        opts["imap_host"] = config.imap_host
    if config.imap_port and not opts.get("imap_port"):
        opts["imap_port"] = config.imap_port
    if config.imap_user and not opts.get("imap_user"):
        opts["imap_user"] = config.imap_user
    if config.imap_mailbox and not opts.get("imap_mailbox"):
        opts["imap_mailbox"] = config.imap_mailbox
    return opts


def _extract_code_from_messages(
    messages: list[NormalizedMessage],
    config: MailConfig,
    *,
    since_ts: float = 0.0,
) -> str:
    seen_ids = {str(x).strip().lower().strip("<>") for x in (config.seen_message_ids or ()) if str(x).strip()}
    sender_needle = str(config.sender_contains or "").strip().lower()
    recipient_needle = str(config.recipient_contains or "").strip().lower()
    excluded = tuple(config.excluded_otps or ())
    baseline = str(config.baseline_code or "")
    for msg in messages:
        if since_ts and msg.received_at is not None and msg.received_at < float(since_ts):
            continue
        norm_id = str(msg.id or "").strip().lower().strip("<>")
        if norm_id and norm_id in seen_ids:
            continue
        if sender_needle and sender_needle not in str(msg.sender or "").lower():
            continue
        if recipient_needle and recipient_needle not in str(msg.recipient or "").lower():
            continue
        body_text = "\n".join(part for part in (msg.text, msg.html) if part)
        code = _extract_imap_message_code(
            subject=str(msg.subject or ""),
            body_text=body_text,
            excluded=excluded,
            baseline=baseline,
        )
        if code:
            return code
    return ""


def _resolve_mailbox_adapter(config: MailConfig) -> Any:
    if (config.mode or "manual").strip().lower() != "api":
        return None
    return get_adapter(config.api_provider)


def provision_mailbox_if_needed(config: MailConfig, email: str = "") -> MailboxHandle | None:
    """Provision or attach a mailbox handle when mode=='api' and api_provider is a registered adapter."""
    adapter = _resolve_mailbox_adapter(config)
    if adapter is None:
        return None
    return adapter.create_mailbox(email=str(email or "").strip(), options=_adapter_options(config))


def fetch_otp_adapter(
    config: MailConfig,
    email: str,
    *,
    since_ts: float = 0.0,
    timeout_cap: float | None = None,
    handle: MailboxHandle | None = None,
) -> str:
    adapter = _resolve_mailbox_adapter(config)
    if adapter is None:
        return ""
    opts = _adapter_options(config)
    eff_handle = handle or MailboxHandle(
        provider=adapter.name,
        email=str(email or "").strip(),
        token=str(opts.get("mailbox_token") or opts.get("token") or ""),
        metadata={k: v for k, v in opts.items() if k in ("api_base", "graph_base", "token_url", "sink_type")},
    )
    req_timeout = max(1.0, float(timeout_cap)) if timeout_cap is not None else 15.0
    messages = adapter.fetch_messages(
        eff_handle,
        since_ts=since_ts,
        options=opts,
        timeout=req_timeout,
    )
    return _extract_code_from_messages(messages, config, since_ts=since_ts)


def fetch_otp_api(
    config: MailConfig,
    email: str,
    *,
    since_ts: float = 0.0,
    timeout_cap: float | None = None,
    handle: MailboxHandle | None = None,
) -> str:
    if _resolve_mailbox_adapter(config) is not None:
        return fetch_otp_adapter(
            config,
            email,
            since_ts=since_ts,
            timeout_cap=timeout_cap,
            handle=handle,
        )
    if not config.api_url:
        return ""
    from curl_cffi import requests as curl_requests

    method = str(config.api_method or "POST").strip().upper() or "POST"
    headers = {"Accept": "application/json"}
    if method != "GET":
        headers["Content-Type"] = "application/json"
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    provider = str(config.api_provider or "generic").strip().lower()
    params: dict[str, Any] = {"email": email}
    for key, val in (config.api_query_params or {}).items():
        if key and val not in (None, ""):
            params[key] = val
    if provider in {"icloud", "icloud_url", "icloud_sidecar", "remail", "mailosaur"} and since_ts:
        params.setdefault("after", int(since_ts))
    if config.api_keyword:
        params.setdefault("keyword", config.api_keyword)
    wait_ms = max(0, int(config.api_wait_ms or 0))
    if wait_ms > 0:
        params.setdefault("wait_ms", wait_ms)

    req_timeout = max(15.0, (wait_ms / 1000.0) + 5.0)
    if timeout_cap is not None:
        req_timeout = max(1.0, min(req_timeout, float(timeout_cap)))

    body = json.dumps({"email": email, "to": email, **params}).encode()
    session = curl_requests.Session()
    try:
        if method == "GET":
            resp = session.get(config.api_url, headers=headers, params=params, timeout=req_timeout)
        else:
            resp = session.post(config.api_url, headers=headers, data=body, timeout=req_timeout)
        status_code = int(getattr(resp, "status_code", 200) or 0)
        if status_code < 200 or status_code >= 300:
            return ""
        raw = resp.text or ""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = raw
        return _find_code(data, **_otp_filters(config))
    finally:
        session.close()


def wait_for_otp(
    config: MailConfig,
    email: str,
    *,
    since_ts: float,
    step: Callable | None = None,
    handle: MailboxHandle | None = None,
) -> str:
    mode = (config.mode or "manual").strip().lower()
    if mode == "manual":
        return _find_code(config.otp, **_otp_filters(config))
    deadline = time.time() + max(5.0, float(config.timeout or 90.0))
    while time.time() < deadline:
        remaining = max(1.0, deadline - time.time())
        try:
            code = (
                fetch_otp_api(config, email, since_ts=since_ts, timeout_cap=remaining, handle=handle)
                if mode == "api"
                else fetch_otp_imap(config, email, since_ts=since_ts)
            )
        except Exception as exc:
            if step:
                step("otp poll", "warn", f"mailbox fetch failed: {type(exc).__name__}")
            code = ""
        if code:
            if step:
                step("otp received", "ok", f"mode={mode}")
            return code
        time.sleep(min(3.0, max(0.0, deadline - time.time())))
    return ""


def _sentinel_context(
    session: Any,
    device_id: str,
    flow: str,
    proxy: str,
    *,
    user_agent: str = "",
    language: str = "",
    accept_language: str = "",
    page_url: str = "",
    include_so_token: bool = True,
) -> dict[str, Any]:
    resolved_page = str(page_url or "").strip() or f"{AUTH_ORIGIN}/"
    context: dict[str, Any] = {
        "token": "",
        "so_token": "",
        "oai_sc": "",
        "headers": {},
        "flow": flow,
        "page_url": resolved_page,
    }
    try:
        try:
            from .sentinel_quickjs import get_sentinel_context_via_quickjs
        except ImportError:
            from sentinel_quickjs import get_sentinel_context_via_quickjs
        result = get_sentinel_context_via_quickjs(
            session,
            device_id,
            flow=flow,
            page_url=resolved_page,
            proxy=proxy,
            user_agent=user_agent,
            language=language,
            accept_language=accept_language,
            include_so_token=include_so_token,
        )
        if isinstance(result, dict):
            context.update({
                "token": str(result.get("token") or ""),
                "so_token": str(result.get("so_token") or ""),
                "oai_sc": str(result.get("oai_sc") or ""),
            })
    except Exception:
        try:
            try:
                from .sentinel_quickjs import get_sentinel_token_via_quickjs
            except ImportError:
                from sentinel_quickjs import get_sentinel_token_via_quickjs
            token = get_sentinel_token_via_quickjs(
                session,
                device_id,
                flow=flow,
                page_url=resolved_page,
                proxy=proxy,
                user_agent=user_agent,
                language=language,
                accept_language=accept_language,
            )
            context["token"] = str(token or "")
        except Exception:
            pass

    headers: dict[str, str] = {}
    if context["token"]:
        headers["OpenAI-Sentinel-Token"] = context["token"]
        headers["OAI-Telemetry"] = "[1,null]"
    if include_so_token and context["so_token"]:
        headers["OpenAI-Sentinel-SO-Token"] = context["so_token"]
    context["headers"] = headers
    return context


def _sentinel(
    session: Any,
    device_id: str,
    flow: str,
    proxy: str,
    *,
    user_agent: str = "",
    language: str = "",
    accept_language: str = "",
    page_url: str = "",
    include_so_token: bool = True,
) -> dict[str, str]:
    return _sentinel_context(
        session, device_id, flow, proxy,
        user_agent=user_agent, language=language, accept_language=accept_language,
        page_url=page_url, include_so_token=include_so_token,
    )["headers"]


def _seed_cookies(session: Any, config: RegistrationConfig, device_id: str, oai_sc: str = "") -> None:
    jar = getattr(session, "cookies", None)
    if jar is None or not hasattr(jar, "set"):
        return
    values: list[tuple[str, str]] = [("oai-did", device_id)]
    for name, val in (
        ("oaicom-stable-id", config.cookie_stable_id),
        ("__obi", config.cookie_obi),
        ("rg_context", config.cookie_rg_context),
        ("iss_context", config.cookie_iss_context),
        ("cf_clearance", config.cf_clearance),
        ("__cf_bm", config.cf_bm),
        ("_cfuvid", config.cfuvid),
        ("__cflb", config.cflb),
    ):
        if str(val or "").strip():
            values.append((name, str(val).strip()))
    for domain in _COOKIE_DOMAINS:
        for name, val in values:
            try:
                jar.set(name, val, domain=domain, path="/")
            except Exception:
                pass
    if str(oai_sc or "").strip():
        _update_oai_sc_cookie(session, oai_sc)


def _update_oai_sc_cookie(session: Any, oai_sc: str) -> None:
    jar = getattr(session, "cookies", None)
    val = str(oai_sc or "").strip()
    if jar is None or not hasattr(jar, "set") or not val:
        return
    for domain in _OAI_SC_COOKIE_DOMAINS:
        try:
            jar.set("oai-sc", val, domain=domain, path="/")
        except Exception:
            pass


def _region_locale_defaults(region: str) -> tuple[str, str]:
    cc = str(region or "").strip().upper()
    if cc in _REGION_LOCALES:
        return _REGION_LOCALES[cc]
    if len(cc) == 2 and cc.isalpha():
        return (f"en-{cc},en;q=0.9", f"en-{cc}")
    return ("en-US,en;q=0.9", "en-US")


def _sec_ch_ua_headers(user_agent: str) -> dict[str, str]:
    match = _CHROME_MAJOR_RE.search(str(user_agent or ""))
    major = match.group(1) if match else "131"
    if major == "131":
        brand = '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'
    else:
        brand = f'"Chromium";v="{major}", "Google Chrome";v="{major}", "Not.A/Brand";v="99"'
    return {
        "sec-ch-ua": brand,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }


def _is_chatgpt_host(host: str) -> bool:
    h = str(host or "").strip().lower().rstrip(".")
    return h == "chatgpt.com" or h.endswith(".chatgpt.com")


def _is_allowed_chatgpt_device_id_path(path: str) -> bool:
    p = str(path or "").strip()
    return p.startswith(("/backend-api/", "/public-api/", "/api/auth/csrf", "/api/auth/signin", "/api/auth/session"))


def _is_allowed_chatgpt_target_path(path: str) -> bool:
    p = str(path or "").strip()
    return p.startswith(("/backend-api/", "/public-api/"))


def _build_authorize_url(
    auth_url: str,
    *,
    email: str = "",
    is_nextauth: bool = True,
) -> tuple[str, str]:
    """Backfill missing OAuth authorize parameters without overwriting server-issued values.

    Returns ``(authorize_url, local_pkce_verifier)``. Local PKCE is generated and
    returned only for direct ``auth.openai.com/oauth/authorize`` flows where the
    server did not issue ``code_challenge`` or NextAuth callback ``state``.
    """
    parsed = urlparse(str(auth_url or "").strip())
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))

    if not query.get("client_id"):
        query["client_id"] = CLIENT_ID
    if not query.get("redirect_uri"):
        query["redirect_uri"] = CALLBACK_URL
    if not query.get("response_type"):
        query["response_type"] = "code"
    if not query.get("scope"):
        query["scope"] = SCOPE
    if email and not query.get("login_hint"):
        query["login_hint"] = email
    if not query.get("screen_hint"):
        query["screen_hint"] = "signup"

    local_pkce_verifier = ""
    has_server_state = bool(str(query.get("state") or "").strip())
    if not query.get("code_challenge"):
        if not (is_nextauth and has_server_state):
            local_pkce_verifier, challenge = _pkce()
            query["code_challenge"] = challenge
            if not query.get("code_challenge_method"):
                query["code_challenge_method"] = "S256"
    elif not query.get("code_challenge_method"):
        query["code_challenge_method"] = "S256"

    return urlunparse(parsed._replace(query=urlencode(query))), local_pkce_verifier


def _generate_trace_headers() -> dict[str, str]:
    """Generate aligned W3C traceparent (32-hex trace-id, 16-hex parent-id, non-zero) and Datadog headers."""
    trace_lo = random.randint(1, (1 << 63) - 1)
    parent_lo = random.randint(1, (1 << 63) - 1)
    trace_hex = f"{trace_lo:032x}"
    parent_hex = f"{parent_lo:016x}"
    return {
        "x-datadog-trace-id": str(trace_lo),
        "x-datadog-parent-id": str(parent_lo),
        "x-datadog-origin": "rum",
        "x-datadog-sampling-priority": "1",
        "traceparent": f"00-{trace_hex}-{parent_hex}-01",
        "tracestate": "dd=s:1;o:rum",
    }


def _auth_call_headers(base: dict[str, str], navigation_id: str) -> dict[str, str]:
    hdrs = dict(base)
    for key in (
        "oai-device-id", "oai-session-id", "x-openai-target-path", "x-openai-target-route",
        "sec-fetch-user", "upgrade-insecure-requests",
    ):
        hdrs.pop(key, None)
    hdrs["accept"] = "application/json, text/plain, */*"
    hdrs["sec-fetch-dest"] = "empty"
    hdrs["sec-fetch-mode"] = "cors"
    hdrs["sec-fetch-site"] = "same-origin"
    hdrs.update(_sec_ch_ua_headers(hdrs.get("user-agent", "")))
    hdrs["x-access-flow-invocation-id"] = str(uuid.uuid4())
    nav = str(navigation_id or uuid.uuid4()).strip()
    hdrs["x-openai-document-navigation-id"] = nav if _SAFE_NAV_ID_RE.match(nav) else str(uuid.uuid4())
    hdrs.update(_generate_trace_headers())
    return hdrs


def _navigation_id_from_html(text: str, override: str = "") -> str:
    if str(override or "").strip():
        return str(override).strip()
    match = _NAV_ID_RE.search(str(text or ""))
    return str(match.group(1)).strip() if match else str(uuid.uuid4())


def _chatgpt_api_headers(base: dict[str, str], path: str, *, device_id: str = "") -> dict[str, str]:
    hdrs = {k: v for k, v in base.items() if k not in {
        "oai-device-id", "oai-session-id", "x-openai-target-path", "x-openai-target-route",
        "sec-fetch-user", "upgrade-insecure-requests",
    }}
    hdrs["accept"] = "application/json, text/plain, */*"
    hdrs["origin"] = CHATGPT_ORIGIN
    hdrs["sec-fetch-dest"] = "empty"
    hdrs["sec-fetch-mode"] = "cors"
    hdrs["sec-fetch-site"] = "same-origin"
    hdrs.update(_sec_ch_ua_headers(hdrs.get("user-agent", "")))
    eff_device_id = str(device_id or base.get("oai-device-id") or "").strip()
    if eff_device_id and _is_allowed_chatgpt_device_id_path(path):
        hdrs["oai-device-id"] = eff_device_id
    if _is_allowed_chatgpt_target_path(path):
        hdrs["x-openai-target-path"] = path
        hdrs["x-openai-target-route"] = path
    return hdrs


def _chatgpt_navigation_headers(base: dict[str, str], referer: str = "") -> dict[str, str]:
    hdrs = {k: v for k, v in base.items() if k not in {
        "origin", "oai-device-id", "oai-session-id", "x-openai-target-path", "x-openai-target-route",
    }}
    hdrs["accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    hdrs["sec-fetch-dest"] = "document"
    hdrs["sec-fetch-mode"] = "navigate"
    hdrs["sec-fetch-site"] = "same-origin" if referer and _is_chatgpt_host(urlparse(referer).hostname or "") else "none"
    hdrs["sec-fetch-user"] = "?1"
    hdrs["upgrade-insecure-requests"] = "1"
    hdrs.update(_sec_ch_ua_headers(hdrs.get("user-agent", "")))
    if referer:
        hdrs["referer"] = referer
    else:
        hdrs.pop("referer", None)
    return hdrs


def _auth_navigation_headers(base: dict[str, str], referer: str) -> dict[str, str]:
    hdrs = {k: v for k, v in base.items() if k not in {
        "origin", "oai-device-id", "oai-session-id", "x-openai-target-path", "x-openai-target-route",
    }}
    hdrs["accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    hdrs["referer"] = referer
    ref_host = (urlparse(str(referer or "")).hostname or "").lower()
    hdrs["sec-fetch-dest"] = "document"
    hdrs["sec-fetch-mode"] = "navigate"
    hdrs["sec-fetch-site"] = "same-origin" if ref_host == "auth.openai.com" else "cross-site"
    hdrs["sec-fetch-user"] = "?1"
    hdrs["upgrade-insecure-requests"] = "1"
    hdrs.update(_sec_ch_ua_headers(hdrs.get("user-agent", "")))
    return hdrs


def _hop_headers(url: str, base: dict[str, str], device_id: str) -> dict[str, str]:
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    referer = base.get("referer", CHATGPT_ORIGIN)
    ref_host = (urlparse(str(referer or "")).hostname or "").lower()
    ua = base.get("user-agent", "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36")
    hdrs = {
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": base.get("accept-language", "en-US,en;q=0.9"),
        "user-agent": ua,
        "referer": referer,
        "sec-fetch-dest": "document",
        "sec-fetch-mode": "navigate",
        "sec-fetch-site": "same-origin" if (ref_host and ref_host == host) else "cross-site",
        "sec-fetch-user": "?1",
        "upgrade-insecure-requests": "1",
    }
    hdrs.update(_sec_ch_ua_headers(ua))
    if _is_chatgpt_host(host):
        if _is_allowed_chatgpt_device_id_path(path):
            hdrs["origin"] = CHATGPT_ORIGIN
            hdrs["oai-device-id"] = device_id
        if _is_allowed_chatgpt_target_path(path):
            hdrs["x-openai-target-path"] = path
            hdrs["x-openai-target-route"] = path
    return hdrs


def _extract_session_cookie_state(session: Any, resp: Any = None) -> tuple[str, bool]:
    """Return ``(reassembled_session_token, has_secure_session_cookie)`` from session jar and response."""
    pairs: list[tuple[str, str]] = []

    def _collect_jar(container: Any) -> None:
        if container is None:
            return
        raw_jar = getattr(container, "jar", None)
        if raw_jar is not None:
            for cookie in raw_jar:
                cname = str(getattr(cookie, "name", "") or "").strip()
                cval = str(getattr(cookie, "value", "") or "").strip()
                if cname and cval:
                    pairs.append((cname, cval))
            return
        if hasattr(container, "items"):
            try:
                for cname, cval in container.items():
                    if str(cname or "").strip() and str(cval or "").strip():
                        pairs.append((str(cname).strip(), str(cval).strip()))
                return
            except Exception:
                pass
        try:
            for cookie in container:
                cname = str(getattr(cookie, "name", "") or "").strip()
                cval = str(getattr(cookie, "value", "") or "").strip()
                if cname and cval:
                    pairs.append((cname, cval))
        except Exception:
            pass

    _collect_jar(getattr(session, "cookies", None))
    if resp is not None:
        _collect_jar(getattr(resp, "cookies", None))
        headers = getattr(resp, "headers", None)
        raw_set_cookies: list[str] = []
        if headers is not None:
            if hasattr(headers, "get_list"):
                try:
                    raw_set_cookies.extend(str(x) for x in (headers.get_list("set-cookie") or []) if x)
                except Exception:
                    pass
            if not raw_set_cookies and hasattr(headers, "multi_items"):
                try:
                    for k, v in headers.multi_items():
                        if str(k).lower() == "set-cookie" and v:
                            raw_set_cookies.append(str(v))
                except Exception:
                    pass
            if not raw_set_cookies and hasattr(headers, "items"):
                try:
                    for k, v in headers.items():
                        if str(k).lower() == "set-cookie" and v:
                            if isinstance(v, (list, tuple)):
                                raw_set_cookies.extend(str(item) for item in v if item)
                            else:
                                raw_set_cookies.append(str(v))
                except Exception:
                    pass
        for raw_cookie in raw_set_cookies:
            first_part = raw_cookie.split(";", 1)[0].strip()
            if "=" in first_part:
                cname, cval = first_part.split("=", 1)
                cname = cname.strip()
                cval = cval.strip().strip('"')
                if cname and cval:
                    pairs.append((cname, cval))

    secure_base = SESSION_COOKIE_NAMES[0]
    has_secure = any(
        (name == secure_base or (name.startswith(f"{secure_base}.") and name[len(secure_base) + 1:].isdigit()))
        and bool(val)
        for name, val in pairs
    )
    return _reassemble_chunked_session_cookies(pairs), has_secure


def _poll_session_ready(
    session: Any,
    *,
    base_headers: dict[str, str],
    device_id: str,
    proxies: dict[str, str] | None,
    max_rounds: int = _SESSION_POLL_ROUNDS,
    delay_sec: float = _SESSION_POLL_DELAY_SEC,
) -> tuple[dict[str, Any], str, str, int]:
    """Poll /api/auth/session in bounded rounds until __Secure-next-auth.session-token and accessToken exist."""
    rounds = max(1, int(max_rounds or 1))
    last_status = 0
    last_data: dict[str, Any] = {}
    last_access = ""
    last_session_token = ""
    has_cookie_jar = getattr(session, "cookies", None) is not None

    for attempt in range(rounds):
        sess = session.get(
            f"{CHATGPT_ORIGIN}/api/auth/session",
            headers=_chatgpt_api_headers(base_headers, "/api/auth/session", device_id=device_id),
            proxies=proxies,
            timeout=25,
        )
        last_status = int(getattr(sess, "status_code", 0) or 0)
        data = (sess.json() or {}) if last_status == 200 else {}
        if not isinstance(data, dict):
            data = {}
        last_data = data
        access_token = str(data.get("accessToken") or "").strip()
        cookie_token, has_secure_cookie = _extract_session_cookie_state(session, sess)
        json_session_token = str(data.get("sessionToken") or "").strip()
        if access_token:
            last_access = access_token
        if cookie_token or json_session_token:
            last_session_token = cookie_token or json_session_token

        if access_token and has_secure_cookie:
            return data, access_token, last_session_token, last_status
        if access_token and not has_cookie_jar and json_session_token:
            return data, access_token, last_session_token, last_status
        if attempt + 1 < rounds and delay_sec > 0:
            time.sleep(delay_sec)

    return last_data, last_access, last_session_token, last_status


def _ok_send_status(status: int) -> bool:
    try:
        return int(status) in (200, 201, 202, 204, 302, 303)
    except Exception:
        return False


def _detect_auth_lane(url: str, page_type: str = "") -> str:
    """Classify an auth.openai.com landing URL or page type into an exact lane.

    Returns one of: ``password_signup``, ``otp``, ``existing_account``, ``about_you``, ``unknown``.
    Notably ``/log-in/password`` is ``existing_account``, never ``password_signup``.
    """
    path = urlparse(str(url or "")).path.rstrip("/").lower()
    pt = str(page_type or "").strip().lower()
    if path == "/create-account/password" or path.startswith("/create-account/password/") or pt in (
        "create_account_password", "signup_password",
    ):
        return "password_signup"
    if (
        path == "/email-verification"
        or path.startswith("/email-verification/")
        or path == "/create-account/check-email"
        or pt in ("email_otp_verification", "email_verification", "email_otp")
    ):
        return "otp"
    if (
        path == "/log-in"
        or path.startswith("/log-in/")
        or path == "/login"
        or path.startswith("/login/")
        or pt in ("log_in", "login", "login_password", "enter_password")
    ):
        return "existing_account"
    if path == "/about-you" or path.startswith("/about-you/") or pt == "about_you":
        return "about_you"
    return "unknown"


def _extract_continue_url(resp: Any, *, base_origin: str = AUTH_ORIGIN) -> str:
    status = int(getattr(resp, "status_code", 0) or 0)
    headers = getattr(resp, "headers", None) or {}
    if status in _REDIRECT_STATUSES:
        loc = str(headers.get("Location") or headers.get("location") or "").strip()
        if loc:
            return urljoin(base_origin, loc)
    try:
        data = resp.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        for key in ("continue_url", "continueUrl", "url"):
            val = str(data.get(key) or "").strip()
            if val:
                return urljoin(base_origin, val)
    return ""


def _extract_page_type(resp: Any) -> str:
    try:
        data = resp.json()
    except Exception:
        return ""
    if isinstance(data, dict):
        page = data.get("page")
        if isinstance(page, dict):
            return str(page.get("type") or "").strip()
        if isinstance(page, str):
            return page.strip()
    return ""


def _is_passwordless_disabled_response(resp: Any) -> bool:
    raw_text = str(getattr(resp, "text", "") or "").lower()
    if "passwordless_disabled" in raw_text:
        return True
    try:
        data = resp.json()
    except Exception:
        return False
    if isinstance(data, dict):
        blob = json.dumps(data, ensure_ascii=False).lower()
        return "passwordless_disabled" in blob
    return False


def _is_auth_openai_host(host: str) -> bool:
    return str(host or "").strip().lower().rstrip(".") == "auth.openai.com"


def _sanitize_url_for_diag(url: str) -> str:
    """Strip query/fragment/userinfo from a URL before logging diagnostics."""
    parsed = urlparse(str(url or "").strip())
    if not parsed.scheme or not parsed.hostname:
        return str(url or "").split("?", 1)[0].split("#", 1)[0]
    netloc = parsed.hostname
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path or "/", "", "", ""))


def _is_node_forward_auth_enabled() -> bool:
    return bool(app_config.node_forward_auth())


def _extract_session_cookies_dict(session: Any) -> dict[str, str]:
    """Read cookies relevant to auth.openai.com from a curl_cffi/requests-like session."""
    cookies_obj = getattr(session, "cookies", None)
    if cookies_obj is None:
        return {}
    out: dict[str, str] = {}
    raw_jar = getattr(cookies_obj, "jar", None)
    if raw_jar is not None:
        broad: dict[str, str] = {}
        exact: dict[str, str] = {}
        for cookie in raw_jar:
            name = str(getattr(cookie, "name", "") or "").strip()
            val = getattr(cookie, "value", None)
            if not name or val is None:
                continue
            domain = str(getattr(cookie, "domain", "") or "").strip().lower().lstrip(".")
            if domain and domain not in ("auth.openai.com", "openai.com"):
                continue
            if domain == "auth.openai.com":
                exact[name] = str(val)
            else:
                broad[name] = str(val)
        out.update(broad)
        out.update(exact)
        return out
    if hasattr(cookies_obj, "items"):
        try:
            for name, val in cookies_obj.items():
                cname = str(name or "").strip()
                if cname and val is not None:
                    out[cname] = str(val)
            return out
        except Exception:
            pass
    try:
        for cookie in cookies_obj:
            name = str(getattr(cookie, "name", "") or "").strip()
            val = getattr(cookie, "value", None)
            if name and val is not None:
                out[name] = str(val)
    except Exception:
        pass
    return out


def _sync_session_cookies_to_forwarder(session: Any, forwarder: NodeForwarder) -> None:
    """Push any new or updated auth-relevant cookies from ``session`` into ``forwarder``."""
    session_cookies = _extract_session_cookies_dict(session)
    if not session_cookies:
        return
    current_jar = forwarder.jar
    for name, val in session_cookies.items():
        if current_jar.get(name) != val:
            forwarder.set_cookie(name, val)


def _sync_forwarder_cookies_to_session(forwarder: NodeForwarder, session: Any) -> None:
    """Mirror cookies received by ``forwarder`` back onto ``session``."""
    jar = getattr(session, "cookies", None)
    if jar is None or not hasattr(jar, "set"):
        return
    fwd_jar = forwarder.jar
    if not fwd_jar:
        return
    for name, val in fwd_jar.items():
        cname = str(name or "").strip()
        if not cname or val is None:
            continue
        cval = str(val)
        domains = _OAI_SC_COOKIE_DOMAINS if cname == "oai-sc" else ("auth.openai.com", ".openai.com")
        for domain in domains:
            try:
                jar.set(cname, cval, domain=domain, path="/")
            except TypeError:
                try:
                    jar.set(cname, cval)
                except Exception:
                    pass
                break
            except Exception:
                pass


class _CaseInsensitiveHeaders(dict):
    """Case-insensitive dict for forwarded HTTP response headers."""

    def get(self, key: Any, default: Any = None) -> Any:
        if super().__contains__(key):
            return super().__getitem__(key)
        target = str(key).lower()
        for existing_key, val in self.items():
            if str(existing_key).lower() == target:
                return val
        return default

    def __contains__(self, key: object) -> bool:
        if super().__contains__(key):
            return True
        target = str(key).lower()
        return any(str(existing_key).lower() == target for existing_key in self.keys())


class _ForwardedResponse:
    """Minimal response wrapper matching curl_cffi attributes consumed in register_account."""

    def __init__(
        self,
        *,
        status_code: int,
        headers: Mapping[str, Any] | None,
        text: str,
        url: str,
    ) -> None:
        self.status_code = int(status_code or 0)
        self.headers: dict[str, Any] = _CaseInsensitiveHeaders(headers) if isinstance(headers, Mapping) else _CaseInsensitiveHeaders()
        self.text = str(text or "")
        self.url = str(url or "")

    def json(self) -> Any:
        return json.loads(self.text or "{}")


def _header_get_ci(headers: Mapping[str, Any], target_lower: str) -> str:
    for key, val in headers.items():
        if str(key).lower() == target_lower and val is not None:
            return str(val)
    return ""


class _AuthForwardingSession:
    """Session adapter that routes ``auth.openai.com`` calls via ``NodeForwarder`` and shares cookies."""

    _MAX_REDIRECTS = 10

    def __init__(self, session: Any, forwarder: NodeForwarder) -> None:
        self._session = session
        self._forwarder = forwarder

    @property
    def cookies(self) -> Any:
        return getattr(self._session, "cookies", None)

    @property
    def headers(self) -> Any:
        return getattr(self._session, "headers", {})

    def _is_auth_url(self, url: str) -> bool:
        return _is_auth_openai_host(urlparse(str(url or "")).hostname or "")

    def _forward_request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, Any] | None = None,
        json_body: Any = None,
        data: Any = None,
        timeout: float = 30.0,
        allow_redirects: bool = True,
    ) -> _ForwardedResponse:
        _sync_session_cookies_to_forwarder(self._session, self._forwarder)

        req_headers: dict[str, str] = {}
        if isinstance(headers, Mapping):
            for key, val in headers.items():
                if key is not None and val is not None:
                    req_headers[str(key)] = str(val)

        body: Any = None
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False)
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["content-type"] = "application/json"
        elif data is not None:
            if isinstance(data, (bytes, bytearray)):
                body = data.decode("utf-8", errors="replace")
            else:
                body = str(data)

        current_url = str(url or "")
        current_method = str(method or "GET").strip().upper() or "GET"
        current_headers = dict(req_headers)
        current_body = body

        for _ in range(self._MAX_REDIRECTS + 1):
            raw = self._forwarder.request(
                current_url,
                method=current_method,
                headers=current_headers,
                body=current_body,
                redirect="manual",
                timeout=timeout,
            )
            _sync_forwarder_cookies_to_session(self._forwarder, self._session)
            if raw.get("error"):
                raise RuntimeError(f"node forwarder error: {raw['error']}")

            status = int(raw.get("status") or 0)
            resp_headers = raw.get("headers") if isinstance(raw.get("headers"), Mapping) else {}
            resp_body = str(raw.get("body") or "")

            if allow_redirects and status in _REDIRECT_STATUSES:
                loc = _header_get_ci(resp_headers, "location").strip()
                if loc:
                    next_url = urljoin(current_url, loc)
                    if not self._is_auth_url(next_url):
                        return _ForwardedResponse(
                            status_code=status,
                            headers=resp_headers,
                            text=resp_body,
                            url=next_url,
                        )
                    prev_host = (urlparse(current_url).hostname or "").lower()
                    current_url = next_url
                    if status in (301, 302, 303) and current_method not in ("GET", "HEAD"):
                        current_method = "GET"
                        current_body = None
                    if prev_host == "auth.openai.com":
                        for hk in list(current_headers):
                            if hk.lower() == "sec-fetch-site":
                                current_headers[hk] = "same-origin"
                    continue

            return _ForwardedResponse(
                status_code=status,
                headers=resp_headers,
                text=resp_body,
                url=current_url,
            )

        return _ForwardedResponse(
            status_code=status,
            headers=resp_headers,
            text=resp_body,
            url=current_url,
        )

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, Any] | None = None,
        proxies: dict[str, str] | None = None,
        timeout: float = 25.0,
        allow_redirects: bool = True,
    ) -> Any:
        if self._is_auth_url(url):
            return self._forward_request(
                "GET",
                url,
                headers=headers,
                timeout=timeout,
                allow_redirects=allow_redirects,
            )
        return self._session.get(
            url,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            allow_redirects=allow_redirects,
        )

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, Any] | None = None,
        json: Any = None,
        data: Any = None,
        proxies: dict[str, str] | None = None,
        timeout: float = 30.0,
        allow_redirects: bool = True,
    ) -> Any:
        if self._is_auth_url(url):
            return self._forward_request(
                "POST",
                url,
                headers=headers,
                json_body=json,
                data=data,
                timeout=timeout,
                allow_redirects=allow_redirects,
            )
        return self._session.post(
            url,
            headers=headers,
            json=json,
            data=data,
            proxies=proxies,
            timeout=timeout,
            allow_redirects=allow_redirects,
        )


def _create_auth_forwarder(proxy: str = "") -> NodeForwarder:
    """Create a NodeForwarder configured from PAYRAIL_NODE_* settings and optional proxy."""
    env: dict[str, str] | None = None
    proxy_url = str(proxy or "").strip()
    if proxy_url:
        env = {
            "NODE_USE_ENV_PROXY": "1",
            "HTTP_PROXY": proxy_url,
            "HTTPS_PROXY": proxy_url,
            "ALL_PROXY": proxy_url,
            "http_proxy": proxy_url,
            "https_proxy": proxy_url,
            "all_proxy": proxy_url,
        }
    return NodeForwarder(
        script_path=app_config.node_forwarder_script(),
        node_bin=app_config.node_bin(),
        env=env,
    )


def _follow_auth_continue(
    session: Any,
    continue_url: str,
    *,
    base_headers: dict[str, str],
    referer: str,
    proxies: dict[str, str] | None,
    navigation_id: str,
    override_nav_id: str = "",
) -> tuple[str, str]:
    """Follow an auth.openai.com stage continue_url and refresh navigation_id if present."""
    target = str(continue_url or "").strip()
    if not target:
        return referer, navigation_id
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    if host and host != "auth.openai.com":
        return target, navigation_id
    resp = session.get(
        target,
        headers=_auth_navigation_headers(base_headers, referer),
        proxies=proxies,
        timeout=25,
        allow_redirects=True,
    )
    resolved_url = str(getattr(resp, "url", None) or target)
    html_text = str(getattr(resp, "text", "") or "")
    new_nav = navigation_id
    if not str(override_nav_id or "").strip():
        match = _NAV_ID_RE.search(html_text)
        if match:
            new_nav = str(match.group(1)).strip()
    return resolved_url, new_nav


def _follow_account_continue(
    session: Any,
    target: str,
    *,
    base_headers: dict[str, str],
    referer: str,
    device_id: str,
    proxies: dict[str, str] | None,
    emit: Callable[[str, str, str], None],
) -> tuple[bool, str]:
    """Navigate once through the profile or OAuth callback, keeping each hop on its own transport."""
    callback_seen = False
    hop_base = {**base_headers, "referer": referer}
    for hop in range(_AUTH_CONTINUE_MAX_HOPS):
        parsed = urlparse(target)
        if parsed.scheme != "https" or parsed.netloc not in ("auth.openai.com", "chatgpt.com"):
            raise RuntimeError("account continuation left the allowed origins")

        if parsed._replace(query="", fragment="").geturl() == CALLBACK_URL:
            if callback_seen:
                raise RuntimeError("OAuth callback repeated in account continuation")
            callback_seen = True
        resp = session.get(
            target,
            headers=_hop_headers(target, hop_base, device_id),
            proxies=proxies, timeout=25, allow_redirects=False,
        )
        location = _header_get_ci(resp.headers, "location").strip()
        emit(
            "account continue", "ok" if resp.status_code < 400 else "warn",
            f"hop={hop + 1}; HTTP {resp.status_code}; url={_sanitize_url_for_diag(target)}; "
            f"location={_sanitize_url_for_diag(location)}",
        )
        if callback_seen and parsed.path in ("/api/auth/error", "/auth/error"):
            raise RuntimeError("OAuth callback did not establish a session")
        if resp.status_code in _REDIRECT_STATUSES and location:
            hop_base["referer"] = _sanitize_url_for_diag(target)
            target = urljoin(target, location)
            continue

        if callback_seen:
            return True, ""
        if parsed.hostname == "auth.openai.com" and _detect_auth_lane(target) == "about_you" and resp.status_code == 200:
            match = _NAV_ID_RE.search(resp.text)
            return False, match.group(1) if match else ""
        raise RuntimeError(f"unexpected account continuation: {_sanitize_url_for_diag(target)} (HTTP {resp.status_code})")
    raise RuntimeError("account continuation exceeded the redirect limit")


def _render_resend_body(
    template: Any,
    *,
    email: str,
    provider: str = "",
) -> Any:
    """Render an optional resend request body template with ``{email}`` and ``{provider}``."""
    if template is None:
        return None
    if isinstance(template, str):
        rendered = template.replace("{email}", email).replace("{provider}", provider)
        stripped = rendered.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except json.JSONDecodeError:
                pass
        return rendered
    if isinstance(template, Mapping):
        return {
            str(k): _render_resend_body(v, email=email, provider=provider)
            for k, v in template.items()
        }
    if isinstance(template, (list, tuple)):
        return [_render_resend_body(item, email=email, provider=provider) for item in template]
    return template


def resend_otp(
    auth_session: Any,
    mail_config: MailConfig,
    *,
    email: str,
    auth_base: dict[str, str],
    navigation_id: str,
    proof_fn: Callable[[str, str, bool], dict[str, Any]],
    otp_send_context: Mapping[str, Any] | None = None,
    proxies: dict[str, str] | None = None,
    provider: str = "",
    timeout: float = 25.0,
) -> Any:
    """Opt-in OTP resend request using the same proof/header context as the OTP-send step.

    Disabled by default: returns ``None`` without making any HTTP request when
    ``mail_config.resend_path`` is empty.
    """
    raw_path = str(mail_config.resend_path or "").strip()
    if not raw_path:
        return None
    url = raw_path if raw_path.startswith(("http://", "https://")) else urljoin(f"{AUTH_ORIGIN}/", raw_path.lstrip("/"))
    method = str(mail_config.resend_method or "POST").strip().upper() or "POST"
    ctx_info = otp_send_context or {}
    page_url = str(ctx_info.get("page_url") or f"{AUTH_ORIGIN}/email-verification")
    proof_flow = str(ctx_info.get("flow") or "authorize_continue")
    include_so = bool(ctx_info.get("include_so", False))

    resend_base = dict(auth_base)
    resend_base["referer"] = page_url
    proof_ctx = proof_fn(proof_flow, page_url, include_so)
    call_headers = _auth_call_headers(resend_base, navigation_id)
    call_headers.update((proof_ctx or {}).get("headers") or {})

    rendered = _render_resend_body(
        mail_config.resend_body_template,
        email=email,
        provider=str(provider or mail_config.api_provider or ""),
    )
    if method == "GET":
        return auth_session.get(url, headers=call_headers, proxies=proxies, timeout=timeout)

    if rendered is None or (isinstance(rendered, str) and rendered == ""):
        for key in list(call_headers):
            low = key.lower()
            if low == "content-type" or (not include_so and low == "openai-sentinel-so-token"):
                call_headers.pop(key, None)
        if method == "POST":
            return auth_session.post(url, headers=call_headers, data=b"", proxies=proxies, timeout=timeout)
    elif isinstance(rendered, (dict, list)):
        if method == "POST":
            return auth_session.post(url, headers=call_headers, json=rendered, proxies=proxies, timeout=timeout)
    else:
        payload_bytes = rendered.encode("utf-8") if isinstance(rendered, str) else rendered
        if method == "POST":
            return auth_session.post(url, headers=call_headers, data=payload_bytes, proxies=proxies, timeout=timeout)

    method_fn = getattr(auth_session, method.lower(), None)
    if callable(method_fn):
        if isinstance(rendered, (dict, list)):
            return method_fn(url, headers=call_headers, json=rendered, proxies=proxies, timeout=timeout)
        payload = b"" if rendered is None else (rendered.encode("utf-8") if isinstance(rendered, str) else rendered)
        return method_fn(url, headers=call_headers, data=payload, proxies=proxies, timeout=timeout)
    req_fn = getattr(auth_session, "request", None)
    if callable(req_fn):
        if isinstance(rendered, (dict, list)):
            return req_fn(method, url, headers=call_headers, json=rendered, proxies=proxies, timeout=timeout)
        payload = b"" if rendered is None else (rendered.encode("utf-8") if isinstance(rendered, str) else rendered)
        return req_fn(method, url, headers=call_headers, data=payload, proxies=proxies, timeout=timeout)
    raise ValueError(f"Unsupported resend HTTP method: {method}")


def register_account(config: RegistrationConfig, *, step: Callable | None = None) -> dict[str, Any]:
    from curl_cffi import requests as curl_requests

    def emit(name: str, status: str, detail: str) -> None:
        if step:
            step(name, status, detail)

    mode = (config.mail.mode or "manual").strip().lower()
    if mode == "api":
        provider_list = _resolve_mail_providers(config.mail)
        attempts: list[tuple[str, MailConfig]] = [
            (prov, _mail_config_for_provider(config.mail, prov)) for prov in provider_list
        ]
    else:
        attempts = [("", config.mail)]

    last_error: Exception | None = None
    proxies = {"http": config.proxy, "https": config.proxy} if config.proxy else None
    accept_language, browser_locale = _region_locale_defaults(config.region)

    for idx, (provider_name, attempt_mail) in enumerate(attempts):
        has_next = idx + 1 < len(attempts)
        email = str(config.email or "").strip()
        try:
            mailbox_handle = provision_mailbox_if_needed(attempt_mail, email)
        except Exception as exc:
            if has_next:
                last_error = exc
                emit("mailbox fallback", "warn", f"provider={provider_name}; provision failed: {str(exc)[:120]}")
                continue
            raise
        if mailbox_handle is not None:
            if mailbox_handle.email:
                email = mailbox_handle.email.strip()
            emit("mailbox provisioned", "ok", f"provider={mailbox_handle.provider}")
        if "@" not in email:
            if has_next:
                last_error = ValueError(f"valid email is required (provider={provider_name})")
                emit("mailbox fallback", "warn", f"provider={provider_name}; missing valid email")
                continue
            raise ValueError("valid email is required")

        device_id = str(uuid.uuid4())
        session = curl_requests.Session(impersonate="chrome131")
        auth_forwarder: NodeForwarder | None = None
        auth_session: Any = session
        if _is_node_forward_auth_enabled():
            auth_forwarder = _create_auth_forwarder(config.proxy)
            auth_session = _AuthForwardingSession(session, auth_forwarder)
        user_agent = session.headers.get("User-Agent") or "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36"
        base_headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": accept_language,
            "origin": CHATGPT_ORIGIN,
            "referer": f"{CHATGPT_ORIGIN}/auth/login",
            "user-agent": user_agent,
            **_sec_ch_ua_headers(user_agent),
        }

        try:
            _seed_cookies(session, config, device_id)
            emit("warmup", "ok", f"email={email.split('@')[0]}***")
            session.get(
                f"{CHATGPT_ORIGIN}/auth/login",
                headers=_chatgpt_navigation_headers(base_headers),
                proxies=proxies, timeout=20,
            )
            csrf_resp = session.get(
                f"{CHATGPT_ORIGIN}/api/auth/csrf",
                headers=_chatgpt_api_headers(base_headers, "/api/auth/csrf", device_id=device_id),
                proxies=proxies, timeout=20,
            )
            csrf = str((csrf_resp.json() or {}).get("csrfToken") or "").strip()
            if not csrf:
                raise RuntimeError("csrf token missing")

            signin_headers = _chatgpt_api_headers(base_headers, "/api/auth/signin/openai", device_id=device_id)
            signin_headers["content-type"] = "application/x-www-form-urlencoded"
            signin_body = urlencode({
                "csrfToken": csrf,
                "callbackUrl": f"{CHATGPT_ORIGIN}/",
                "json": "true",
            })
            signin = session.post(
                f"{CHATGPT_ORIGIN}/api/auth/signin/openai",
                headers=signin_headers,
                data=signin_body,
                proxies=proxies, timeout=25, allow_redirects=False,
            )
            auth_url = ""
            if signin.status_code in (301, 302, 303, 307, 308):
                auth_url = str(signin.headers.get("Location") or "").strip()
            if not auth_url:
                try:
                    auth_url = str((signin.json() or {}).get("url") or "").strip()
                except Exception:
                    pass
            if not auth_url:
                raise RuntimeError(f"signin did not return authorize URL: HTTP {signin.status_code}")

            authorize_url, local_pkce_verifier = _build_authorize_url(auth_url, email=email, is_nextauth=True)
            authorize_headers = _auth_navigation_headers(base_headers, f"{CHATGPT_ORIGIN}/")
            auth_resp = auth_session.get(authorize_url, headers=authorize_headers, proxies=proxies, timeout=30, allow_redirects=True)
            final_url = str(getattr(auth_resp, "url", None) or authorize_url)
            lane = _detect_auth_lane(final_url)
            emit("authorize landing", "ok", f"lane={lane}; final_url={_sanitize_url_for_diag(final_url)}")

            navigation_id = _navigation_id_from_html(getattr(auth_resp, "text", ""), config.document_navigation_id)
            auth_base = _auth_navigation_headers(base_headers, final_url if urlparse(final_url).hostname == "auth.openai.com" else f"{AUTH_ORIGIN}/")
            auth_base["origin"] = AUTH_ORIGIN

            password_used = ""
            otp_send_context: dict[str, Any] = {
                "flow": "authorize_continue",
                "page_url": f"{AUTH_ORIGIN}/email-verification",
                "include_so": False,
            }

            def _proof(flow: str, page_url: str, include_so: bool = False) -> dict[str, Any]:
                ctx = _sentinel_context(
                    session, device_id, flow, config.proxy,
                    user_agent=base_headers["user-agent"],
                    language=browser_locale,
                    accept_language=base_headers["accept-language"],
                    page_url=page_url, include_so_token=include_so,
                )
                _update_oai_sc_cookie(session, ctx.get("oai_sc", ""))
                return ctx

            if lane == "unknown":
                cont_page_url = final_url if urlparse(final_url).hostname == "auth.openai.com" else f"{AUTH_ORIGIN}/log-in-or-create-account"
                auth_base["referer"] = cont_page_url
                ctx = _proof("authorize_continue", cont_page_url, True)
                call_headers = _auth_call_headers(auth_base, navigation_id)
                call_headers.update(ctx["headers"])
                cont_resp = auth_session.post(
                    f"{AUTH_ORIGIN}/api/accounts/authorize/continue",
                    headers=call_headers,
                    json={"username": {"kind": "email", "value": email}},
                    proxies=proxies, timeout=30,
                )
                if cont_resp.status_code not in (200, 302):
                    raise RuntimeError(f"authorize/continue failed: HTTP {cont_resp.status_code} {str(getattr(cont_resp, 'text', ''))[:180]}")
                cont_url = _extract_continue_url(cont_resp)
                cont_page_type = _extract_page_type(cont_resp)
                lane = _detect_auth_lane(cont_url, cont_page_type)
                if cont_url:
                    final_url = cont_url
                emit("authorize continue", "ok", f"lane={lane}")

            if lane == "existing_account":
                raise RuntimeError(f"existing account login lane detected: {final_url}")

            emit("authorize", "ok", f"step={'password' if lane == 'password_signup' else 'otp'}")

            def _run_password_signup_lane() -> tuple[str, float]:
                nonlocal navigation_id, otp_send_context
                pw = str(config.password or "").strip() or _gen_password()
                pw_page_url = f"{AUTH_ORIGIN}/create-account/password"
                auth_base["referer"] = pw_page_url
                ctx = _proof("username_password_create", pw_page_url, True)
                call_headers = _auth_call_headers(auth_base, navigation_id)
                call_headers.update(ctx["headers"])
                reg = auth_session.post(
                    f"{AUTH_ORIGIN}/api/accounts/user/register",
                    headers=call_headers,
                    json={"password": pw, "username": email},
                    proxies=proxies, timeout=30,
                )
                if reg.status_code not in (200, 302):
                    raise RuntimeError(f"user/register failed: HTTP {reg.status_code} {reg.text[:180]}")
                emit("user register", "ok", "password flow")

                reg_continue = _extract_continue_url(reg)
                if reg_continue:
                    _, navigation_id = _follow_auth_continue(
                        auth_session, reg_continue, base_headers=base_headers,
                        referer=pw_page_url, proxies=proxies,
                        navigation_id=navigation_id, override_nav_id=config.document_navigation_id,
                    )

                otp_page_url = f"{AUTH_ORIGIN}/email-verification"
                auth_base["referer"] = otp_page_url
                otp_send_context = {
                    "flow": "authorize_continue",
                    "page_url": otp_page_url,
                    "include_so": True,
                }
                ctx = _proof("authorize_continue", otp_page_url, True)
                call_headers = _auth_call_headers(auth_base, navigation_id)
                call_headers.update(ctx["headers"])
                # IMAP message dates are only precise to the second.
                issued_at = int(time.time())
                otp_send = auth_session.get(
                    f"{AUTH_ORIGIN}/api/accounts/email-otp/send",
                    headers=call_headers, proxies=proxies, timeout=20,
                )
                if not _ok_send_status(getattr(otp_send, "status_code", 0)):
                    raise RuntimeError(f"email-otp/send failed: HTTP {otp_send.status_code} {str(otp_send.text)[:180]}")
                return pw, issued_at

            if lane == "password_signup":
                password_used, otp_issued_at = _run_password_signup_lane()
            else:
                otp_page_url = f"{AUTH_ORIGIN}/email-verification"
                auth_base["referer"] = otp_page_url
                otp_send_context = {
                    "flow": "authorize_continue",
                    "page_url": otp_page_url,
                    "include_so": False,
                }
                ctx = _proof("authorize_continue", otp_page_url, False)
                call_headers = _auth_call_headers(auth_base, navigation_id)
                call_headers.update(ctx["headers"])
                for k in list(call_headers):
                    if k.lower() in ("content-type", "openai-sentinel-so-token"):
                        call_headers.pop(k, None)
                # Include messages dated within the same second as the send.
                otp_issued_at = int(time.time())
                otp_send = auth_session.post(
                    f"{AUTH_ORIGIN}/api/accounts/passwordless/send-otp",
                    headers=call_headers, data=b"", proxies=proxies, timeout=25,
                )
                if not _ok_send_status(getattr(otp_send, "status_code", 0)):
                    if _is_passwordless_disabled_response(otp_send):
                        emit("passwordless fallback", "warn", "passwordless_disabled -> password signup lane")
                        password_used, otp_issued_at = _run_password_signup_lane()
                    else:
                        raise RuntimeError(f"passwordless/send-otp failed: HTTP {otp_send.status_code} {str(otp_send.text)[:180]}")

            if mailbox_handle is not None:
                code = wait_for_otp(attempt_mail, email, since_ts=otp_issued_at, step=step, handle=mailbox_handle)
            else:
                code = wait_for_otp(attempt_mail, email, since_ts=otp_issued_at, step=step)

            if not code and str(attempt_mail.resend_path or "").strip():
                try:
                    resend_resp = resend_otp(
                        auth_session,
                        attempt_mail,
                        email=email,
                        auth_base=auth_base,
                        navigation_id=navigation_id,
                        proof_fn=_proof,
                        otp_send_context=otp_send_context,
                        proxies=proxies,
                        provider=provider_name or attempt_mail.api_provider,
                    )
                    if resend_resp is not None:
                        if _ok_send_status(getattr(resend_resp, "status_code", 0)):
                            emit("otp resend", "ok", f"provider={provider_name or attempt_mail.api_provider}")
                            if mailbox_handle is not None:
                                code = wait_for_otp(attempt_mail, email, since_ts=otp_issued_at, step=step, handle=mailbox_handle)
                            else:
                                code = wait_for_otp(attempt_mail, email, since_ts=otp_issued_at, step=step)
                        else:
                            emit(
                                "otp resend",
                                "warn",
                                f"provider={provider_name or attempt_mail.api_provider}; HTTP {getattr(resend_resp, 'status_code', 0)}",
                            )
                except Exception as exc:
                    emit("otp resend", "warn", f"provider={provider_name or attempt_mail.api_provider}; {str(exc)[:120]}")

            if not code:
                if has_next:
                    last_error = RuntimeError("OTP timeout")
                    emit("mailbox fallback", "warn", f"provider={provider_name}; OTP timeout -> next provider")
                    continue
                raise RuntimeError("OTP timeout")

            otp_page_url = f"{AUTH_ORIGIN}/email-verification"
            auth_base["referer"] = otp_page_url
            validate_flow = str(config.otp_validate_flow or "authorize_continue").strip()
            ctx = _proof(validate_flow, otp_page_url, validate_flow == "email_otp_validate")
            call_headers = _auth_call_headers(auth_base, navigation_id)
            call_headers.update(ctx["headers"])
            validate = auth_session.post(
                f"{AUTH_ORIGIN}/api/accounts/email-otp/validate",
                headers=call_headers, json={"code": code}, proxies=proxies, timeout=30, allow_redirects=False,
            )
            if validate.status_code not in (200, 302):
                raise RuntimeError(f"email-otp/validate failed: HTTP {validate.status_code} {validate.text[:180]}")
            emit("otp validated", "ok", "")

            val_continue = _extract_continue_url(validate)
            callback_seen = False
            if val_continue:
                callback_seen, profile_navigation_id = _follow_account_continue(
                    auth_session, val_continue, base_headers=base_headers, referer=otp_page_url,
                    device_id=device_id, proxies=proxies, emit=emit,
                )
                if profile_navigation_id and not str(config.document_navigation_id or "").strip():
                    navigation_id = profile_navigation_id

            account_created = not callback_seen
            if account_created:
                name = str(config.name or "").strip() or _random_profile()[0]
                about_page_url = f"{AUTH_ORIGIN}/about-you"
                auth_base["referer"] = about_page_url
                ctx = _proof("oauth_create_account", about_page_url, True)
                call_headers = _auth_call_headers(auth_base, navigation_id)
                call_headers.update(ctx["headers"])
                created = auth_session.post(
                    f"{AUTH_ORIGIN}/api/accounts/create_account",
                    headers=call_headers,
                    json={"name": name, "birthdate": str(config.birthdate or "1994-05-20")},
                    proxies=proxies, timeout=30, allow_redirects=False,
                )
                if created.status_code not in (200, *_REDIRECT_STATUSES):
                    raise RuntimeError(f"create_account failed: HTTP {created.status_code} {str(created.text)[:220]}")
                continue_url = _extract_continue_url(created)
                if not continue_url:
                    raise RuntimeError("create_account returned no continue_url")
                callback_seen, _ = _follow_account_continue(
                    auth_session, continue_url, base_headers=base_headers, referer=about_page_url,
                    device_id=device_id, proxies=proxies, emit=emit,
                )
                if not callback_seen:
                    raise RuntimeError("create_account continuation did not reach OAuth callback")

            _, access_token, session_token, sess_status = _poll_session_ready(
                session,
                base_headers=base_headers,
                device_id=device_id,
                proxies=proxies,
            )
            if not access_token:
                raise RuntimeError(f"session missing accessToken: HTTP {sess_status}")
            emit(
                "account created" if account_created else "session ready (existing account)",
                "ok", f"token_len={len(access_token)}; session_token_len={len(session_token)}",
            )
            out_payload: dict[str, Any] = {
                "success": True,
                "email": email,
                "password": password_used,
                "access_token": access_token,
                "session_token": session_token,
                "proxy": config.proxy,
            }
            if mailbox_handle is not None:
                out_payload["mail_provider"] = mailbox_handle.provider
            if local_pkce_verifier:
                out_payload["pkce_verifier"] = local_pkce_verifier
            return out_payload
        finally:
            if auth_forwarder is not None:
                try:
                    auth_forwarder.close()
                except Exception:
                    pass
            session.close()

    raise last_error or RuntimeError("OTP timeout")
