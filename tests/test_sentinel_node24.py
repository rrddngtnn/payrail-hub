"""Offline unit tests for Node.js 24 global overrides in Sentinel QuickJS shim
and UA/locale forwarding across Python callers.
"""
from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sentinel_quickjs
from api_python import account_factory, upi_link_service


def test_node24_navigator_and_globals_override_in_shim():
    """Bundled JS shim must override Node 24 read-only globals (navigator, crypto, etc.)
    via Object.defineProperty so the emitted `p` payload contains the spoofed Chrome UA
    and locale and never leaks 'Node.js'.
    """
    chrome_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.7103.113 Safari/537.36"
    )
    synthetic_sdk = (
        "var SentinelSDK=function(t){"
        "function E(){}"
        "function fp(){"
        "var buf=new Uint8Array(4);crypto.getRandomValues(buf);"
        "localStorage.setItem('k','v');sessionStorage.setItem('s','1');"
        "var protoKeys=Object.keys(Object.getPrototypeOf(navigator));"
        "var arr=["
        "screen.width+screen.height,"
        "navigator.userAgent,"
        "navigator.language,"
        "(navigator.languages||[]).join(','),"
        "navigator.hardwareConcurrency,"
        "navigator.platform,"
        "navigator.vendor,"
        "navigator.webdriver,"
        "protoKeys,"
        "location.origin,"
        "performance.now(),"
        "localStorage.getItem('k'),"
        "sessionStorage.getItem('s'),"
        "window===self&&self===globalThis,"
        "buf.length"
        "];"
        "return 'gAAAAAC'+btoa(JSON.stringify(arr));"
        "}"
        "E.prototype.getRequirementsToken=async function(){return fp();};"
        "E.prototype.getEnforcementToken=async function(){return fp();};"
        "var P=new E;"
        "async function tok(f){return 'tok:'+f;}"
        "return t.token=tok,t}({});"
    )

    script_path = sentinel_quickjs._quickjs_script_path()
    with tempfile.TemporaryDirectory() as tmp:
        sdk_file = Path(tmp) / "sdk.js"
        sdk_file.write_text(synthetic_sdk, encoding="utf-8")

        base_payload = {
            "device_id": "dev-node24",
            "page_url": "https://chatgpt.com/checkout",
            "user_agent": chrome_ua,
            "language": "en-IN",
            "languages": ["en-IN", "en", "hi"],
        }

        req_out = sentinel_quickjs._run_quickjs_action(
            action="requirements",
            sdk_file=sdk_file,
            quickjs_script=script_path,
            payload=base_payload,
            timeout_ms=10000,
        )
        request_p = req_out["request_p"]
        assert request_p.startswith("gAAAAAC")
        assert "Node.js" not in request_p

        decoded = json.loads(base64.b64decode(request_p[7:]).decode("utf-8"))
        assert "Node.js" not in json.dumps(decoded)
        assert decoded[0] == 1366 + 768
        assert decoded[1] == chrome_ua
        assert decoded[2] == "en-IN"
        assert decoded[3] == "en-IN,en,hi"
        assert decoded[4] == 12
        assert decoded[5] == "Win32"
        assert decoded[6] == "Google Inc."
        assert decoded[7] is False
        assert "userAgent" in decoded[8]
        assert "language" in decoded[8]
        assert "languages" in decoded[8]
        assert decoded[9] == "https://chatgpt.com"
        assert decoded[10] == 12345.67
        assert decoded[11] == "v"
        assert decoded[12] == "1"
        assert decoded[13] is True
        assert decoded[14] == 4

        # Also verify solve action and default languages derivation from language alone
        solve_out = sentinel_quickjs._run_quickjs_action(
            action="solve",
            sdk_file=sdk_file,
            quickjs_script=script_path,
            payload={
                "device_id": "dev-node24",
                "page_url": "https://chatgpt.com/checkout",
                "request_p": request_p,
                "challenge": {"token": "c_tok"},
                "user_agent": chrome_ua,
                "language": "pt-BR",
            },
            timeout_ms=10000,
        )
        final_p = solve_out["final_p"]
        decoded_solve = json.loads(base64.b64decode(final_p[7:]).decode("utf-8"))
        assert "Node.js" not in json.dumps(decoded_solve)
        assert decoded_solve[1] == chrome_ua
        assert decoded_solve[2] == "pt-BR"
        assert decoded_solve[3] == "pt-BR,pt"


def test_sentinel_quickjs_forwards_ua_and_languages_to_all_actions():
    assert sentinel_quickjs._resolve_languages(
        language="en-IN",
        accept_language="en-IN,en;q=0.9,hi;q=0.8",
    ) == ("en-IN", ["en-IN", "en", "hi"])
    assert sentinel_quickjs._resolve_languages(
        accept_language="vi-VN,vi;q=0.9,en;q=0.8",
    ) == ("vi-VN", ["vi-VN", "vi", "en"])
    assert sentinel_quickjs._resolve_languages(language="pt-BR") == ("pt-BR", ["pt-BR", "pt"])
    assert sentinel_quickjs._resolve_languages() == ("", [])

    captured: list[dict] = []

    def _fake_run(*, action, sdk_file, quickjs_script, payload, timeout_ms):
        captured.append({"action": action, "payload": dict(payload)})
        if action == "requirements":
            return {"request_p": "req_p_1"}
        if action == "solve":
            return {"final_p": "final_p_1", "t": None}
        return {"so_token": "so_tok_1"}

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/136.0.7103.100 Safari/537.36"
    with patch("sentinel_quickjs.discover_sentinel_version", return_value="20260810913b"), \
         patch("sentinel_quickjs._ensure_sdk_file", return_value=Path("/tmp/fake_sdk.js")), \
         patch("sentinel_quickjs._fetch_sentinel_challenge", return_value={"token": "c_tok"}), \
         patch("sentinel_quickjs._run_quickjs_action", side_effect=_fake_run):
        tok = sentinel_quickjs.get_sentinel_token_via_quickjs(
            object(),
            "did-1",
            flow="chatgpt_checkout",
            page_url="https://chatgpt.com/checkout",
            user_agent=ua,
            language="en-IN",
            accept_language="en-IN,en;q=0.9,hi;q=0.8",
        )
        assert tok is not None
        so_tok = sentinel_quickjs.get_sentinel_so_token_via_quickjs(
            object(),
            "did-1",
            flow="checkout_session_approval",
            page_url="https://chatgpt.com/checkout",
            user_agent=ua,
            language="en-IN",
            accept_language="en-IN,en;q=0.9,hi;q=0.8",
        )
        assert so_tok == '{"so":"so_tok_1"}'

    assert [c["action"] for c in captured] == ["requirements", "solve", "observer"]
    for call in captured:
        assert call["payload"]["user_agent"] == ua
        assert call["payload"]["language"] == "en-IN"
        assert call["payload"]["languages"] == ["en-IN", "en", "hi"]


def test_sentinel_checkout_headers_and_approve_forward_ua_locale_through_quickjs_adapter():
    fake_client = SimpleNamespace(
        session=object(),
        device_id="did-client-1",
        proxy="http://proxy.local:8080",
        ua="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136.0.7103.120 Safari/537.36",
        locale="en-IN",
        accept_language="en-IN,en;q=0.9,hi;q=0.8",
        sec_ch_ua='"Chromium";v="136", "Google Chrome";v="136"',
        impersonate="chrome136",
        sec_ch_ua_platform='"Windows"',
    )

    token_calls: list[dict] = []
    so_calls: list[dict] = []

    def _fake_get_token(session, device_id, **kwargs):
        token_calls.append({"session": session, "device_id": device_id, **kwargs})
        return '{"p":"tok_p","c":"tok_c"}'

    def _fake_get_so(session, device_id, **kwargs):
        so_calls.append({"session": session, "device_id": device_id, **kwargs})
        return '{"so":"so_val"}'

    with patch("sentinel_quickjs.get_sentinel_token_via_quickjs", side_effect=_fake_get_token), \
         patch("sentinel_quickjs.get_sentinel_so_token_via_quickjs", side_effect=_fake_get_so):
        hdrs = upi_link_service._sentinel_checkout_headers(fake_client, page_url="https://chatgpt.com/pay")
        assert hdrs["OpenAI-Sentinel-Token"] == '{"p":"tok_p","c":"tok_c"}'
        assert hdrs["OAI-Telemetry"] == "[1,null]"
        assert len(token_calls) == 1
        assert token_calls[0]["flow"] == "chatgpt_checkout"
        assert token_calls[0]["page_url"] == "https://chatgpt.com/pay"
        assert token_calls[0]["proxy"] == "http://proxy.local:8080"
        assert token_calls[0]["user_agent"] == fake_client.ua
        assert token_calls[0]["language"] == "en-IN"
        assert token_calls[0]["accept_language"] == "en-IN,en;q=0.9,hi;q=0.8"

        approve_hdrs = upi_link_service._attach_approve_sentinel(
            fake_client,
            {"referer": "https://chatgpt.com/checkout/approve"},
        )
        assert approve_hdrs["OpenAI-Sentinel-Token"] == '{"p":"tok_p","c":"tok_c"}'
        assert approve_hdrs["OpenAI-Sentinel-SO-Token"] == '{"so":"so_val"}'
        assert len(token_calls) == 2
        assert token_calls[1]["user_agent"] == fake_client.ua
        assert token_calls[1]["language"] == "en-IN"
        assert token_calls[1]["accept_language"] == "en-IN,en;q=0.9,hi;q=0.8"
        assert len(so_calls) == 1
        assert so_calls[0]["user_agent"] == fake_client.ua
        assert so_calls[0]["language"] == "en-IN"
        assert so_calls[0]["accept_language"] == "en-IN,en;q=0.9,hi;q=0.8"

        # Account factory _sentinel forwards user_agent and accept_language too
        af_hdrs = account_factory._sentinel(
            fake_client.session,
            "did-af-1",
            "create_account",
            fake_client.proxy,
            user_agent=fake_client.ua,
            accept_language="en-US,en;q=0.9",
        )
        assert af_hdrs["OpenAI-Sentinel-Token"] == '{"p":"tok_p","c":"tok_c"}'
        assert token_calls[2]["user_agent"] == fake_client.ua
        assert token_calls[2]["accept_language"] == "en-US,en;q=0.9"

    # Verify TypeError fallback for external build_sentinel_token with minimal signature
    legacy_calls: list[tuple] = []

    def _legacy_builder(session, device_id, *, flow="authorize_continue"):
        legacy_calls.append((session, device_id, flow))
        return '{"p":"legacy_p"}'

    with patch.object(upi_link_service, "_import_build_sentinel_token", return_value=_legacy_builder):
        legacy_hdrs = upi_link_service._sentinel_checkout_headers(fake_client, page_url="https://chatgpt.com/pay")
        assert legacy_hdrs["OpenAI-Sentinel-Token"] == '{"p":"legacy_p"}'
        assert legacy_calls == [(fake_client.session, "did-client-1", "chatgpt_checkout")]
