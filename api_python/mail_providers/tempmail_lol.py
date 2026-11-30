"""TempMail.lol v2 mailbox adapter."""
from __future__ import annotations

from typing import Any, Mapping

from .base import (
    HttpRequestFn,
    MailboxHandle,
    NormalizedMessage,
    default_http_request,
    parse_timestamp,
    resolve_bool_option,
    resolve_option,
    synthetic_message_id,
)

DEFAULT_TEMPMAIL_LOL_API_BASE = "https://api.tempmail.lol/v2"


class TempMailLolAdapter:
    """Adapter for TempMail.lol v2 API (inbox/create and inbox?token=...)."""

    name = "tempmail_lol"

    def __init__(self, http_request: HttpRequestFn | None = None):
        self._http = http_request

    def _request_fn(self) -> HttpRequestFn:
        return self._http or default_http_request

    def _api_base(self, options: Mapping[str, Any] | None) -> str:
        base = resolve_option(
            options,
            "api_base",
            alt_keys=("api_url", "base_url"),
            env_names=("PAYRAIL_TEMPMAIL_LOL_API_BASE", "TEMPMAIL_LOL_API_BASE"),
            default=DEFAULT_TEMPMAIL_LOL_API_BASE,
        )
        return base.rstrip("/")

    def create_mailbox(
        self,
        *,
        email: str = "",
        options: Mapping[str, Any] | None = None,
    ) -> MailboxHandle:
        opts = dict(options or {})
        api_base = self._api_base(opts)
        timeout = float(opts.get("timeout") or 15.0)
        proxy = str(opts.get("proxy") or "").strip()

        existing_token = resolve_option(
            opts,
            "mailbox_token",
            alt_keys=("token",),
            env_names=("PAYRAIL_TEMPMAIL_LOL_TOKEN", "TEMPMAIL_LOL_TOKEN"),
        )
        if existing_token:
            return MailboxHandle(
                provider=self.name,
                email=str(email or "").strip(),
                token=existing_token,
                metadata={"api_base": api_base, "attached": True},
            )

        payload: dict[str, Any] = {}
        domain = resolve_option(
            opts,
            "domain",
            env_names=("PAYRAIL_TEMPMAIL_LOL_DOMAIN", "TEMPMAIL_LOL_DOMAIN"),
        )
        if domain:
            payload["domain"] = domain.lstrip("@")
        prefix = resolve_option(opts, "prefix")
        if not prefix and email:
            prefix = str(email).split("@", 1)[0].strip()
        if prefix:
            payload["prefix"] = prefix
        if resolve_bool_option(opts, "community", default=False):
            payload["community"] = True

        api_key = resolve_option(
            opts,
            "api_key",
            env_names=("PAYRAIL_TEMPMAIL_LOL_API_KEY", "TEMPMAIL_LOL_API_KEY"),
        )
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = self._request_fn()
        resp = req(
            "POST",
            f"{api_base}/inbox/create",
            headers=headers,
            json_body=payload,
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"tempmail_lol /inbox/create failed: HTTP {resp.status_code}")

        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("tempmail_lol /inbox/create returned non-object JSON")
        address = str(data.get("address") or email or "").strip()
        token = str(data.get("token") or "").strip()
        if not address or not token:
            raise RuntimeError("tempmail_lol /inbox/create missing address or token")
        return MailboxHandle(
            provider=self.name,
            email=address,
            token=token,
            metadata={"api_base": api_base},
        )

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
        proxy = str(opts.get("proxy") or "").strip()
        token = str(handle.token or "").strip() or resolve_option(
            opts,
            "mailbox_token",
            alt_keys=("token",),
            env_names=("PAYRAIL_TEMPMAIL_LOL_TOKEN", "TEMPMAIL_LOL_TOKEN"),
        )
        if not token:
            return []

        api_key = resolve_option(
            opts,
            "api_key",
            env_names=("PAYRAIL_TEMPMAIL_LOL_API_KEY", "TEMPMAIL_LOL_API_KEY"),
        )
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = self._request_fn()
        resp = req(
            "GET",
            f"{api_base}/inbox",
            headers=headers,
            params={"token": token},
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            return []

        data = resp.json()
        if not isinstance(data, dict):
            return []
        if data.get("expired") is True:
            return []
        raw_emails = data.get("emails")
        if not isinstance(raw_emails, list):
            return []

        messages: list[NormalizedMessage] = []
        for item in raw_emails:
            if not isinstance(item, dict):
                continue
            received_ts = parse_timestamp(item.get("date") or item.get("received_at") or item.get("created_at"))
            if since_ts and received_ts is not None and received_ts < float(since_ts):
                continue
            sender = str(item.get("from") or item.get("sender") or "").strip()
            recipient = str(item.get("to") or handle.email or "").strip()
            subject = str(item.get("subject") or "").strip()
            text_body = str(item.get("body") or item.get("text") or "")
            html_body = str(item.get("html") or "")
            msg_id = (
                str(item.get("id") or item.get("message_id") or "").strip()
                or synthetic_message_id(sender, recipient, subject, received_ts, text_body[:64])
            )
            messages.append(
                NormalizedMessage(
                    id=msg_id,
                    sender=sender,
                    recipient=recipient,
                    subject=subject,
                    text=text_body,
                    html=html_body,
                    received_at=received_ts,
                    raw=item,
                )
            )
        return messages
