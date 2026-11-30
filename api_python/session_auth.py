"""Pure session token, cookie reassembly, and JWT claim parsing helpers.

Zero network I/O, HTTP client, database, or extraction engine dependencies.
Kept as a pure leaf module so callers can normalize tokens and decode JWT
claims without importing the payment extraction engine.
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any

SESSION_COOKIE_NAMES = ('__Secure-next-auth.session-token', 'next-auth.session-token')


def _looks_like_jwt(val: str) -> bool:
    s = str(val or '').strip()
    return len(s) >= 30 and s.count('.') >= 2 and not any(c in s for c in ' \t\r\n;=')


def normalize_access_token(raw: str) -> str:
    text = str(raw or '').strip()
    if text.lower().startswith('bearer '):
        text = text[7:].strip()
    if not text:
        return ''
    if text.startswith('"') and text.endswith('"'):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return ''
        if isinstance(parsed, str):
            return normalize_access_token(parsed)
    if text.startswith('{') or text.startswith('['):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return ''
        return _find_token(data) or ''
    if re.search(r'(?:^|[;\s])(?:__Secure-)?next-auth\.session-token(?:\.\d+)?=', text):
        return ''
    return text


def _reassemble_chunked_session_cookies(items: list[tuple[str, str]]) -> str:
    by_base: dict[str, dict[int, str]] = {}
    for raw_name, raw_val in items:
        name = str(raw_name or '').strip()
        val = str(raw_val or '').strip()
        if not name or not val:
            continue
        for base in SESSION_COOKIE_NAMES:
            if name == base:
                return val
            prefix = f'{base}.'
            if name.startswith(prefix):
                suffix = name[len(prefix):]
                if suffix.isdigit():
                    by_base.setdefault(base, {})[int(suffix)] = val
    for base in SESSION_COOKIE_NAMES:
        chunks = by_base.get(base)
        if chunks:
            return ''.join(chunks[idx] for idx in sorted(chunks))
    return ''


def _find_session_token_in_obj(value: Any) -> str:
    if isinstance(value, dict):
        name = str(value.get('name') or '').strip()
        if name in SESSION_COOKIE_NAMES:
            val = str(value.get('value') or '').strip()
            if val:
                return val
        for key in ('sessionToken', 'session_token', '__Secure-next-auth.session-token', 'next-auth.session-token'):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        chunk_pairs: list[tuple[str, str]] = []
        for k, v in value.items():
            if isinstance(v, str) and v.strip():
                chunk_pairs.append((str(k), v))
        assembled = _reassemble_chunked_session_cookies(chunk_pairs)
        if assembled:
            return assembled
        for item in value.values():
            found = _find_session_token_in_obj(item)
            if found:
                return found
    elif isinstance(value, list):
        cookie_pairs: list[tuple[str, str]] = []
        for item in value:
            if isinstance(item, dict) and 'name' in item and 'value' in item:
                cookie_pairs.append((str(item.get('name') or ''), str(item.get('value') or '')))
        assembled = _reassemble_chunked_session_cookies(cookie_pairs)
        if assembled:
            return assembled
        for item in value:
            found = _find_session_token_in_obj(item)
            if found:
                return found
    return ''


def _extract_session_token_from_raw(raw: str) -> str:
    text = str(raw or '').strip()
    if not text:
        return ''
    if text.startswith('{') or text.startswith('['):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return ''
        return _find_session_token_in_obj(data)
    pairs = re.findall(r'(?:^|[;\s])((?:__Secure-)?next-auth\.session-token(?:\.\d+)?)=([^;\s]+)', text)
    if pairs:
        assembled = _reassemble_chunked_session_cookies(pairs)
        if assembled:
            return assembled
    m = re.search(r'(?:^|[;\s])(?:__Secure-)?next-auth\.session-token=([^;\s]+)', text)
    return m.group(1).strip() if m else ''


def _find_token(value: Any) -> str | None:
    if isinstance(value, str):
        s = value.strip()
        if s.lower().startswith('bearer '):
            s = s[7:].strip()
        return s if _looks_like_jwt(s) else None
    if isinstance(value, list):
        for item in value:
            found = _find_token(item)
            if found:
                return found
        return None
    if isinstance(value, dict):
        for key in ('accessToken', 'access_token', 'token'):
            val = value.get(key)
            if isinstance(val, str):
                s = val.strip()
                if s.lower().startswith('bearer '):
                    s = s[7:].strip()
                if s:
                    return s
        for key, item in value.items():
            if key in ('sessionToken', 'session_token', '__Secure-next-auth.session-token', 'next-auth.session-token'):
                continue
            found = _find_token(item)
            if found:
                return found
    return None


def _jwt_payload(token: str) -> dict[str, Any]:
    try:
        payload = token.split('.')[1]
        pad = '=' * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + pad))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _jwt_account_id(token: str) -> str:
    auth = _jwt_payload(token).get('https://api.openai.com/auth') or {}
    if isinstance(auth, dict):
        return str(auth.get('chatgpt_account_id') or '').strip()
    return ''


def _jwt_email(token: str) -> str:
    data = _jwt_payload(token)
    if not data:
        return 'buyer@example.com'
    profile = data.get('https://api.openai.com/profile') or {}
    if isinstance(profile, dict):
        email = str(profile.get('email') or profile.get('email_address') or '').strip()
        if '@' in email:
            return email
    email = str(data.get('email') or data.get('preferred_username') or '').strip()
    return email if '@' in email else 'buyer@example.com'
