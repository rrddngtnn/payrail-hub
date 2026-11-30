"""Offline tests for the session_auth leaf module and compatibility re-exports."""
from __future__ import annotations

import base64
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import session_auth, upi_link_service  # noqa: E402


def _make_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{hdr}.{body}.sigpart1234567890"


def test_session_auth_is_pure_leaf():
    src = open(session_auth.__file__, encoding="utf-8").read()
    assert "curl_cffi" not in src
    assert "resolve_upi_access_token" not in src
    assert "start_rail_extract" not in src
    assert "normalize_access_token" in src


def test_session_auth_owns_symbols_without_aliases_on_upi_link_service():
    moved = (
        "SESSION_COOKIE_NAMES",
        "_looks_like_jwt",
        "normalize_access_token",
        "_reassemble_chunked_session_cookies",
        "_find_session_token_in_obj",
        "_extract_session_token_from_raw",
        "_find_token",
        "_jwt_payload",
        "_jwt_account_id",
        "_jwt_email",
    )
    for name in moved:
        assert hasattr(session_auth, name), name
        assert not hasattr(upi_link_service, name), f"unexpected alias {name} on upi_link_service"
    assert upi_link_service.session_auth is session_auth
    assert upi_link_service.resolve_upi_access_token.__module__ == upi_link_service.__name__


def test_looks_like_jwt_and_find_token():
    jwt = _make_jwt({"sub": "user-1"})
    assert session_auth._looks_like_jwt(jwt) is True
    assert session_auth._looks_like_jwt("short.tok.en") is False
    assert session_auth._looks_like_jwt("no_dots_at_all_" * 4) is False
    assert session_auth._looks_like_jwt(f"{jwt}; extra=1") is False

    assert session_auth._find_token(f"Bearer {jwt}") == jwt
    assert session_auth._find_token(["not-a-jwt", {"nested": {"access_token": f"Bearer {jwt}"}}]) == jwt
    # Must ignore session cookie keys even if their value looks JWT-like
    assert session_auth._find_token({"sessionToken": jwt, "__Secure-next-auth.session-token": jwt}) is None


def test_normalize_access_token_variants():
    jwt = _make_jwt({"sub": "user-2"})
    assert session_auth.normalize_access_token(jwt) == jwt
    assert session_auth.normalize_access_token(f"Bearer {jwt}") == jwt
    assert session_auth.normalize_access_token(json.dumps(jwt)) == jwt
    assert session_auth.normalize_access_token(json.dumps(f"Bearer {jwt}")) == jwt
    assert session_auth.normalize_access_token(json.dumps({"accessToken": jwt, "sessionToken": "sess_1"})) == jwt
    assert session_auth.normalize_access_token(json.dumps({"sessionToken": "sess_only"})) == ""
    assert session_auth.normalize_access_token("__Secure-next-auth.session-token.0=part0; __Secure-next-auth.session-token.1=part1") == ""
    assert session_auth.normalize_access_token("{broken json") == ""
    assert session_auth.normalize_access_token('"broken quote') == '"broken quote'
    assert session_auth.normalize_access_token('"\\uZZZZ"') == ""
    assert session_auth.normalize_access_token("   ") == ""


def test_chunked_session_cookie_reassembly_and_extraction():
    pairs = [
        ("oai-did", "did-1"),
        ("__Secure-next-auth.session-token.2", "CCC"),
        ("__Secure-next-auth.session-token.0", "AAA"),
        ("__Secure-next-auth.session-token.1", "BBB"),
    ]
    assert session_auth._reassemble_chunked_session_cookies(pairs) == "AAABBBCCC"

    # Raw Cookie header with out-of-order chunks
    hdr = "foo=bar; __Secure-next-auth.session-token.1=SECOND; __Secure-next-auth.session-token.0=FIRST"
    assert session_auth._extract_session_token_from_raw(hdr) == "FIRSTSECOND"

    # Browser cookie export list with chunked cookies
    cookie_list = json.dumps([
        {"name": "next-auth.session-token.1", "value": "PART1"},
        {"name": "next-auth.session-token.0", "value": "PART0"},
    ])
    assert session_auth._extract_session_token_from_raw(cookie_list) == "PART0PART1"

    # Dict with chunked keys and nested objects
    nested_dict = json.dumps({
        "cookies": {
            "__Secure-next-auth.session-token.1": "TWO",
            "__Secure-next-auth.session-token.0": "ONE",
        }
    })
    assert session_auth._extract_session_token_from_raw(nested_dict) == "ONETWO"

    # Direct session_token field and malformed JSON
    assert session_auth._extract_session_token_from_raw(json.dumps({"session_token": "direct_tok"})) == "direct_tok"
    assert session_auth._extract_session_token_from_raw("{not-json") == ""
    assert session_auth._extract_session_token_from_raw("") == ""


def test_jwt_payload_account_id_and_email():
    jwt = _make_jwt({
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct_12345"},
        "https://api.openai.com/profile": {"email": "alice@example.com"},
    })
    payload = session_auth._jwt_payload(jwt)
    assert payload["https://api.openai.com/auth"]["chatgpt_account_id"] == "acct_12345"
    assert session_auth._jwt_account_id(jwt) == "acct_12345"
    assert session_auth._jwt_email(jwt) == "alice@example.com"

    # Top-level preferred_username fallback
    jwt_pref = _make_jwt({"preferred_username": "bob@example.com"})
    assert session_auth._jwt_account_id(jwt_pref) == ""
    assert session_auth._jwt_email(jwt_pref) == "bob@example.com"

    # Malformed or non-email token falls back safely
    assert session_auth._jwt_payload("not.a.valid_b64_token") == {}
    assert session_auth._jwt_account_id("invalid") == ""
    assert session_auth._jwt_email("invalid") == "buyer@example.com"
    assert session_auth._jwt_email(_make_jwt({"email": "not-an-email"})) == "buyer@example.com"
