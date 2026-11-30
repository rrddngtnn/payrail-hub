"""Base types, HTTP/MIME helpers, and registry for pluggable mailbox adapters."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import string
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping, Protocol, runtime_checkable


@dataclass(frozen=True)
class NormalizedMessage:
    """Provider-agnostic representation of an email message."""

    id: str
    sender: str = ""
    recipient: str = ""
    subject: str = ""
    text: str = ""
    html: str = ""
    received_at: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "from": self.sender,
            "to": self.recipient,
            "subject": self.subject,
            "text": self.text,
            "html": self.html,
            "received_at": self.received_at,
        }


@dataclass(frozen=True)
class MailboxHandle:
    """Handle to a provisioned or attached mailbox for a specific adapter."""

    provider: str
    email: str
    token: str = ""
    account_id: str = ""
    password: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HttpResponse:
    """Minimal normalized HTTP response returned by adapter transports."""

    status_code: int
    text: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        if not self.text:
            return {}
        return json.loads(self.text)


HttpRequestFn = Callable[..., HttpResponse]


@runtime_checkable
class MailboxAdapter(Protocol):
    """Protocol implemented by every leaf mailbox provider adapter."""

    name: str

    def create_mailbox(
        self,
        *,
        email: str = "",
        options: Mapping[str, Any] | None = None,
    ) -> MailboxHandle:
        """Provision a new mailbox or attach to an existing one."""
        ...

    def fetch_messages(
        self,
        handle: MailboxHandle,
        *,
        since_ts: float = 0.0,
        options: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> list[NormalizedMessage]:
        """Fetch and normalize messages for the given mailbox handle."""
        ...


_REGISTRY: dict[str, MailboxAdapter] = {}
_CANONICAL_NAMES: set[str] = set()


def _norm_name(name: str) -> str:
    return str(name or "").strip().lower()


def register_adapter(
    adapter: MailboxAdapter,
    *,
    aliases: tuple[str, ...] = (),
) -> MailboxAdapter:
    """Register a mailbox adapter under its canonical name and optional aliases."""
    canonical = _norm_name(adapter.name)
    if not canonical:
        raise ValueError("adapter.name must be non-empty")
    _REGISTRY[canonical] = adapter
    _CANONICAL_NAMES.add(canonical)
    for alias in aliases:
        norm = _norm_name(alias)
        if norm:
            _REGISTRY[norm] = adapter
    return adapter


def get_adapter(name: str) -> MailboxAdapter | None:
    """Look up a registered adapter by canonical name or alias."""
    return _REGISTRY.get(_norm_name(name))


def list_adapters() -> list[str]:
    """Return sorted canonical names of registered adapters."""
    return sorted(_CANONICAL_NAMES)


def is_registered_adapter(name: str) -> bool:
    """Return True if ``name`` resolves to a registered mailbox adapter."""
    return get_adapter(name) is not None


def resolve_option(
    options: Mapping[str, Any] | None,
    key: str,
    *,
    alt_keys: tuple[str, ...] = (),
    env_names: tuple[str, ...] = (),
    default: str = "",
) -> str:
    """Resolve a string option from explicit options, alternate keys, env vars, or default."""
    opts = options or {}
    for candidate in (key, *alt_keys):
        if candidate in opts and opts[candidate] not in (None, ""):
            val = str(opts[candidate]).strip()
            if val:
                return val
    for env_name in env_names:
        val = str(os.environ.get(env_name, "") or "").strip()
        if val:
            return val
    return default


def resolve_bool_option(
    options: Mapping[str, Any] | None,
    key: str,
    *,
    env_names: tuple[str, ...] = (),
    default: bool = False,
) -> bool:
    opts = options or {}
    if key in opts and opts[key] is not None and opts[key] != "":
        raw = opts[key]
        if isinstance(raw, bool):
            return raw
        low = str(raw).strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    for env_name in env_names:
        low = str(os.environ.get(env_name, "") or "").strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def encode_basic_auth(basic_auth: str) -> str:
    """Encode ``user:pass`` into a Basic Authorization header value (idempotent)."""
    raw = str(basic_auth or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("basic "):
        return raw
    encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def random_local_part(prefix: str = "pr", length: int = 10) -> str:
    """Generate a URL- and email-safe random local part."""
    clean_prefix = "".join(ch for ch in str(prefix or "").lower() if ch.isalnum() or ch in "._-")
    alphabet = string.ascii_lowercase + string.digits
    suffix = "".join(secrets.choice(alphabet) for _ in range(max(4, int(length))))
    return f"{clean_prefix}{suffix}" if clean_prefix else suffix


def random_password(length: int = 16) -> str:
    """Generate a random password suitable for temporary mailbox accounts."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(max(12, int(length))))


def synthetic_message_id(*parts: Any) -> str:
    """Create a deterministic message ID when a provider omits an explicit ID."""
    joined = "|".join(str(p or "") for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:20]


def parse_timestamp(value: Any) -> float | None:
    """Parse ISO-8601, RFC 2822, or epoch (sec/ms) timestamps into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        return ts / 1000.0 if ts > 1e11 else ts
    raw = str(value).strip()
    if not raw:
        return None
    try:
        num = float(raw)
        if num > 0:
            return num / 1000.0 if num > 1e11 else num
    except ValueError:
        pass
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except (TypeError, ValueError, IndexError):
        pass
    return None


def parse_rfc822_message(
    raw_email: bytes | str,
    *,
    fallback_id: str = "",
    fallback_recipient: str = "",
    fallback_received_at: float | None = None,
    raw_meta: dict[str, Any] | None = None,
) -> NormalizedMessage:
    """Parse raw RFC822 MIME content into a NormalizedMessage."""
    raw_bytes = raw_email.encode("utf-8", errors="replace") if isinstance(raw_email, str) else bytes(raw_email)
    msg = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    msg_id = str(msg.get("Message-ID", "") or "").strip().strip("<>") or str(fallback_id or "").strip()
    sender = str(msg.get("From", "") or "").strip()
    recipient = str(msg.get("To", "") or "").strip() or str(fallback_recipient or "").strip()
    subject = str(msg.get("Subject", "") or "").strip()
    received_at = parse_timestamp(str(msg.get("Date", "") or "")) or fallback_received_at

    text_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            disp = str(part.get_content_disposition() or "").lower()
            if disp == "attachment":
                continue
            ctype = str(part.get_content_type() or "").lower()
            try:
                content = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True)
                content = payload.decode("utf-8", errors="replace") if isinstance(payload, (bytes, bytearray)) else ""
            if not isinstance(content, str):
                continue
            if ctype == "text/plain":
                text_parts.append(content)
            elif ctype == "text/html":
                html_parts.append(content)
    else:
        ctype = str(msg.get_content_type() or "text/plain").lower()
        try:
            content = msg.get_content()
        except Exception:
            payload = msg.get_payload(decode=True)
            content = payload.decode("utf-8", errors="replace") if isinstance(payload, (bytes, bytearray)) else ""
        if isinstance(content, str):
            if ctype == "text/html":
                html_parts.append(content)
            else:
                text_parts.append(content)

    text_body = "\n".join(p for p in text_parts if p).strip()
    html_body = "\n".join(p for p in html_parts if p).strip()
    if not msg_id:
        msg_id = synthetic_message_id(sender, recipient, subject, received_at, text_body[:64])

    return NormalizedMessage(
        id=msg_id,
        sender=sender,
        recipient=recipient,
        subject=subject,
        text=text_body,
        html=html_body,
        received_at=received_at,
        raw=dict(raw_meta or {}),
    )


def default_http_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    json_body: Any = None,
    data: Any = None,
    timeout: float = 15.0,
    proxy: str = "",
) -> HttpResponse:
    """Execute an HTTP request using curl_cffi.requests.Session."""
    from curl_cffi import requests as curl_requests

    proxies = {"http": proxy, "https": proxy} if proxy else None
    session = curl_requests.Session()
    try:
        req_kwargs: dict[str, Any] = {
            "headers": dict(headers or {}),
            "timeout": float(timeout or 15.0),
        }
        if params:
            req_kwargs["params"] = dict(params)
        if json_body is not None:
            req_kwargs["json"] = json_body
        if data is not None:
            req_kwargs["data"] = data
        if proxies is not None:
            req_kwargs["proxies"] = proxies

        verb = str(method or "GET").strip().upper()
        if hasattr(session, "request"):
            resp = session.request(verb, url, **req_kwargs)
        elif verb == "POST":
            resp = session.post(url, **req_kwargs)
        else:
            resp = session.get(url, **req_kwargs)

        raw_headers = getattr(resp, "headers", None) or {}
        norm_headers = {str(k).lower(): str(v) for k, v in raw_headers.items()} if hasattr(raw_headers, "items") else {}
        return HttpResponse(
            status_code=int(getattr(resp, "status_code", 0) or 0),
            text=str(getattr(resp, "text", "") or ""),
            headers=norm_headers,
        )
    finally:
        if hasattr(session, "close"):
            session.close()
