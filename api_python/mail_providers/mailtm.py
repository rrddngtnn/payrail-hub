"""mail.tm / mail.gw Hydra JSON-LD mailbox adapter."""
from __future__ import annotations

from typing import Any, Mapping

from .base import (
    HttpRequestFn,
    MailboxHandle,
    NormalizedMessage,
    default_http_request,
    parse_timestamp,
    random_local_part,
    random_password,
    resolve_option,
    synthetic_message_id,
)

DEFAULT_MAILTM_API_BASE = "https://api.mail.tm"


def _extract_members(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("hydra:member", "member", "items", "messages", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _format_address(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        addr = str(value.get("address") or value.get("email") or "").strip()
        name = str(value.get("name") or "").strip()
        if name and addr:
            return f"{name} <{addr}>"
        return addr or name
    if isinstance(value, list):
        parts = [_format_address(item) for item in value]
        return ", ".join(p for p in parts if p)
    return ""


def _join_body(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(str(item) for item in value if item is not None)
    return ""


class MailTmAdapter:
    """Adapter for mail.tm (and Hydra-compatible mail.gw) APIs."""

    name = "mailtm"

    def __init__(self, http_request: HttpRequestFn | None = None):
        self._http = http_request

    def _request_fn(self) -> HttpRequestFn:
        return self._http or default_http_request

    def _api_base(self, options: Mapping[str, Any] | None) -> str:
        base = resolve_option(
            options,
            "api_base",
            alt_keys=("api_url", "base_url"),
            env_names=("PAYRAIL_MAILTM_API_BASE", "MAILTM_API_BASE"),
            default=DEFAULT_MAILTM_API_BASE,
        )
        return base.rstrip("/")

    def _pick_domain(
        self,
        api_base: str,
        *,
        options: Mapping[str, Any] | None,
        timeout: float,
        proxy: str,
    ) -> str:
        configured = resolve_option(
            options,
            "domain",
            env_names=("PAYRAIL_MAILTM_DOMAIN", "MAILTM_DOMAIN"),
        )
        if configured:
            return configured.lstrip("@")
        req = self._request_fn()
        resp = req(
            "GET",
            f"{api_base}/domains",
            headers={"Accept": "application/json"},
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"mailtm /domains failed: HTTP {resp.status_code}")
        members = _extract_members(resp.json())
        for item in members:
            domain = str(item.get("domain") or "").strip()
            is_active = item.get("isActive", True)
            is_private = item.get("isPrivate", False)
            if domain and is_active and not is_private:
                return domain
        for item in members:
            domain = str(item.get("domain") or "").strip()
            if domain:
                return domain
        raise RuntimeError("mailtm /domains returned no usable domain")

    def _fetch_token(
        self,
        api_base: str,
        *,
        email: str,
        password: str,
        timeout: float,
        proxy: str,
    ) -> str:
        req = self._request_fn()
        resp = req(
            "POST",
            f"{api_base}/token",
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            json_body={"address": email, "password": password},
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"mailtm /token failed: HTTP {resp.status_code}")
        data = resp.json()
        token = str((data if isinstance(data, dict) else {}).get("token") or "").strip()
        if not token:
            raise RuntimeError("mailtm /token returned no token")
        return token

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
            alt_keys=("token", "api_key"),
            env_names=("PAYRAIL_MAILTM_TOKEN", "MAILTM_TOKEN"),
        )
        target_email = str(email or "").strip()
        password = resolve_option(
            opts,
            "password",
            alt_keys=("mailbox_password",),
            env_names=("PAYRAIL_MAILTM_PASSWORD", "MAILTM_PASSWORD"),
        )

        # Attach to an existing mailbox when caller supplies an explicit JWT token
        if target_email and existing_token:
            return MailboxHandle(
                provider=self.name,
                email=target_email,
                token=existing_token,
                password=password,
                metadata={"api_base": api_base, "attached": True},
            )

        if not target_email:
            domain = self._pick_domain(api_base, options=opts, timeout=timeout, proxy=proxy)
            prefix = resolve_option(opts, "prefix", default="pr")
            target_email = f"{random_local_part(prefix)}@{domain}"
        elif "@" not in target_email:
            domain = self._pick_domain(api_base, options=opts, timeout=timeout, proxy=proxy)
            target_email = f"{target_email}@{domain}"

        if not password:
            password = random_password(16)

        req = self._request_fn()
        resp = req(
            "POST",
            f"{api_base}/accounts",
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            json_body={"address": target_email, "password": password},
            timeout=timeout,
            proxy=proxy,
        )
        account_id = ""
        if 200 <= resp.status_code < 300:
            created = resp.json()
            if isinstance(created, dict):
                account_id = str(created.get("id") or "").strip()
                target_email = str(created.get("address") or target_email).strip()
        elif resp.status_code not in (409, 422):
            raise RuntimeError(f"mailtm /accounts failed: HTTP {resp.status_code}")

        token = self._fetch_token(
            api_base,
            email=target_email,
            password=password,
            timeout=timeout,
            proxy=proxy,
        )
        return MailboxHandle(
            provider=self.name,
            email=target_email,
            token=token,
            account_id=account_id,
            password=password,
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
            alt_keys=("token", "api_key"),
            env_names=("PAYRAIL_MAILTM_TOKEN", "MAILTM_TOKEN"),
        )
        if not token:
            password = handle.password or resolve_option(
                opts,
                "password",
                alt_keys=("mailbox_password",),
                env_names=("PAYRAIL_MAILTM_PASSWORD", "MAILTM_PASSWORD"),
            )
            if handle.email and password:
                token = self._fetch_token(
                    api_base,
                    email=handle.email,
                    password=password,
                    timeout=timeout,
                    proxy=proxy,
                )
        if not token:
            return []

        req = self._request_fn()
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        list_resp = req(
            "GET",
            f"{api_base}/messages",
            headers=headers,
            timeout=timeout,
            proxy=proxy,
        )
        if list_resp.status_code < 200 or list_resp.status_code >= 300:
            return []

        summaries = _extract_members(list_resp.json())
        messages: list[NormalizedMessage] = []
        for summary in summaries:
            msg_id = str(summary.get("id") or summary.get("msgid") or "").strip()
            created_ts = parse_timestamp(summary.get("createdAt") or summary.get("updatedAt"))
            if since_ts and created_ts is not None and created_ts < float(since_ts):
                continue

            detail: dict[str, Any] = dict(summary)
            if msg_id:
                det_resp = req(
                    "GET",
                    f"{api_base}/messages/{msg_id}",
                    headers=headers,
                    timeout=timeout,
                    proxy=proxy,
                )
                if 200 <= det_resp.status_code < 300:
                    parsed_detail = det_resp.json()
                    if isinstance(parsed_detail, dict):
                        detail = parsed_detail

            sender = _format_address(detail.get("from"))
            recipient = _format_address(detail.get("to")) or handle.email
            subject = str(detail.get("subject") or "").strip()
            text_body = _join_body(detail.get("text")) or str(detail.get("intro") or "")
            html_body = _join_body(detail.get("html"))
            received_ts = parse_timestamp(detail.get("createdAt") or detail.get("updatedAt")) or created_ts
            if since_ts and received_ts is not None and received_ts < float(since_ts):
                continue

            resolved_id = (
                str(detail.get("id") or detail.get("msgid") or msg_id).strip()
                or synthetic_message_id(sender, recipient, subject, received_ts)
            )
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
        return messages
