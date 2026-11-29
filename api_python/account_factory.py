"""Protocol account provisioning for PayRail Hub.

Creates a ChatGPT account over HTTP (no browser rendering), waits for the email
OTP from a manual value, an HTTP hook, or an IMAP mailbox, then captures the
resulting ``accessToken`` via the next-auth callback. Intended to be chained
straight into the existing precheck/extraction engine.
"""
from __future__ import annotations

import imaplib
import json
import random
import re
import string
import threading
import time
import uuid
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

AUTH_ORIGIN = "https://auth.openai.com"
CHATGPT_ORIGIN = "https://chatgpt.com"
CALLBACK_URL = f"{CHATGPT_ORIGIN}/api/auth/callback/openai"
CLIENT_ID = "app_X8zY6vW2pQ9tR3dE7nK1jL5gH"
SCOPE = "openid email profile offline_access model.request model.read organization.read organization.write"

_OTP_RE = re.compile(r"\b(\d{6})\b")
_IGNORED_CODE_KEYS = frozenset({
    "id", "message_id", "msgid", "status", "status_code", "timestamp", "created_at",
    "updated_at", "received_at", "receivedDateTime", "port", "count", "total", "code_id",
})
_CODE_KEYS = (
    "verification_code", "verificationcode", "verify_code", "verifycode", "mail_code",
    "mailcode", "otp", "one_time_code", "onetimecode", "code",
)
_TEXT_KEYS = (
    "bodyPreview", "text_content", "html_content", "content", "text", "html", "raw", "body", "message",
)
_FIRST_NAMES = ("Aarav", "Dewi", "Lars", "Maya", "Rizky", "Sanne", "Arjun", "Linh", "Noah", "Priya")
_LAST_NAMES = ("Sharma", "Santoso", "Jansen", "Nguyen", "Patel", "Wijaya", "Visser", "Kumar", "Hartono", "Silva")
_LAST_SENTINEL_CONTEXT = threading.local()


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


def _find_code(
    value: Any,
    *,
    excluded: tuple[str, ...] = (),
    baseline: str = "",
    _ignore_keys: bool = True,
) -> str:
    if isinstance(value, str):
        for match in _OTP_RE.finditer(value):
            allowed = _code_allowed(match.group(1), excluded=excluded, baseline=baseline)
            if allowed:
                return allowed
        return ""
    if isinstance(value, dict):
        for key, item in value.items():
            if _ignore_keys and str(key).strip().lower() in _IGNORED_CODE_KEYS:
                continue
            found = _find_code(
                item, excluded=excluded, baseline=baseline, _ignore_keys=_ignore_keys,
            )
            if found:
                return found
        return ""
    if isinstance(value, (list, tuple)):
        for item in value:
            found = _find_code(
                item, excluded=excluded, baseline=baseline, _ignore_keys=_ignore_keys,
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
        typ, data = b"", []
        if hasattr(conn, "uid"):
            try:
                typ, data = conn.uid("SEARCH", None, criteria)
            except Exception:
                typ, data = "", []
        if typ != "OK" or not data or not data[0]:
            typ, data = conn.search(None, criteria)
        if typ != "OK" or not data or not data[0]:
            typ, data = conn.search(None, "ALL")
        ids = (data[0] or b"").split()[-20:]
        for mid in reversed(ids):
            msg_data = None
            if hasattr(conn, "uid"):
                try:
                    st, fetched = conn.uid("FETCH", mid, "(BODY.PEEK[])")
                    if st == "OK":
                        msg_data = fetched
                except Exception:
                    msg_data = None
            if not msg_data:
                st, msg_data = conn.fetch(mid, "(RFC822)")
                if st != "OK":
                    continue
            if not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = BytesParser(policy=policy.default).parsebytes(msg_data[0][1])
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
    }


def fetch_otp_api(config: MailConfig, email: str, *, since_ts: float = 0.0) -> str:
    if not config.api_url:
        return ""
    from curl_cffi import requests as curl_requests

    headers = {"Accept": "application/json", "Content-Type": "application/json"}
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
    if config.api_wait_ms:
        params.setdefault("wait_ms", int(config.api_wait_ms))

    body = json.dumps({"email": email, "to": email, **params}).encode()
    session = curl_requests.Session()
    try:
        if config.api_method.upper() == "GET":
            resp = session.get(config.api_url, headers=headers, params=params, timeout=15)
        else:
            resp = session.post(config.api_url, headers=headers, data=body, timeout=15)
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
        try:
            code = (
                fetch_otp_api(config, email, since_ts=since_ts)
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
        time.sleep(3.0)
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
    _LAST_SENTINEL_CONTEXT.ctx = context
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
    for domain in (".openai.com", "chatgpt.com", ".auth.openai.com", "auth.openai.com"):
        for name, val in values:
            try:
                jar.set(name, val, domain=domain, path="/")
            except Exception:
                pass


def _auth_call_headers(base: dict[str, str], navigation_id: str) -> dict[str, str]:
    hdrs = dict(base)
    for key in ("oai-device-id", "oai-session-id"):
        hdrs.pop(key, None)
    hdrs["x-access-flow-invocation-id"] = str(uuid.uuid4())
    hdrs["x-openai-document-navigation-id"] = str(navigation_id or uuid.uuid4())
    trace_id = uuid.uuid4().hex
    parent_id = uuid.uuid4().hex[:16]
    hdrs["x-datadog-trace-id"] = str(int(trace_id, 16) & 0x7FFFFFFFFFFFFFFF)
    hdrs["x-datadog-parent-id"] = str(int(parent_id, 16) & 0x7FFFFFFFFFFFFFFF)
    hdrs["x-datadog-origin"] = "rum"
    hdrs["x-datadog-sampling-priority"] = "1"
    hdrs["traceparent"] = f"00-{trace_id}-{parent_id}-01"
    hdrs["tracestate"] = "dd=s:1;o:rum"
    return hdrs


def _navigation_id_from_html(text: str, override: str = "") -> str:
    if str(override or "").strip():
        return str(override).strip()
    match = re.search(r'(?:documentNavigationId|navigationId)["\']?\s*[:=]\s*["\']([^"\']+)', str(text or ""), re.I)
    return str(match.group(1)).strip() if match else str(uuid.uuid4())


def register_account(config: RegistrationConfig, *, step: Callable | None = None) -> dict[str, Any]:
    from curl_cffi import requests as curl_requests

    def emit(name: str, status: str, detail: str) -> None:
        if step:
            step(name, status, detail)

    email = str(config.email or "").strip()
    if "@" not in email:
        raise ValueError("valid email is required")
    password = str(config.password or "").strip() or _gen_password()
    proxies = {"http": config.proxy, "https": config.proxy} if config.proxy else None
    device_id = str(uuid.uuid4())
    session = curl_requests.Session(impersonate="chrome131")
    headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-US,en;q=0.9",
        "origin": CHATGPT_ORIGIN,
        "referer": f"{CHATGPT_ORIGIN}/auth/login",
        "user-agent": session.headers.get("User-Agent") or "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36",
        "oai-device-id": device_id,
        "x-openai-target-path": "/api/auth/csrf",
        "x-openai-target-route": "/api/auth/csrf",
    }

    try:
        emit("warmup", "ok", f"email={email.split('@')[0]}***")
        session.get(f"{CHATGPT_ORIGIN}/auth/login", headers=headers, proxies=proxies, timeout=20)
        csrf_headers = dict(headers)
        csrf_headers["x-openai-target-path"] = "/api/auth/csrf"
        csrf_headers["x-openai-target-route"] = "/api/auth/csrf"
        csrf_resp = session.get(f"{CHATGPT_ORIGIN}/api/auth/csrf", headers=csrf_headers, proxies=proxies, timeout=20)
        csrf = str((csrf_resp.json() or {}).get("csrfToken") or "").strip()
        if not csrf:
            raise RuntimeError("csrf token missing")

        signin_headers = dict(headers)
        signin_headers["x-openai-target-path"] = "/api/auth/signin/openai"
        signin_headers["x-openai-target-route"] = "/api/auth/signin/openai"
        signin = session.post(
            f"{CHATGPT_ORIGIN}/api/auth/signin/openai",
            headers=signin_headers,
            json={"csrfToken": csrf, "callbackUrl": CALLBACK_URL, "json": True},
            proxies=proxies,
            timeout=25,
            allow_redirects=False,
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

        verifier, challenge = _pkce()
        parsed = urlparse(auth_url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query.update({
            "client_id": CLIENT_ID,
            "redirect_uri": CALLBACK_URL,
            "response_type": "code",
            "scope": SCOPE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "login_hint": email,
            "screen_hint": "signup",
        })
        authorize_url = urlunparse(parsed._replace(query=urlencode(query)))
        auth_headers = dict(headers)
        auth_headers["referer"] = f"{CHATGPT_ORIGIN}/"
        auth_resp = session.get(authorize_url, headers=auth_headers, proxies=proxies, timeout=30, allow_redirects=True)
        final_url = str(getattr(auth_resp, "url", None) or authorize_url)
        password_flow = "password" in final_url
        emit("authorize", "ok", f"step={'password' if password_flow else 'otp'}")

        navigation_id = _navigation_id_from_html(getattr(auth_resp, "text", ""), config.document_navigation_id)
        auth_base = dict(headers)
        auth_base["origin"] = AUTH_ORIGIN
        auth_base.pop("x-openai-target-path", None)
        auth_base.pop("x-openai-target-route", None)
        auth_base.pop("oai-device-id", None)
        auth_base["referer"] = f"{AUTH_ORIGIN}/create-account/password" if password_flow else f"{AUTH_ORIGIN}/"

        if password_flow:
            proof = _sentinel(
                session, device_id, "username_password_create", config.proxy,
                user_agent=headers["user-agent"], accept_language=headers["accept-language"],
                page_url=f"{AUTH_ORIGIN}/create-account/password",
            )
            _seed_cookies(session, config, device_id, getattr(_LAST_SENTINEL_CONTEXT, "ctx", {}).get("oai_sc", ""))
            call_headers = _auth_call_headers(auth_base, navigation_id)
            call_headers.update(proof)
            reg = session.post(
                f"{AUTH_ORIGIN}/api/accounts/user/register",
                headers=call_headers,
                json={"password": password, "username": email},
                proxies=proxies,
                timeout=30,
            )
            if reg.status_code not in (200, 302):
                raise RuntimeError(f"user/register failed: HTTP {reg.status_code} {reg.text[:180]}")
            emit("user register", "ok", "password flow")
            otp_issued_at = time.time()
            call_headers = _auth_call_headers(auth_base, navigation_id)
            call_headers.update(proof)
            session.get(f"{AUTH_ORIGIN}/api/accounts/email-otp/send", headers=call_headers, proxies=proxies, timeout=20)
        else:
            proof = _sentinel(
                session, device_id, "authorize_continue", config.proxy,
                user_agent=headers["user-agent"], accept_language=headers["accept-language"],
                page_url=f"{AUTH_ORIGIN}/",
            )
            _seed_cookies(session, config, device_id, getattr(_LAST_SENTINEL_CONTEXT, "ctx", {}).get("oai_sc", ""))
            otp_issued_at = time.time()
            call_headers = _auth_call_headers(auth_base, navigation_id)
            call_headers.update(proof)
            session.post(
                f"{AUTH_ORIGIN}/api/accounts/passwordless/send-otp",
                headers=call_headers,
                data=b"",
                proxies=proxies,
                timeout=25,
            )

        code = wait_for_otp(config.mail, email, since_ts=otp_issued_at, step=step)
        if not code:
            raise RuntimeError("OTP timeout")
        proof = _sentinel(
            session, device_id, str(config.otp_validate_flow or "authorize_continue"), config.proxy,
            user_agent=headers["user-agent"], accept_language=headers["accept-language"],
            page_url=auth_base["referer"],
        )
        _seed_cookies(session, config, device_id, getattr(_LAST_SENTINEL_CONTEXT, "ctx", {}).get("oai_sc", ""))
        call_headers = _auth_call_headers(auth_base, navigation_id)
        call_headers.update(proof)
        validate = session.post(
            f"{AUTH_ORIGIN}/api/accounts/email-otp/validate",
            headers=call_headers,
            json={"code": code},
            proxies=proxies,
            timeout=30,
            allow_redirects=False,
        )
        if validate.status_code not in (200, 302):
            raise RuntimeError(f"email-otp/validate failed: HTTP {validate.status_code} {validate.text[:180]}")
        emit("otp validated", "ok", f"code={code[:2]}****")

        name = str(config.name or "").strip() or _random_profile()[0]
        proof = _sentinel(
            session, device_id, "oauth_create_account", config.proxy,
            user_agent=headers["user-agent"], accept_language=headers["accept-language"],
            page_url=auth_base["referer"],
        )
        _seed_cookies(session, config, device_id, getattr(_LAST_SENTINEL_CONTEXT, "ctx", {}).get("oai_sc", ""))
        call_headers = _auth_call_headers(auth_base, navigation_id)
        call_headers.update(proof)
        created = session.post(
            f"{AUTH_ORIGIN}/api/accounts/create_account",
            headers=call_headers,
            json={"name": name, "birthdate": str(config.birthdate or "1994-05-20")},
            proxies=proxies,
            timeout=30,
        )
        if created.status_code != 200:
            raise RuntimeError(f"create_account failed: HTTP {created.status_code} {created.text[:180]}")
        continue_url = str((created.json() or {}).get("continue_url") or "").strip()
        if not continue_url or "code=" not in continue_url:
            raise RuntimeError("create_account returned no continue_url")

        current = continue_url
        callback_headers = dict(headers)
        callback_headers["x-openai-target-path"] = "/api/auth/callback/openai"
        callback_headers["x-openai-target-route"] = "/api/auth/callback/openai"
        for _ in range(6):
            resp = session.get(current, headers=callback_headers, proxies=proxies, timeout=25, allow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "")
                if not loc:
                    break
                current = loc if loc.startswith("http") else f"{CHATGPT_ORIGIN}{loc}"
                continue
            break
        session_headers = dict(headers)
        session_headers["x-openai-target-path"] = "/api/auth/session"
        session_headers["x-openai-target-route"] = "/api/auth/session"
        sess = session.get(f"{CHATGPT_ORIGIN}/api/auth/session", headers=session_headers, proxies=proxies, timeout=25)
        data = sess.json() if sess.status_code == 200 else {}
        access_token = str((data or {}).get("accessToken") or "").strip()
        if not access_token:
            raise RuntimeError(f"session missing accessToken: HTTP {sess.status_code}")
        emit("account created", "ok", f"email={email}; token_len={len(access_token)}")
        return {
            "success": True,
            "email": email,
            "password": password,
            "access_token": access_token,
            "session_token": str((data or {}).get("sessionToken") or ""),
            "proxy": config.proxy,
        }
    finally:
        session.close()
