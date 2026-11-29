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
_FIRST_NAMES = ("Aarav", "Dewi", "Lars", "Maya", "Rizky", "Sanne", "Arjun", "Linh", "Noah", "Priya")
_LAST_NAMES = ("Sharma", "Santoso", "Jansen", "Nguyen", "Patel", "Wijaya", "Visser", "Kumar", "Hartono", "Silva")


@dataclass(frozen=True)
class MailConfig:
    mode: str = "manual"          # manual | api | imap
    otp: str = ""
    api_url: str = ""
    api_method: str = "POST"
    api_key: str = ""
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


def _find_code(value: Any) -> str:
    if isinstance(value, str):
        m = _OTP_RE.search(value)
        return m.group(1) if m else ""
    if isinstance(value, dict):
        for item in value.values():
            found = _find_code(item)
            if found:
                return found
    if isinstance(value, list):
        for item in value:
            found = _find_code(item)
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
        typ, data = conn.search(None, criteria)
        if typ != "OK" or not data or not data[0]:
            typ, data = conn.search(None, "ALL")
        ids = (data[0] or b"").split()[-20:]
        for mid in reversed(ids):
            typ, msg_data = conn.fetch(mid, "(RFC822)")
            if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = BytesParser(policy=policy.default).parsebytes(msg_data[0][1])
            payload = msg.get_body(preferencelist=("plain", "html"))
            text = payload.get_content() if payload is not None else ""
            code = _find_code(str(text))
            if code:
                return code
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return ""


def fetch_otp_api(config: MailConfig, email: str) -> str:
    if not config.api_url:
        return ""
    from curl_cffi import requests as curl_requests

    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    body = json.dumps({"email": email, "to": email}).encode()
    session = curl_requests.Session()
    try:
        if config.api_method.upper() == "GET":
            resp = session.get(config.api_url, headers=headers, params={"email": email}, timeout=15)
        else:
            resp = session.post(config.api_url, headers=headers, data=body, timeout=15)
        raw = resp.text or ""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = raw
        return _find_code(data)
    finally:
        session.close()


def wait_for_otp(config: MailConfig, email: str, *, since_ts: float, step: Callable | None = None) -> str:
    mode = (config.mode or "manual").strip().lower()
    if mode == "manual":
        return _find_code(config.otp)
    deadline = time.time() + max(5.0, float(config.timeout or 90.0))
    while time.time() < deadline:
        try:
            code = fetch_otp_api(config, email) if mode == "api" else fetch_otp_imap(config, email, since_ts=since_ts)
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


def _sentinel(
    session: Any,
    device_id: str,
    flow: str,
    proxy: str,
    *,
    user_agent: str = "",
    language: str = "",
    accept_language: str = "",
) -> dict[str, str]:
    try:
        try:
            from .sentinel_quickjs import get_sentinel_token_via_quickjs
        except ImportError:
            from sentinel_quickjs import get_sentinel_token_via_quickjs
        token = get_sentinel_token_via_quickjs(
            session,
            device_id,
            flow=flow,
            page_url=f"{AUTH_ORIGIN}/",
            proxy=proxy,
            user_agent=user_agent,
            language=language,
            accept_language=accept_language,
        )
        if token:
            return {"OpenAI-Sentinel-Token": token, "OAI-Telemetry": "[1,null]"}
    except Exception:
        pass
    return {}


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
    }

    try:
        emit("warmup", "ok", f"email={email.split('@')[0]}***")
        session.get(f"{CHATGPT_ORIGIN}/auth/login", headers=headers, proxies=proxies, timeout=20)
        csrf_resp = session.get(f"{CHATGPT_ORIGIN}/api/auth/csrf", headers=headers, proxies=proxies, timeout=20)
        csrf = str((csrf_resp.json() or {}).get("csrfToken") or "").strip()
        if not csrf:
            raise RuntimeError("csrf token missing")

        signin = session.post(
            f"{CHATGPT_ORIGIN}/api/auth/signin/openai",
            headers=headers,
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
        emit("authorize", "ok", f"step={'password' if 'password' in final_url else 'otp'}")

        auth_headers["origin"] = AUTH_ORIGIN
        auth_headers["referer"] = f"{AUTH_ORIGIN}/create-account/password"
        auth_headers.update(
            _sentinel(
                session,
                device_id,
                "username_password_create",
                config.proxy,
                user_agent=headers["user-agent"],
                accept_language=headers["accept-language"],
            )
        )
        if "password" in final_url:
            reg = session.post(
                f"{AUTH_ORIGIN}/api/accounts/user/register",
                headers=auth_headers,
                json={"password": password, "username": email},
                proxies=proxies,
                timeout=30,
            )
            if reg.status_code not in (200, 302):
                raise RuntimeError(f"user/register failed: HTTP {reg.status_code} {reg.text[:180]}")
            emit("user register", "ok", "password flow")
        otp_issued_at = time.time()
        session.get(f"{AUTH_ORIGIN}/api/accounts/email-otp/send", headers=auth_headers, proxies=proxies, timeout=20)

        code = wait_for_otp(config.mail, email, since_ts=otp_issued_at, step=step)
        if not code:
            raise RuntimeError("OTP timeout")
        auth_headers.update(
            _sentinel(
                session,
                device_id,
                "email_otp_validate",
                config.proxy,
                user_agent=headers["user-agent"],
                accept_language=headers["accept-language"],
            )
        )
        validate = session.post(
            f"{AUTH_ORIGIN}/api/accounts/email-otp/validate",
            headers=auth_headers,
            json={"code": code},
            proxies=proxies,
            timeout=30,
            allow_redirects=False,
        )
        if validate.status_code not in (200, 302):
            raise RuntimeError(f"email-otp/validate failed: HTTP {validate.status_code} {validate.text[:180]}")
        emit("otp validated", "ok", f"code={code[:2]}****")

        name = str(config.name or "").strip() or _random_profile()[0]
        auth_headers.update(
            _sentinel(
                session,
                device_id,
                "create_account",
                config.proxy,
                user_agent=headers["user-agent"],
                accept_language=headers["accept-language"],
            )
        )
        created = session.post(
            f"{AUTH_ORIGIN}/api/accounts/create_account",
            headers=auth_headers,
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
        for _ in range(6):
            resp = session.get(current, headers={**headers, "referer": CHATGPT_ORIGIN}, proxies=proxies, timeout=25, allow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "")
                if not loc:
                    break
                current = loc if loc.startswith("http") else f"{CHATGPT_ORIGIN}{loc}"
                continue
            break
        sess = session.get(f"{CHATGPT_ORIGIN}/api/auth/session", headers=headers, proxies=proxies, timeout=25)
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
