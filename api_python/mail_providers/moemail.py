"""MoEmail self-hosted temporary email adapter."""
from __future__ import annotations

from typing import Any, Mapping

from .base import (
    HttpRequestFn,
    MailboxHandle,
    NormalizedMessage,
    default_http_request,
    parse_timestamp,
    random_local_part,
    resolve_option,
    synthetic_message_id,
)


def _extract_messages(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("messages", "emails", "items", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


class MoEmailAdapter:
    """Adapter for self-hosted MoEmail OpenAPI endpoints.

    Required configuration (via ``provider_options`` or env):
    - ``api_base`` / ``PAYRAIL_MOEMAIL_API_BASE``: base URL of the MoEmail deployment.
    - ``api_key`` (or ``admin_token``) / ``PAYRAIL_MOEMAIL_API_KEY``: ``X-API-Key`` credential.
    - Optional: ``domain`` / ``PAYRAIL_MOEMAIL_DOMAIN``, ``expiry_time`` (ms, default 3600000),
      ``mailbox_id`` (to attach to an existing mailbox).
    """

    name = "moemail"

    def __init__(self, http_request: HttpRequestFn | None = None):
        self._http = http_request

    def _request_fn(self) -> HttpRequestFn:
        return self._http or default_http_request

    def _api_base(self, options: Mapping[str, Any] | None) -> str:
        base = resolve_option(
            options,
            "api_base",
            alt_keys=("api_url", "base_url"),
            env_names=("PAYRAIL_MOEMAIL_API_BASE", "MOEMAIL_API_BASE"),
        )
        return base.rstrip("/")

    def _api_key(self, options: Mapping[str, Any] | None) -> str:
        return resolve_option(
            options,
            "api_key",
            alt_keys=("admin_token", "mailbox_token"),
            env_names=("PAYRAIL_MOEMAIL_API_KEY", "MOEMAIL_API_KEY"),
        )

    def _headers(self, api_key: str, *, json_content: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if json_content:
            headers["Content-Type"] = "application/json"
        if api_key:
            headers["X-API-Key"] = api_key
        return headers

    def _pick_domain(
        self,
        api_base: str,
        *,
        api_key: str,
        options: Mapping[str, Any] | None,
        timeout: float,
        proxy: str,
    ) -> str:
        configured = resolve_option(
            options,
            "domain",
            env_names=("PAYRAIL_MOEMAIL_DOMAIN", "MOEMAIL_DOMAIN"),
        )
        if configured:
            return configured.lstrip("@")
        req = self._request_fn()
        resp = req(
            "GET",
            f"{api_base}/api/config",
            headers=self._headers(api_key),
            timeout=timeout,
            proxy=proxy,
        )
        if 200 <= resp.status_code < 300:
            data = resp.json()
            if isinstance(data, dict):
                raw_domains = data.get("emailDomains") or data.get("domains") or ""
                if isinstance(raw_domains, list):
                    for d in raw_domains:
                        cand = str(d or "").strip().lstrip("@")
                        if cand:
                            return cand
                elif isinstance(raw_domains, str):
                    for part in raw_domains.split(","):
                        cand = part.strip().lstrip("@")
                        if cand:
                            return cand
        raise ValueError("moemail requires domain (via provider_options.domain, PAYRAIL_MOEMAIL_DOMAIN, or /api/config)")

    def _find_existing_mailbox_id(
        self,
        api_base: str,
        *,
        api_key: str,
        email: str,
        timeout: float,
        proxy: str,
    ) -> str:
        req = self._request_fn()
        resp = req(
            "GET",
            f"{api_base}/api/emails",
            headers=self._headers(api_key),
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            return ""
        data = resp.json()
        entries: list[dict[str, Any]] = []
        if isinstance(data, list):
            entries = [e for e in data if isinstance(e, dict)]
        elif isinstance(data, dict):
            for key in ("emails", "items", "data"):
                val = data.get(key)
                if isinstance(val, list):
                    entries = [e for e in val if isinstance(e, dict)]
                    break
        target = str(email or "").strip().lower()
        for entry in entries:
            addr = str(entry.get("address") or entry.get("email") or "").strip().lower()
            if addr == target:
                return str(entry.get("id") or "").strip()
        return ""

    def create_mailbox(
        self,
        *,
        email: str = "",
        options: Mapping[str, Any] | None = None,
    ) -> MailboxHandle:
        opts = dict(options or {})
        api_base = self._api_base(opts)
        if not api_base:
            raise ValueError("moemail requires api_base (or PAYRAIL_MOEMAIL_API_BASE)")
        api_key = self._api_key(opts)
        if not api_key:
            raise ValueError("moemail requires api_key (or PAYRAIL_MOEMAIL_API_KEY)")

        timeout = float(opts.get("timeout") or 15.0)
        proxy = str(opts.get("proxy") or "").strip()

        existing_id = resolve_option(
            opts,
            "mailbox_id",
            alt_keys=("email_id", "account_id"),
            env_names=("PAYRAIL_MOEMAIL_MAILBOX_ID",),
        )
        if existing_id:
            return MailboxHandle(
                provider=self.name,
                email=str(email or "").strip(),
                token=api_key,
                account_id=existing_id,
                metadata={"api_base": api_base, "attached": True},
            )

        raw_email = str(email or "").strip()
        if "@" in raw_email:
            local_part, email_domain = raw_email.split("@", 1)
            local_part = local_part.strip()
            domain = resolve_option(opts, "domain", env_names=("PAYRAIL_MOEMAIL_DOMAIN", "MOEMAIL_DOMAIN")).lstrip("@") or email_domain.strip()
        else:
            local_part = raw_email or random_local_part(resolve_option(opts, "prefix", default="pr"))
            domain = self._pick_domain(api_base, api_key=api_key, options=opts, timeout=timeout, proxy=proxy)

        expiry_time = int(opts.get("expiry_time") or 3600000)
        payload = {
            "name": local_part,
            "expiryTime": expiry_time,
            "domain": domain,
        }
        req = self._request_fn()
        resp = req(
            "POST",
            f"{api_base}/api/emails/generate",
            headers=self._headers(api_key, json_content=True),
            json_body=payload,
            timeout=timeout,
            proxy=proxy,
        )
        if 200 <= resp.status_code < 300:
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("moemail /api/emails/generate returned non-object JSON")
            email_id = str(data.get("id") or "").strip()
            address = str(data.get("email") or data.get("address") or f"{local_part}@{domain}").strip()
            if not email_id:
                raise RuntimeError("moemail /api/emails/generate returned no mailbox id")
            return MailboxHandle(
                provider=self.name,
                email=address,
                token=api_key,
                account_id=email_id,
                metadata={"api_base": api_base, "domain": domain},
            )

        if resp.status_code in (409, 422) and raw_email:
            found_id = self._find_existing_mailbox_id(
                api_base,
                api_key=api_key,
                email=raw_email,
                timeout=timeout,
                proxy=proxy,
            )
            if found_id:
                return MailboxHandle(
                    provider=self.name,
                    email=raw_email,
                    token=api_key,
                    account_id=found_id,
                    metadata={"api_base": api_base, "domain": domain, "attached": True},
                )

        raise RuntimeError(f"moemail /api/emails/generate failed: HTTP {resp.status_code}")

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
        api_key = str(handle.token or "").strip() or self._api_key(opts)
        if not api_base or not api_key:
            return []

        proxy = str(opts.get("proxy") or "").strip()
        mailbox_id = str(handle.account_id or "").strip() or resolve_option(
            opts,
            "mailbox_id",
            alt_keys=("email_id", "account_id"),
            env_names=("PAYRAIL_MOEMAIL_MAILBOX_ID",),
        )
        if not mailbox_id and handle.email:
            mailbox_id = self._find_existing_mailbox_id(
                api_base,
                api_key=api_key,
                email=handle.email,
                timeout=timeout,
                proxy=proxy,
            )
        if not mailbox_id:
            return []

        req = self._request_fn()
        headers = self._headers(api_key)
        list_resp = req(
            "GET",
            f"{api_base}/api/emails/{mailbox_id}",
            headers=headers,
            timeout=timeout,
            proxy=proxy,
        )
        if list_resp.status_code < 200 or list_resp.status_code >= 300:
            return []

        raw_messages = _extract_messages(list_resp.json())
        messages: list[NormalizedMessage] = []
        for item in raw_messages:
            msg_id = str(item.get("id") or "").strip()
            received_ts = parse_timestamp(
                item.get("received_at") or item.get("receivedAt") or item.get("created_at") or item.get("createdAt")
            )
            if since_ts and received_ts is not None and received_ts < float(since_ts):
                continue

            detail: dict[str, Any] = dict(item)
            has_body = bool(item.get("content") or item.get("text") or item.get("html"))
            if msg_id and not has_body:
                det_resp = req(
                    "GET",
                    f"{api_base}/api/emails/{mailbox_id}/{msg_id}",
                    headers=headers,
                    timeout=timeout,
                    proxy=proxy,
                )
                if 200 <= det_resp.status_code < 300:
                    parsed = det_resp.json()
                    if isinstance(parsed, dict):
                        detail = parsed.get("message") if isinstance(parsed.get("message"), dict) else parsed

            sender = str(detail.get("from_address") or detail.get("from") or detail.get("sender") or "").strip()
            recipient = str(detail.get("to_address") or detail.get("to") or handle.email or "").strip()
            subject = str(detail.get("subject") or "").strip()
            text_body = str(detail.get("content") or detail.get("text") or "")
            html_body = str(detail.get("html") or "")
            final_ts = parse_timestamp(
                detail.get("received_at") or detail.get("receivedAt") or detail.get("created_at") or detail.get("createdAt")
            ) or received_ts
            if since_ts and final_ts is not None and final_ts < float(since_ts):
                continue
            resolved_id = msg_id or synthetic_message_id(sender, recipient, subject, final_ts)
            messages.append(
                NormalizedMessage(
                    id=resolved_id,
                    sender=sender,
                    recipient=recipient,
                    subject=subject,
                    text=text_body,
                    html=html_body,
                    received_at=final_ts,
                    raw=detail,
                )
            )
        return messages
