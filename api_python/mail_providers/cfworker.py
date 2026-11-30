"""Cloudflare Worker Temp Email (dreamhunter2333 / cf-worker-temp-email) adapter."""
from __future__ import annotations

from typing import Any, Mapping

from .base import (
    HttpRequestFn,
    MailboxHandle,
    NormalizedMessage,
    default_http_request,
    encode_basic_auth,
    parse_rfc822_message,
    parse_timestamp,
    random_local_part,
    resolve_option,
    synthetic_message_id,
)


def _extract_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("results", "mails", "messages", "items", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


class CfWorkerAdapter:
    """Adapter for self-hosted Cloudflare Email Routing Worker temp-mail APIs.

    Required configuration (via ``provider_options`` or env):
    - ``api_base`` / ``PAYRAIL_CFWORKER_API_BASE``: base URL of the deployed Worker.
    - ``admin_token`` / ``PAYRAIL_CFWORKER_ADMIN_TOKEN`` (for ``/admin/new_address``), or
      ``mailbox_token`` / ``PAYRAIL_CFWORKER_MAILBOX_TOKEN`` (existing address JWT).
    - ``domain`` / ``PAYRAIL_CFWORKER_DOMAIN`` (when generating a new address without full email).
    """

    name = "cfworker"

    def __init__(self, http_request: HttpRequestFn | None = None):
        self._http = http_request

    def _request_fn(self) -> HttpRequestFn:
        return self._http or default_http_request

    def _api_base(self, options: Mapping[str, Any] | None) -> str:
        base = resolve_option(
            options,
            "api_base",
            alt_keys=("api_url", "base_url"),
            env_names=("PAYRAIL_CFWORKER_API_BASE", "CFWORKER_API_BASE"),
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
        if not api_base:
            raise ValueError("cfworker requires api_base (or PAYRAIL_CFWORKER_API_BASE)")

        timeout = float(opts.get("timeout") or 15.0)
        proxy = str(opts.get("proxy") or "").strip()

        mailbox_token = resolve_option(
            opts,
            "mailbox_token",
            alt_keys=("jwt", "token"),
            env_names=("PAYRAIL_CFWORKER_MAILBOX_TOKEN", "CFWORKER_MAILBOX_TOKEN"),
        )
        if mailbox_token:
            return MailboxHandle(
                provider=self.name,
                email=str(email or "").strip(),
                token=mailbox_token,
                metadata={"api_base": api_base, "attached": True},
            )

        admin_token = resolve_option(
            opts,
            "admin_token",
            alt_keys=("admin_auth", "api_key"),
            env_names=("PAYRAIL_CFWORKER_ADMIN_TOKEN", "CFWORKER_ADMIN_TOKEN"),
        )
        domain = resolve_option(
            opts,
            "domain",
            env_names=("PAYRAIL_CFWORKER_DOMAIN", "CFWORKER_DOMAIN"),
        ).lstrip("@")

        raw_email = str(email or "").strip()
        if "@" in raw_email:
            local_part, email_domain = raw_email.split("@", 1)
            local_part = local_part.strip()
            domain = domain or email_domain.strip()
        else:
            local_part = raw_email or random_local_part(resolve_option(opts, "prefix", default="pr"))

        if not domain:
            raise ValueError("cfworker requires domain (or full email) to provision a mailbox")

        payload: dict[str, Any] = {
            "enablePrefix": bool(opts.get("enable_prefix", False)),
            "name": local_part,
            "domain": domain,
        }
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        basic_auth = resolve_option(
            opts,
            "basic_auth",
            env_names=("PAYRAIL_CFWORKER_BASIC_AUTH", "CFWORKER_BASIC_AUTH"),
        )
        if basic_auth:
            headers["Authorization"] = encode_basic_auth(basic_auth)
        if admin_token:
            headers["x-admin-auth"] = admin_token
            endpoint = f"{api_base}/admin/new_address"
        else:
            custom_auth = resolve_option(
                opts,
                "custom_auth",
                env_names=("PAYRAIL_CFWORKER_CUSTOM_AUTH", "CFWORKER_CUSTOM_AUTH"),
            )
            if custom_auth:
                headers["x-custom-auth"] = custom_auth
            endpoint = f"{api_base}/api/new_address"

        req = self._request_fn()
        resp = req(
            "POST",
            endpoint,
            headers=headers,
            json_body=payload,
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"cfworker new_address failed: HTTP {resp.status_code}")

        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("cfworker new_address returned non-object JSON")
        address = str(data.get("address") or f"{local_part}@{domain}").strip()
        jwt_token = str(data.get("jwt") or data.get("token") or "").strip()
        if not jwt_token:
            raise RuntimeError("cfworker new_address returned no jwt token")

        return MailboxHandle(
            provider=self.name,
            email=address,
            token=jwt_token,
            metadata={"api_base": api_base, "domain": domain},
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
        if not api_base:
            return []
        token = str(handle.token or "").strip() or resolve_option(
            opts,
            "mailbox_token",
            alt_keys=("jwt", "token"),
            env_names=("PAYRAIL_CFWORKER_MAILBOX_TOKEN", "CFWORKER_MAILBOX_TOKEN"),
        )
        if not token:
            return []

        proxy = str(opts.get("proxy") or "").strip()
        limit = int(opts.get("limit") or 20)
        offset = int(opts.get("offset") or 0)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        req = self._request_fn()
        list_resp = req(
            "GET",
            f"{api_base}/api/mails",
            headers=headers,
            params={"limit": limit, "offset": offset},
            timeout=timeout,
            proxy=proxy,
        )
        if list_resp.status_code < 200 or list_resp.status_code >= 300:
            return []

        items = _extract_list(list_resp.json())
        messages: list[NormalizedMessage] = []
        for item in items:
            mail_id = str(item.get("id") or "").strip()
            created_ts = parse_timestamp(item.get("created_at") or item.get("createdAt") or item.get("date"))
            if since_ts and created_ts is not None and created_ts < float(since_ts):
                continue

            detail: dict[str, Any] = dict(item)
            has_body = bool(item.get("raw") or item.get("text") or item.get("html") or item.get("content"))
            if mail_id and not has_body:
                det_resp = req(
                    "GET",
                    f"{api_base}/api/mail/{mail_id}",
                    headers=headers,
                    timeout=timeout,
                    proxy=proxy,
                )
                if 200 <= det_resp.status_code < 300:
                    parsed = det_resp.json()
                    if isinstance(parsed, dict):
                        detail = parsed

            raw_mime = detail.get("raw")
            if isinstance(raw_mime, str) and raw_mime.strip():
                msg = parse_rfc822_message(
                    raw_mime,
                    fallback_id=mail_id,
                    fallback_recipient=str(detail.get("address") or handle.email or "").strip(),
                    fallback_received_at=created_ts,
                    raw_meta=detail,
                )
                if since_ts and msg.received_at is not None and msg.received_at < float(since_ts):
                    continue
                messages.append(msg)
                continue

            sender = str(detail.get("source") or detail.get("from") or detail.get("sender") or "").strip()
            recipient = str(detail.get("address") or detail.get("to") or handle.email or "").strip()
            subject = str(detail.get("subject") or "").strip()
            text_body = str(detail.get("text") or detail.get("content") or "")
            html_body = str(detail.get("html") or "")
            received_ts = parse_timestamp(detail.get("created_at") or detail.get("createdAt")) or created_ts
            if since_ts and received_ts is not None and received_ts < float(since_ts):
                continue
            resolved_id = mail_id or synthetic_message_id(sender, recipient, subject, received_ts)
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
