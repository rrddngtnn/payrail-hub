"""Local SMTP catch-all sink adapters for Mailpit and MailHog."""
from __future__ import annotations

from typing import Any, Mapping

from .base import (
    HttpRequestFn,
    MailboxHandle,
    NormalizedMessage,
    default_http_request,
    encode_basic_auth,
    parse_timestamp,
    random_local_part,
    resolve_option,
    synthetic_message_id,
)

DEFAULT_LOCAL_SINK_API_BASE = "http://127.0.0.1:8025"


def _mailpit_addr(obj: Any) -> str:
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        addr = str(obj.get("Address") or obj.get("address") or "").strip()
        name = str(obj.get("Name") or obj.get("name") or "").strip()
        if name and addr:
            return f"{name} <{addr}>"
        return addr or name
    if isinstance(obj, list):
        parts = [_mailpit_addr(item) for item in obj]
        return ", ".join(p for p in parts if p)
    return ""


def _mailhog_path(obj: Any) -> str:
    if not isinstance(obj, dict):
        return str(obj or "").strip()
    mailbox = str(obj.get("Mailbox") or "").strip()
    domain = str(obj.get("Domain") or "").strip()
    if mailbox and domain:
        return f"{mailbox}@{domain}"
    return mailbox or domain


def _mailhog_header(headers: Mapping[str, Any], name: str) -> str:
    for key, val in headers.items():
        if str(key).lower() == name.lower():
            if isinstance(val, list) and val:
                return str(val[0] or "").strip()
            return str(val or "").strip()
    return ""


def _matches_recipient(recipient_text: str, target_email: str) -> bool:
    needle = str(target_email or "").strip().lower()
    if not needle:
        return True
    return needle in str(recipient_text or "").lower()


class LocalSinkAdapter:
    """Adapter supporting both Mailpit (v1 API) and MailHog (v2 API) local SMTP sinks.

    ``sink_type`` (or canonical alias ``mailpit`` / ``mailhog``) selects backend:
    - ``mailpit``: ``GET /api/v1/search`` (or ``/api/v1/messages``) + ``GET /api/v1/message/{id}``
    - ``mailhog``: ``GET /api/v2/search`` (or ``/api/v2/messages``)
    - ``auto`` (default for ``local_sink``): tries Mailpit first, falls back to MailHog on 404/non-2xx.
    """

    name = "local_sink"

    def __init__(
        self,
        http_request: HttpRequestFn | None = None,
        *,
        sink_type: str = "auto",
        name: str | None = None,
    ):
        self._http = http_request
        self._default_sink_type = str(sink_type or "auto").strip().lower()
        if name:
            self.name = name

    def _request_fn(self) -> HttpRequestFn:
        return self._http or default_http_request

    def _api_base(self, options: Mapping[str, Any] | None) -> str:
        base = resolve_option(
            options,
            "api_base",
            alt_keys=("api_url", "base_url"),
            env_names=("PAYRAIL_LOCAL_SINK_API_BASE", "PAYRAIL_MAILPIT_API_BASE", "PAYRAIL_MAILHOG_API_BASE"),
            default=DEFAULT_LOCAL_SINK_API_BASE,
        )
        return base.rstrip("/")

    def _headers(self, options: Mapping[str, Any] | None) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        basic_auth = resolve_option(
            options,
            "basic_auth",
            env_names=("PAYRAIL_LOCAL_SINK_BASIC_AUTH", "PAYRAIL_MAILPIT_BASIC_AUTH"),
        )
        if basic_auth:
            headers["Authorization"] = encode_basic_auth(basic_auth)
        else:
            api_key = resolve_option(options, "api_key", alt_keys=("mailbox_token",))
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def create_mailbox(
        self,
        *,
        email: str = "",
        options: Mapping[str, Any] | None = None,
    ) -> MailboxHandle:
        opts = dict(options or {})
        api_base = self._api_base(opts)
        sink_type = resolve_option(
            opts,
            "sink_type",
            env_names=("PAYRAIL_LOCAL_SINK_TYPE",),
            default=self._default_sink_type,
        ).lower()
        domain = resolve_option(
            opts,
            "domain",
            env_names=("PAYRAIL_LOCAL_SINK_DOMAIN",),
            default="local.test",
        ).lstrip("@")

        target_email = str(email or "").strip()
        if not target_email:
            prefix = resolve_option(opts, "prefix", default="sink")
            target_email = f"{random_local_part(prefix)}@{domain}"
        elif "@" not in target_email:
            target_email = f"{target_email}@{domain}"

        return MailboxHandle(
            provider=self.name,
            email=target_email,
            metadata={"api_base": api_base, "sink_type": sink_type},
        )

    def _fetch_mailpit(
        self,
        handle: MailboxHandle,
        *,
        api_base: str,
        headers: dict[str, str],
        since_ts: float,
        limit: int,
        timeout: float,
        proxy: str,
    ) -> tuple[bool, list[NormalizedMessage]]:
        req = self._request_fn()
        if handle.email:
            list_resp = req(
                "GET",
                f"{api_base}/api/v1/search",
                headers=headers,
                params={"query": f"to:{handle.email}", "limit": limit},
                timeout=timeout,
                proxy=proxy,
            )
        else:
            list_resp = req(
                "GET",
                f"{api_base}/api/v1/messages",
                headers=headers,
                params={"limit": limit},
                timeout=timeout,
                proxy=proxy,
            )
        if list_resp.status_code < 200 or list_resp.status_code >= 300:
            return False, []

        data = list_resp.json()
        raw_msgs = data.get("messages") if isinstance(data, dict) else []
        if not isinstance(raw_msgs, list):
            return True, []

        messages: list[NormalizedMessage] = []
        for summary in raw_msgs:
            if not isinstance(summary, dict):
                continue
            msg_id = str(summary.get("ID") or summary.get("id") or "").strip()
            created_ts = parse_timestamp(summary.get("Created") or summary.get("Date"))
            if since_ts and created_ts is not None and created_ts < float(since_ts):
                continue

            detail: dict[str, Any] = dict(summary)
            if msg_id:
                det_resp = req(
                    "GET",
                    f"{api_base}/api/v1/message/{msg_id}",
                    headers=headers,
                    timeout=timeout,
                    proxy=proxy,
                )
                if 200 <= det_resp.status_code < 300:
                    parsed = det_resp.json()
                    if isinstance(parsed, dict):
                        detail = parsed

            sender = _mailpit_addr(detail.get("From"))
            recipient = _mailpit_addr(detail.get("To")) or handle.email
            if handle.email and not _matches_recipient(recipient, handle.email):
                continue
            subject = str(detail.get("Subject") or "").strip()
            text_body = str(detail.get("Text") or detail.get("Snippet") or "")
            html_body = str(detail.get("HTML") or "")
            received_ts = parse_timestamp(detail.get("Date") or detail.get("Created")) or created_ts
            if since_ts and received_ts is not None and received_ts < float(since_ts):
                continue
            resolved_id = msg_id or synthetic_message_id(sender, recipient, subject, received_ts)
            messages.append(
                NormalizedMessage(
                    id=resolved_id,
                    sender=sender,
                    recipient=recipient,
                    subject=subject,
                    text=text_body,
                    html=html_body,
                    received_at=received_ts,
                    raw=detail,
                )
            )
        return True, messages

    def _fetch_mailhog(
        self,
        handle: MailboxHandle,
        *,
        api_base: str,
        headers: dict[str, str],
        since_ts: float,
        limit: int,
        timeout: float,
        proxy: str,
    ) -> tuple[bool, list[NormalizedMessage]]:
        req = self._request_fn()
        if handle.email:
            list_resp = req(
                "GET",
                f"{api_base}/api/v2/search",
                headers=headers,
                params={"kind": "to", "query": handle.email, "limit": limit},
                timeout=timeout,
                proxy=proxy,
            )
        else:
            list_resp = req(
                "GET",
                f"{api_base}/api/v2/messages",
                headers=headers,
                params={"limit": limit},
                timeout=timeout,
                proxy=proxy,
            )
        if list_resp.status_code < 200 or list_resp.status_code >= 300:
            return False, []

        data = list_resp.json()
        raw_items = data.get("items") if isinstance(data, dict) else []
        if not isinstance(raw_items, list):
            return True, []

        messages: list[NormalizedMessage] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            msg_id = str(item.get("ID") or item.get("id") or "").strip()
            created_ts = parse_timestamp(item.get("Created"))
            if since_ts and created_ts is not None and created_ts < float(since_ts):
                continue

            content = item.get("Content") if isinstance(item.get("Content"), dict) else {}
            hdrs = content.get("Headers") if isinstance(content.get("Headers"), dict) else {}
            sender = _mailhog_header(hdrs, "From") or _mailhog_path(item.get("From"))
            to_list = item.get("To")
            if isinstance(to_list, list) and to_list:
                recipient = ", ".join(_mailhog_path(entry) for entry in to_list if entry)
            else:
                recipient = _mailhog_header(hdrs, "To") or handle.email
            if handle.email and not _matches_recipient(recipient, handle.email):
                continue
            subject = _mailhog_header(hdrs, "Subject")

            text_parts: list[str] = []
            html_parts: list[str] = []
            mime = item.get("MIME") if isinstance(item.get("MIME"), dict) else {}
            parts = mime.get("Parts") if isinstance(mime.get("Parts"), list) else []
            if parts:
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    part_hdrs = part.get("Headers") if isinstance(part.get("Headers"), dict) else {}
                    ctype = _mailhog_header(part_hdrs, "Content-Type").lower()
                    body = str(part.get("Body") or "")
                    if "text/html" in ctype:
                        html_parts.append(body)
                    elif body:
                        text_parts.append(body)
            else:
                body = str(content.get("Body") or "")
                ctype = _mailhog_header(hdrs, "Content-Type").lower()
                if "text/html" in ctype:
                    html_parts.append(body)
                else:
                    text_parts.append(body)

            text_body = "\n".join(p for p in text_parts if p)
            html_body = "\n".join(p for p in html_parts if p)
            received_ts = created_ts or parse_timestamp(_mailhog_header(hdrs, "Date"))
            if since_ts and received_ts is not None and received_ts < float(since_ts):
                continue
            resolved_id = msg_id or synthetic_message_id(sender, recipient, subject, received_ts)
            messages.append(
                NormalizedMessage(
                    id=resolved_id,
                    sender=sender,
                    recipient=recipient,
                    subject=subject,
                    text=text_body,
                    html=html_body,
                    received_at=received_ts,
                    raw=item,
                )
            )
        return True, messages

    def fetch_messages(
        self,
        handle: MailboxHandle,
        *,
        since_ts: float = 0.0,
        options: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> list[NormalizedMessage]:
        opts = dict(options or {})
        api_base = str(handle.metadata.get("api_base") or "").strip() or self._api_base(opts)
        sink_type = (
            resolve_option(opts, "sink_type", env_names=("PAYRAIL_LOCAL_SINK_TYPE",))
            or str(handle.metadata.get("sink_type") or self._default_sink_type or "auto")
        ).strip().lower()
        headers = self._headers(opts)
        proxy = str(opts.get("proxy") or "").strip()
        limit = int(opts.get("limit") or 20)

        if sink_type == "mailhog":
            ok, msgs = self._fetch_mailhog(
                handle,
                api_base=api_base,
                headers=headers,
                since_ts=since_ts,
                limit=limit,
                timeout=timeout,
                proxy=proxy,
            )
            return msgs if ok else []

        ok, msgs = self._fetch_mailpit(
            handle,
            api_base=api_base,
            headers=headers,
            since_ts=since_ts,
            limit=limit,
            timeout=timeout,
            proxy=proxy,
        )
        if ok or sink_type == "mailpit":
            return msgs

        ok_hog, msgs_hog = self._fetch_mailhog(
            handle,
            api_base=api_base,
            headers=headers,
            since_ts=since_ts,
            limit=limit,
            timeout=timeout,
            proxy=proxy,
        )
        return msgs_hog if ok_hog else []
