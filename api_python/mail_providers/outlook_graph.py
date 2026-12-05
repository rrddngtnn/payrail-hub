"""Microsoft Outlook / Hotmail OAuth2 adapter (Microsoft Graph primary + XOAUTH2 IMAP fallback)."""
from __future__ import annotations

import imaplib
import time
from typing import Any, Callable, Mapping

from .base import (
    HttpRequestFn,
    MailboxHandle,
    NormalizedMessage,
    default_http_request,
    parse_rfc822_message,
    parse_timestamp,
    resolve_bool_option,
    resolve_option,
    synthetic_message_id,
)

DEFAULT_TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
DEFAULT_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
DEFAULT_GRAPH_SCOPE = "https://graph.microsoft.com/Mail.Read offline_access"
DEFAULT_IMAP_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"
DEFAULT_OUTLOOK_IMAP_HOST = "outlook.office365.com"
DEFAULT_OUTLOOK_IMAP_PORT = 993


def _xoauth2_bytes(user: str, access_token: str) -> bytes:
    return f"user={user}\x01auth=Bearer {access_token}\x01\x01".encode("utf-8")


def _graph_address(obj: Any) -> str:
    if not isinstance(obj, dict):
        return str(obj or "").strip()
    ea = obj.get("emailAddress")
    if isinstance(ea, dict):
        addr = str(ea.get("address") or "").strip()
        name = str(ea.get("name") or "").strip()
        if name and addr:
            return f"{name} <{addr}>"
        return addr or name
    return str(obj.get("address") or "").strip()


def _graph_recipients(value: Any) -> str:
    if isinstance(value, list):
        parts = [_graph_address(item) for item in value]
        return ", ".join(p for p in parts if p)
    return _graph_address(value)


class OutlookGraphAdapter:
    """Adapter for Outlook/Hotmail accounts via OAuth2 refresh_token -> Graph API with XOAUTH2 IMAP fallback.

    Required configuration (via ``provider_options`` or env):
    - ``client_id`` / ``PAYRAIL_OUTLOOK_CLIENT_ID``
    - ``refresh_token`` / ``PAYRAIL_OUTLOOK_REFRESH_TOKEN`` (or pre-minted ``mailbox_token`` / access token)
    - Optional: ``client_secret``, ``tenant``/``token_url``, ``graph_base``, ``imap_host``, ``imap_port``,
      ``imap_mailbox``, ``imap_fallback`` (default True).
    """

    name = "outlook_graph"

    def __init__(
        self,
        http_request: HttpRequestFn | None = None,
        imap_factory: Callable[[str, int, float], Any] | None = None,
    ):
        self._http = http_request
        self._imap_factory = imap_factory

    def _request_fn(self) -> HttpRequestFn:
        return self._http or default_http_request

    def _open_imap(self, host: str, port: int, timeout: float) -> Any:
        if self._imap_factory is not None:
            return self._imap_factory(host, port, timeout)
        return imaplib.IMAP4_SSL(host, int(port), timeout=timeout)

    def _token_url(self, options: Mapping[str, Any] | None) -> str:
        explicit = resolve_option(
            options,
            "token_url",
            env_names=("PAYRAIL_OUTLOOK_TOKEN_URL", "OUTLOOK_TOKEN_URL"),
        )
        if explicit:
            return explicit
        tenant = resolve_option(
            options,
            "tenant",
            env_names=("PAYRAIL_OUTLOOK_TENANT", "OUTLOOK_TENANT"),
            default="consumers",
        )
        return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"

    def _graph_base(self, options: Mapping[str, Any] | None) -> str:
        base = resolve_option(
            options,
            "graph_base",
            alt_keys=("api_base", "api_url"),
            env_names=("PAYRAIL_OUTLOOK_GRAPH_BASE", "OUTLOOK_GRAPH_BASE"),
            default=DEFAULT_GRAPH_BASE,
        )
        return base.rstrip("/")

    def exchange_refresh_token(
        self,
        *,
        client_id: str,
        refresh_token: str,
        scope: str,
        token_url: str,
        client_secret: str = "",
        timeout: float = 15.0,
        proxy: str = "",
    ) -> dict[str, Any]:
        if not client_id:
            raise ValueError("outlook_graph requires client_id (or PAYRAIL_OUTLOOK_CLIENT_ID)")
        if not refresh_token:
            raise ValueError("outlook_graph requires refresh_token (or PAYRAIL_OUTLOOK_REFRESH_TOKEN)")
        form: dict[str, str] = {
            "client_id": client_id,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
        if scope:
            form["scope"] = scope
        if client_secret:
            form["client_secret"] = client_secret
        req = self._request_fn()
        resp = req(
            "POST",
            token_url,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data=form,
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"outlook_graph token exchange failed: HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict) or not str(data.get("access_token") or "").strip():
            raise RuntimeError("outlook_graph token exchange returned no access_token")
        return data

    def create_mailbox(
        self,
        *,
        email: str = "",
        options: Mapping[str, Any] | None = None,
    ) -> MailboxHandle:
        opts = dict(options or {})
        target_email = str(email or "").strip() or resolve_option(
            opts,
            "email",
            alt_keys=("imap_user", "user"),
            env_names=("PAYRAIL_OUTLOOK_EMAIL", "OUTLOOK_EMAIL"),
        )
        if not target_email:
            raise ValueError("outlook_graph requires an existing Outlook/Hotmail email address")

        token_url = self._token_url(opts)
        graph_base = self._graph_base(opts)
        client_id = resolve_option(
            opts,
            "client_id",
            env_names=("PAYRAIL_OUTLOOK_CLIENT_ID", "OUTLOOK_CLIENT_ID"),
        )
        client_secret = resolve_option(
            opts,
            "client_secret",
            env_names=("PAYRAIL_OUTLOOK_CLIENT_SECRET", "OUTLOOK_CLIENT_SECRET"),
        )
        refresh_token = resolve_option(
            opts,
            "refresh_token",
            env_names=("PAYRAIL_OUTLOOK_REFRESH_TOKEN", "OUTLOOK_REFRESH_TOKEN"),
        )
        access_token = resolve_option(
            opts,
            "mailbox_token",
            alt_keys=("access_token", "api_key"),
            env_names=("PAYRAIL_OUTLOOK_ACCESS_TOKEN", "OUTLOOK_ACCESS_TOKEN"),
        )
        graph_scope = resolve_option(
            opts,
            "scope",
            env_names=("PAYRAIL_OUTLOOK_SCOPE",),
            default=DEFAULT_GRAPH_SCOPE,
        )

        metadata: dict[str, Any] = {
            "token_url": token_url,
            "graph_base": graph_base,
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "scope": graph_scope,
            "imap_host": resolve_option(
                opts,
                "imap_host",
                env_names=("PAYRAIL_OUTLOOK_IMAP_HOST",),
                default=DEFAULT_OUTLOOK_IMAP_HOST,
            ),
            "imap_port": int(opts.get("imap_port") or DEFAULT_OUTLOOK_IMAP_PORT),
            "imap_mailbox": resolve_option(opts, "imap_mailbox", default="INBOX"),
            "imap_fallback": resolve_bool_option(
                opts,
                "imap_fallback",
                env_names=("PAYRAIL_OUTLOOK_IMAP_FALLBACK",),
                default=True,
            ),
        }

        if not access_token and refresh_token and client_id:
            timeout = float(opts.get("timeout") or 15.0)
            proxy = str(opts.get("proxy") or "").strip()
            try:
                exchanged = self.exchange_refresh_token(
                    client_id=client_id,
                    refresh_token=refresh_token,
                    scope=graph_scope,
                    token_url=token_url,
                    client_secret=client_secret,
                    timeout=timeout,
                    proxy=proxy,
                )
            except RuntimeError:
                # Stock Thunderbird-issued refresh tokens are IMAP-scoped
                # only; a Graph-scope exchange fails with invalid_grant.
                # Retry once with the IMAP scope before giving up.
                if not metadata["imap_fallback"] or graph_scope == DEFAULT_IMAP_SCOPE:
                    raise
                exchanged = self.exchange_refresh_token(
                    client_id=client_id,
                    refresh_token=refresh_token,
                    scope=DEFAULT_IMAP_SCOPE,
                    token_url=token_url,
                    client_secret=client_secret,
                    timeout=timeout,
                    proxy=proxy,
                )
                metadata["scope"] = DEFAULT_IMAP_SCOPE
            access_token = str(exchanged.get("access_token") or "").strip()
            if exchanged.get("refresh_token"):
                metadata["refresh_token"] = str(exchanged["refresh_token"]).strip()
            if exchanged.get("scope"):
                metadata["granted_scope"] = str(exchanged["scope"]).strip()

        return MailboxHandle(
            provider=self.name,
            email=target_email,
            token=access_token,
            metadata=metadata,
        )

    def _fetch_via_graph(
        self,
        handle: MailboxHandle,
        *,
        access_token: str,
        graph_base: str,
        since_ts: float,
        top: int,
        timeout: float,
        proxy: str,
    ) -> tuple[bool, list[NormalizedMessage]]:
        req = self._request_fn()
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        }
        params = {
            "$top": str(max(1, int(top or 10))),
            "$orderby": "receivedDateTime desc",
            "$select": "id,subject,from,toRecipients,receivedDateTime,bodyPreview,body",
        }
        resp = req(
            "GET",
            f"{graph_base}/me/messages",
            headers=headers,
            params=params,
            timeout=timeout,
            proxy=proxy,
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            return False, []

        data = resp.json()
        items = data.get("value") if isinstance(data, dict) else []
        if not isinstance(items, list):
            return True, []

        messages: list[NormalizedMessage] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            received_ts = parse_timestamp(item.get("receivedDateTime"))
            if since_ts and received_ts is not None and received_ts < float(since_ts):
                continue
            sender = _graph_address(item.get("from"))
            recipient = _graph_recipients(item.get("toRecipients")) or handle.email
            subject = str(item.get("subject") or "").strip()
            body_obj = item.get("body") if isinstance(item.get("body"), dict) else {}
            content_type = str(body_obj.get("contentType") or "").strip().lower()
            content = str(body_obj.get("content") or "")
            preview = str(item.get("bodyPreview") or "")
            if content_type == "html":
                html_body = content
                text_body = preview
            else:
                text_body = content or preview
                html_body = ""
            msg_id = (
                str(item.get("id") or "").strip()
                or synthetic_message_id(sender, recipient, subject, received_ts)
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
        return True, messages

    def _fetch_via_imap_xoauth2(
        self,
        handle: MailboxHandle,
        *,
        access_token: str,
        imap_host: str,
        imap_port: int,
        imap_mailbox: str,
        since_ts: float,
        limit: int,
        timeout: float,
    ) -> list[NormalizedMessage]:
        if not handle.email or not access_token:
            return []
        conn = self._open_imap(imap_host, imap_port, timeout)
        try:
            conn.authenticate("XOAUTH2", lambda _challenge: _xoauth2_bytes(handle.email, access_token))
            # OTP/sender mail to fresh Outlook accounts frequently lands in
            # Junk instead of INBOX, so always scan both folders.
            boxes = dict.fromkeys((imap_mailbox or "INBOX", "INBOX", "Junk"))
            criteria = (
                f'(SINCE "{time.strftime("%d-%b-%Y", time.localtime(since_ts - 60))}")'
                if since_ts
                else "ALL"
            )
            messages: list[NormalizedMessage] = []
            seen_ids: set[str] = set()
            for box in boxes:
                try:
                    status, _ = conn.select(box)
                except imaplib.IMAP4.error:
                    continue
                if status != "OK":
                    continue
                fetched = self._fetch_selected_mailbox(
                    conn,
                    handle=handle,
                    criteria=criteria,
                    since_ts=since_ts,
                    limit=limit,
                    box=box,
                )
                for parsed in fetched:
                    if parsed.id in seen_ids:
                        continue
                    seen_ids.add(parsed.id)
                    messages.append(parsed)
            messages.sort(
                key=lambda m: m.received_at if m.received_at is not None else 0.0,
                reverse=True,
            )
            return messages[: max(1, int(limit or 10))]
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def _fetch_selected_mailbox(
        self,
        conn: Any,
        *,
        handle: MailboxHandle,
        criteria: str,
        since_ts: float,
        limit: int,
        box: str,
    ) -> list[NormalizedMessage]:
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
                return []

        raw_ids = (data[0] or b"").split()[-max(1, int(limit or 10)) :]
        messages: list[NormalizedMessage] = []
        for mid in reversed(raw_ids):
            mid_str = mid.decode("ascii", errors="ignore").strip() if isinstance(mid, bytes) else str(mid).strip()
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
            parsed = parse_rfc822_message(
                raw_bytes,
                fallback_id=f"{box}:{mid_str}",
                fallback_recipient=handle.email,
                raw_meta={"imap_uid": mid_str, "transport": "imap_xoauth2", "imap_mailbox": box},
            )
            if since_ts and parsed.received_at is not None and parsed.received_at < float(since_ts):
                continue
            messages.append(parsed)
        return messages

    def fetch_messages(
        self,
        handle: MailboxHandle,
        *,
        since_ts: float = 0.0,
        options: Mapping[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> list[NormalizedMessage]:
        opts = dict(options or {})
        meta = dict(handle.metadata or {})
        proxy = str(opts.get("proxy") or "").strip()
        top = int(opts.get("limit") or opts.get("top") or 10)

        token_url = str(meta.get("token_url") or "") or self._token_url(opts)
        graph_base = str(meta.get("graph_base") or "") or self._graph_base(opts)
        client_id = str(meta.get("client_id") or "") or resolve_option(
            opts,
            "client_id",
            env_names=("PAYRAIL_OUTLOOK_CLIENT_ID", "OUTLOOK_CLIENT_ID"),
        )
        client_secret = str(meta.get("client_secret") or "") or resolve_option(
            opts,
            "client_secret",
            env_names=("PAYRAIL_OUTLOOK_CLIENT_SECRET", "OUTLOOK_CLIENT_SECRET"),
        )
        refresh_token = str(meta.get("refresh_token") or "") or resolve_option(
            opts,
            "refresh_token",
            env_names=("PAYRAIL_OUTLOOK_REFRESH_TOKEN", "OUTLOOK_REFRESH_TOKEN"),
        )
        graph_scope = str(meta.get("scope") or "") or resolve_option(
            opts,
            "scope",
            env_names=("PAYRAIL_OUTLOOK_SCOPE",),
            default=DEFAULT_GRAPH_SCOPE,
        )
        imap_fallback = bool(meta.get("imap_fallback", True))
        if "imap_fallback" in opts:
            imap_fallback = resolve_bool_option(opts, "imap_fallback", default=imap_fallback)

        access_token = str(handle.token or "").strip() or resolve_option(
            opts,
            "mailbox_token",
            alt_keys=("access_token", "api_key"),
            env_names=("PAYRAIL_OUTLOOK_ACCESS_TOKEN", "OUTLOOK_ACCESS_TOKEN"),
        )
        if not access_token and refresh_token and client_id:
            try:
                exchanged = self.exchange_refresh_token(
                    client_id=client_id,
                    refresh_token=refresh_token,
                    scope=graph_scope,
                    token_url=token_url,
                    client_secret=client_secret,
                    timeout=timeout,
                    proxy=proxy,
                )
                access_token = str(exchanged.get("access_token") or "").strip()
            except Exception:
                access_token = ""

        if access_token:
            ok, graph_msgs = self._fetch_via_graph(
                handle,
                access_token=access_token,
                graph_base=graph_base,
                since_ts=since_ts,
                top=top,
                timeout=timeout,
                proxy=proxy,
            )
            if ok:
                return graph_msgs

        if not imap_fallback:
            return []

        imap_token = access_token
        if refresh_token and client_id:
            imap_scope = resolve_option(
                opts,
                "imap_scope",
                env_names=("PAYRAIL_OUTLOOK_IMAP_SCOPE",),
                default=DEFAULT_IMAP_SCOPE,
            )
            try:
                exchanged = self.exchange_refresh_token(
                    client_id=client_id,
                    refresh_token=refresh_token,
                    scope=imap_scope,
                    token_url=token_url,
                    client_secret=client_secret,
                    timeout=timeout,
                    proxy=proxy,
                )
                imap_token = str(exchanged.get("access_token") or "").strip() or imap_token
            except Exception:
                pass

        if not imap_token:
            return []

        imap_host = str(meta.get("imap_host") or "") or resolve_option(
            opts,
            "imap_host",
            env_names=("PAYRAIL_OUTLOOK_IMAP_HOST",),
            default=DEFAULT_OUTLOOK_IMAP_HOST,
        )
        imap_port = int(opts.get("imap_port") or meta.get("imap_port") or DEFAULT_OUTLOOK_IMAP_PORT)
        imap_mailbox = str(opts.get("imap_mailbox") or meta.get("imap_mailbox") or "INBOX")
        return self._fetch_via_imap_xoauth2(
            handle,
            access_token=imap_token,
            imap_host=imap_host,
            imap_port=imap_port,
            imap_mailbox=imap_mailbox,
            since_ts=since_ts,
            limit=top,
            timeout=timeout,
        )
