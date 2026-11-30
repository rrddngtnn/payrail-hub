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
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

try:  # package import
    from .session_auth import SESSION_COOKIE_NAMES, _reassemble_chunked_session_cookies
except ImportError:  # flat import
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
_SESSION_POLL_ROUNDS = 5
_SESSION_POLL_DELAY_SEC = 0.4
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


@dataclass(frozen=True)
class RegistrationConfig:
    email: str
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


def _extract_code_from_text(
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
    for match in _OTP_RE.finditer(cleaned):
        allowed = _code_allowed(match.group(1), excluded=excluded, baseline=baseline)
        if allowed:
            return allowed
    return ""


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
            sender = str(msg.get("From", "") or "")
            recipient = str(msg.get("To", "") or "")
            if config.sender_contains and config.sender_contains.lower() not in sender.lower():
                continue
            if config.recipient_contains and config.recipient_contains.lower() not in recipient.lower():
                continue
            payload = msg.get_body(preferencelist=("plain", "html"))
            text = payload.get_content() if payload is not None else ""
            code = _find_code(
                str(text),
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


def fetch_otp_api(
    config: MailConfig,
    email: str,
    *,
    since_ts: float = 0.0,
    timeout_cap: float | None = None,
) -> str:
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


def wait_for_otp(config: MailConfig, email: str, *, since_ts: float, step: Callable | None = None) -> str:
    mode = (config.mode or "manual").strip().lower()
    if mode == "manual":
        return _find_code(config.otp, **_otp_filters(config))
    deadline = time.time() + max(5.0, float(config.timeout or 90.0))
    while time.time() < deadline:
        remaining = max(1.0, deadline - time.time())
        try:
            code = (
                fetch_otp_api(config, email, since_ts=since_ts, timeout_cap=remaining)
                if mode == "api"
                else fetch_otp_imap(config, email, since_ts=since_ts)
            )
        except Exception as exc:
            if step:
                step("otp poll", "warn", str(exc)[:120])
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
    if oai_sc:
        values.append(("oai-sc", oai_sc))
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
            if name == "oai-sc" and not str(val or "").strip():
                continue
            try:
                jar.set(name, val, domain=domain, path="/")
            except Exception:
                pass


def _update_oai_sc_cookie(session: Any, oai_sc: str) -> None:
    jar = getattr(session, "cookies", None)
    val = str(oai_sc or "").strip()
    if jar is None or not hasattr(jar, "set") or not val:
        return
    for domain in _COOKIE_DOMAINS:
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


def register_account(config: RegistrationConfig, *, step: Callable | None = None) -> dict[str, Any]:
    from curl_cffi import requests as curl_requests

    def emit(name: str, status: str, detail: str) -> None:
        if step:
            step(name, status, detail)

    email = str(config.email or "").strip()
    if "@" not in email:
        raise ValueError("valid email is required")
    proxies = {"http": config.proxy, "https": config.proxy} if config.proxy else None
    device_id = str(uuid.uuid4())
    session = curl_requests.Session(impersonate="chrome131")
    accept_language, browser_locale = _region_locale_defaults(config.region)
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

        signin = session.post(
            f"{CHATGPT_ORIGIN}/api/auth/signin/openai",
            headers=_chatgpt_api_headers(base_headers, "/api/auth/signin/openai", device_id=device_id),
            json={"csrfToken": csrf, "callbackUrl": CALLBACK_URL, "json": True},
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
        auth_resp = session.get(authorize_url, headers=authorize_headers, proxies=proxies, timeout=30, allow_redirects=True)
        final_url = str(getattr(auth_resp, "url", None) or authorize_url)
        password_flow = "password" in final_url
        emit("authorize", "ok", f"step={'password' if password_flow else 'otp'}")

        navigation_id = _navigation_id_from_html(getattr(auth_resp, "text", ""), config.document_navigation_id)
        auth_base = _auth_navigation_headers(
            base_headers,
            f"{AUTH_ORIGIN}/create-account/password" if password_flow else f"{AUTH_ORIGIN}/",
        )
        auth_base["origin"] = AUTH_ORIGIN

        password_used = ""
        otp_issued_at = time.time()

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

        if password_flow:
            password_used = str(config.password or "").strip() or _gen_password()
            ctx = _proof("username_password_create", f"{AUTH_ORIGIN}/create-account/password", True)
            call_headers = _auth_call_headers(auth_base, navigation_id)
            call_headers.update(ctx["headers"])
            reg = session.post(
                f"{AUTH_ORIGIN}/api/accounts/user/register",
                headers=call_headers,
                json={"password": password_used, "username": email},
                proxies=proxies, timeout=30,
            )
            if reg.status_code not in (200, 302):
                raise RuntimeError(f"user/register failed: HTTP {reg.status_code} {reg.text[:180]}")
            emit("user register", "ok", "password flow")
            ctx = _proof("authorize_continue", f"{AUTH_ORIGIN}/create-account/password", True)
            call_headers = _auth_call_headers(auth_base, navigation_id)
            call_headers.update(ctx["headers"])
            otp_issued_at = time.time()
            otp_send = session.get(
                f"{AUTH_ORIGIN}/api/accounts/email-otp/send",
                headers=call_headers, proxies=proxies, timeout=20,
            )
            if not _ok_send_status(getattr(otp_send, "status_code", 0)):
                raise RuntimeError(f"email-otp/send failed: HTTP {otp_send.status_code} {str(otp_send.text)[:180]}")
        else:
            ctx = _proof("authorize_continue", f"{AUTH_ORIGIN}/", True)
            call_headers = _auth_call_headers(auth_base, navigation_id)
            call_headers.update(ctx["headers"])
            otp_issued_at = time.time()
            otp_send = session.post(
                f"{AUTH_ORIGIN}/api/accounts/passwordless/send-otp",
                headers=call_headers, data=b"", proxies=proxies, timeout=25,
            )
            if not _ok_send_status(getattr(otp_send, "status_code", 0)):
                raise RuntimeError(f"passwordless/send-otp failed: HTTP {otp_send.status_code} {str(otp_send.text)[:180]}")

        code = wait_for_otp(config.mail, email, since_ts=otp_issued_at, step=step)
        if not code:
            raise RuntimeError("OTP timeout")
        validate_flow = str(config.otp_validate_flow or "authorize_continue").strip()
        ctx = _proof(validate_flow, auth_base["referer"], validate_flow == "email_otp_validate")
        call_headers = _auth_call_headers(auth_base, navigation_id)
        call_headers.update(ctx["headers"])
        validate = session.post(
            f"{AUTH_ORIGIN}/api/accounts/email-otp/validate",
            headers=call_headers, json={"code": code}, proxies=proxies, timeout=30, allow_redirects=False,
        )
        if validate.status_code not in (200, 302):
            raise RuntimeError(f"email-otp/validate failed: HTTP {validate.status_code} {validate.text[:180]}")
        emit("otp validated", "ok", f"code={code[:2]}****")

        name = str(config.name or "").strip() or _random_profile()[0]
        ctx = _proof("oauth_create_account", auth_base["referer"], True)
        call_headers = _auth_call_headers(auth_base, navigation_id)
        call_headers.update(ctx["headers"])
        created = session.post(
            f"{AUTH_ORIGIN}/api/accounts/create_account",
            headers=call_headers,
            json={"name": name, "birthdate": str(config.birthdate or "1994-05-20")},
            proxies=proxies, timeout=30,
        )
        if created.status_code != 200:
            raise RuntimeError(f"create_account failed: HTTP {created.status_code} {created.text[:180]}")
        continue_url = str((created.json() or {}).get("continue_url") or "").strip()
        if not continue_url or "code=" not in continue_url:
            raise RuntimeError("create_account returned no continue_url")

        current = continue_url
        for _ in range(6):
            resp = session.get(
                current, headers=_hop_headers(current, base_headers, device_id),
                proxies=proxies, timeout=25, allow_redirects=False,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "")
                if not loc:
                    break
                current = urljoin(current, loc)
                continue
            break
        _, access_token, session_token, sess_status = _poll_session_ready(
            session,
            base_headers=base_headers,
            device_id=device_id,
            proxies=proxies,
        )
        if not access_token:
            raise RuntimeError(f"session missing accessToken: HTTP {sess_status}")
        emit("account created", "ok", f"email={email}; token_len={len(access_token)}")
        out_payload: dict[str, Any] = {
            "success": True,
            "email": email,
            "password": password_used,
            "access_token": access_token,
            "session_token": session_token,
            "proxy": config.proxy,
        }
        if local_pkce_verifier:
            out_payload["pkce_verifier"] = local_pkce_verifier
        return out_payload
    finally:
        session.close()
