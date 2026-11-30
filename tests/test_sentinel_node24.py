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
        return {
            "so_token": {
                "so": "so_tok_1",
                "c": "c_tok",
                "id": payload["device_id"],
                "flow": payload["flow"],
            }
        }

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
            expected_c="c_tok",
        )
        assert so_tok == '{"so":"so_tok_1","c":"c_tok","id":"did-1","flow":"checkout_session_approval"}'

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


def test_solve_action_produces_same_challenge_so_token_in_node_vm():
    """JS solve action returns both final_p and so_token from the same challenge when include_so_token=True."""
    synthetic_sdk = (
        "var SentinelSDK=function(t){"
        "function E(){}"
        "E.prototype.getRequirementsToken=async function(){return 'req_p_node';};"
        "E.prototype.getEnforcementToken=async function(ch){return 'enf_'+ch.token;};"
        "async function soSnap(ch,dx){return 'snap_'+ch.token+'_'+dx;}"
        "async function helper(ch){if(!ch.snapshot_dx)return null;try{return await soSnap(ch,ch.snapshot_dx)}catch(e){return null}}"
        "var P=new E;"
        "async function tok(f){return 'tok:'+f;}"
        "return t.token=tok,t}({});"
    )
    script_path = sentinel_quickjs._quickjs_script_path()
    with tempfile.TemporaryDirectory() as tmp:
        sdk_file = Path(tmp) / "sdk.js"
        sdk_file.write_text(synthetic_sdk, encoding="utf-8")

        solve_out = sentinel_quickjs._run_quickjs_action(
            action="solve",
            sdk_file=sdk_file,
            quickjs_script=script_path,
            payload={
                "device_id": "dev-so-1",
                "flow": "authorize_continue",
                "request_p": "req_p_node",
                "challenge": {
                    "token": "c_same_123",
                    "session_observer": {"snapshot_dx": "dx_so_99"},
                },
                "include_so_token": True,
            },
            timeout_ms=10000,
        )
        assert solve_out["final_p"] == "enf_c_same_123"
        assert solve_out["so_token"] == "snap_c_same_123_dx_so_99"

        # Without include_so_token, solve must omit so_token
        solve_no_so = sentinel_quickjs._run_quickjs_action(
            action="solve",
            sdk_file=sdk_file,
            quickjs_script=script_path,
            payload={
                "device_id": "dev-so-1",
                "flow": "authorize_continue",
                "request_p": "req_p_node",
                "challenge": {
                    "token": "c_same_123",
                    "session_observer": {"snapshot_dx": "dx_so_99"},
                },
                "include_so_token": False,
            },
            timeout_ms=10000,
        )
        assert "so_token" not in solve_no_so


def test_sentinel_context_uses_single_challenge_and_validates_so_matching():
    """get_sentinel_context_via_quickjs must share one challenge for primary+SO and omit mismatched SO."""
    actions: list[str] = []
    challenge_calls: list[dict] = []

    def _fake_challenge(session, **kwargs):
        challenge_calls.append(kwargs)
        sentinel_quickjs._set_last_oai_sc("sc_single_1")
        return {"token": "c_shared_42", "session_observer": {"snapshot_dx": "dx1"}}

    def _fake_run_matching(*, action, sdk_file, quickjs_script, payload, timeout_ms):
        actions.append(action)
        if action == "requirements":
            return {"request_p": "req_p_1"}
        if action == "solve":
            assert payload["include_so_token"] is True
            assert payload["flow"] == "oauth_create_account"
            return {"final_p": "final_p_1", "t": None, "so_token": "snap_proof_1"}
        raise AssertionError(f"unexpected action {action}")

    with patch("sentinel_quickjs.discover_sentinel_version", return_value="20260810913b"), \
         patch("sentinel_quickjs._ensure_sdk_file", return_value=Path("/tmp/fake_sdk.js")), \
         patch("sentinel_quickjs._fetch_sentinel_challenge", side_effect=_fake_challenge), \
         patch("sentinel_quickjs._run_quickjs_action", side_effect=_fake_run_matching):
        ctx = sentinel_quickjs.get_sentinel_context_via_quickjs(
            object(),
            "did-match-1",
            flow="oauth_create_account",
            page_url="https://auth.openai.com/about-you",
            include_so_token=True,
        )

    assert len(challenge_calls) == 1
    assert actions == ["requirements", "solve"]
    assert ctx["oai_sc"] == "sc_single_1"
    prim = json.loads(ctx["token"])
    so = json.loads(ctx["so_token"])
    assert prim == {"p": "final_p_1", "t": None, "c": "c_shared_42", "id": "did-match-1", "flow": "oauth_create_account"}
    assert so == {"so": "snap_proof_1", "c": "c_shared_42", "id": "did-match-1", "flow": "oauth_create_account"}
    assert sentinel_quickjs.so_token_matches_primary(ctx["token"], ctx["so_token"]) is True

    # Mismatched c/id/flow or missing SO must omit so_token (None) without running observer
    for bad_so in (
        None,
        {"so": "x"},  # missing c/id/flow
        {"so": "x", "c": "other_c", "id": "did-match-1", "flow": "oauth_create_account"},
        {"so": "x", "c": "c_shared_42", "id": "other_id", "flow": "oauth_create_account"},
        {"so": "x", "c": "c_shared_42", "id": "did-match-1", "flow": "other_flow"},
    ):
        def _fake_run_bad(*, action, sdk_file, quickjs_script, payload, timeout_ms, _bad=bad_so):
            if action == "requirements":
                return {"request_p": "req_p_1"}
            if action == "solve":
                out = {"final_p": "final_p_1", "t": None}
                if _bad is not None:
                    out["so_token"] = _bad
                return out
            raise AssertionError(f"observer must not run as fallback: {action}")

        with patch("sentinel_quickjs.discover_sentinel_version", return_value="20260810913b"), \
             patch("sentinel_quickjs._ensure_sdk_file", return_value=Path("/tmp/fake_sdk.js")), \
             patch("sentinel_quickjs._fetch_sentinel_challenge", side_effect=_fake_challenge), \
             patch("sentinel_quickjs._run_quickjs_action", side_effect=_fake_run_bad):
            ctx_bad = sentinel_quickjs.get_sentinel_context_via_quickjs(
                object(),
                "did-match-1",
                flow="oauth_create_account",
                include_so_token=True,
            )
            assert ctx_bad["token"] is not None
            assert ctx_bad["so_token"] is None


def test_so_token_normalization_and_sdk_html_validation():
    assert sentinel_quickjs._normalize_so_token("bare_so_without_context") is None
    assert sentinel_quickjs._normalize_so_token('{"so":"only_so"}') is None
    assert sentinel_quickjs.so_token_matches_primary(
        '{"p":"1","c":"c1","id":"d1","flow":"f1"}',
        '{"so":"s1","c":"c1","id":"d1","flow":"f1"}',
    ) is True
    assert sentinel_quickjs.so_token_matches_primary(
        '{"p":"1","c":"c1","id":"d1","flow":"f1"}',
        '{"so":"s1","c":"c2","id":"d1","flow":"f1"}',
    ) is False
    assert sentinel_quickjs.so_token_matches_primary(
        '{"p":"1"}',
        '{"so":"s1","c":"c1","id":"d1","flow":"f1"}',
    ) is False

    # SDK validation rejects HTML challenge/error pages and accepts JS
    assert sentinel_quickjs._looks_like_js_sdk(b"<!DOCTYPE html><html>Just a moment...</html>") is False
    assert sentinel_quickjs._looks_like_js_sdk(b"  <html><body>403</body></html>") is False
    assert sentinel_quickjs._looks_like_js_sdk(b"var SentinelSDK=function(t){return t}({});") is True


def test_sentinel_req_and_sdk_download_forward_headers_and_proxy(tmp_path, monkeypatch):
    seen_posts: list[dict] = []
    seen_gets: list[dict] = []

    class _FakeResp:
        def __init__(self, status_code=200, *, text="", content=b"", json_data=None, headers=None):
            self.status_code = status_code
            self.text = text
            self.content = content or text.encode("utf-8")
            self._json = json_data
            self.headers = headers or {}

        def json(self):
            return self._json

    class _FakeSession:
        proxies = {"https": "http://u:p@proxy.local:8080"}
        headers = {"User-Agent": "Mozilla/5.0 SessionUA Chrome/136"}

        def get(self, url, headers=None, proxies=None, timeout=10):
            seen_gets.append({"url": url, "headers": dict(headers or {}), "proxies": proxies})
            if "frame.html" in url:
                return _FakeResp(200, text='<script src="/sentinel/abcdef123456/sdk.js"></script>')
            return _FakeResp(200, content=b"var SentinelSDK=function(t){return t}({});")

        def post(self, url, data=None, headers=None, proxies=None, timeout=10):
            seen_posts.append({"url": url, "headers": dict(headers or {}), "proxies": proxies, "data": data})
            return _FakeResp(200, json_data={"token": "c_hdr_1"}, headers={"set-cookie": "oai-sc=sc_val_9; Path=/"})

    monkeypatch.setattr(sentinel_quickjs.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(sentinel_quickjs, "_CACHED_SENTINEL_VERSION", None)

    sess = _FakeSession()
    ver = sentinel_quickjs.discover_sentinel_version(
        force_refresh=True,
        session=sess,
        accept_language="en-ID,id;q=0.9",
    )
    assert ver == "abcdef123456"
    assert seen_gets[0]["headers"]["User-Agent"] == "Mozilla/5.0 SessionUA Chrome/136"
    assert seen_gets[0]["headers"]["Accept-Language"] == "en-ID,id;q=0.9"
    assert seen_gets[0]["proxies"] == {"http": "http://u:p@proxy.local:8080", "https": "http://u:p@proxy.local:8080"}

    # Pre-seed corrupted HTML cache and confirm _ensure_sdk_file replaces it with real JS
    bad_cache = tmp_path / "openai-sentinel-demo" / ver / "sdk.js"
    bad_cache.parent.mkdir(parents=True, exist_ok=True)
    bad_cache.write_text("<!DOCTYPE html><html>blocked</html>", encoding="utf-8")

    sdk_path = sentinel_quickjs._ensure_sdk_file(
        sess,
        10000,
        version=ver,
        accept_language="en-ID,id;q=0.9",
    )
    assert sdk_path == bad_cache
    assert sdk_path.read_text(encoding="utf-8").startswith("var SentinelSDK=")
    assert seen_gets[1]["headers"]["accept-language"] == "en-ID,id;q=0.9"
    assert seen_gets[1]["headers"]["user-agent"] == "Mozilla/5.0 SessionUA Chrome/136"

    ch = sentinel_quickjs._fetch_sentinel_challenge(
        sess,
        device_id="did-req-1",
        flow="authorize_continue",
        request_p="req_p_9",
        timeout_ms=10000,
        version=ver,
        accept_language="en-ID,id;q=0.9",
    )
    assert ch["token"] == "c_hdr_1"
    assert seen_posts[0]["headers"]["accept-language"] == "en-ID,id;q=0.9"
    assert seen_posts[0]["headers"]["user-agent"] == "Mozilla/5.0 SessionUA Chrome/136"
    assert seen_posts[0]["proxies"] == {"http": "http://u:p@proxy.local:8080", "https": "http://u:p@proxy.local:8080"}


def test_extract_oai_sc_explicit_clear_does_not_fall_through_to_resp_cookies():
    cleared_empty = SimpleNamespace(
        headers={"set-cookie": "oai-sc=; Path=/; Max-Age=0"},
        cookies={"oai-sc": "stale_from_jar"},
    )
    assert sentinel_quickjs._extract_oai_sc_from_response(cleared_empty) == ""

    cleared_max_age = SimpleNamespace(
        headers={"set-cookie": "oai-sc=old_val; Path=/; Max-Age=0"},
        cookies={"oai-sc": "stale_from_jar"},
    )
    assert sentinel_quickjs._extract_oai_sc_from_response(cleared_max_age) == ""

    unrelated_header = SimpleNamespace(
        headers={"set-cookie": "other=1; Path=/"},
        cookies={"oai-sc": "jar_cookie_ok"},
    )
    assert sentinel_quickjs._extract_oai_sc_from_response(unrelated_header) == "jar_cookie_ok"


def test_sentinel_short_deadlines_have_no_10s_floor(tmp_path, monkeypatch):
    timeouts: dict[str, float] = {}

    class _FakeResp:
        def __init__(self, *, content=b"", json_data=None):
            self.status_code = 200
            self.content = content
            self.text = content.decode("utf-8", errors="ignore")
            self._json = json_data or {}
            self.headers = {}

        def json(self):
            return self._json

    class _FakeSession:
        def get(self, url, headers=None, proxies=None, timeout=None):
            timeouts["sdk_get"] = float(timeout)
            return _FakeResp(content=b"var SentinelSDK=function(t){return t}({});")

        def post(self, url, data=None, headers=None, proxies=None, timeout=None):
            timeouts["req_post"] = float(timeout)
            return _FakeResp(json_data={"token": "c_fast_1"})

    monkeypatch.setattr(sentinel_quickjs.tempfile, "gettempdir", lambda: str(tmp_path))
    sess = _FakeSession()
    sdk_file = sentinel_quickjs._ensure_sdk_file(sess, 2500, version="deadbeef1234")
    assert timeouts["sdk_get"] == 2.5

    sentinel_quickjs._fetch_sentinel_challenge(
        sess,
        device_id="did-fast",
        flow="authorize_continue",
        request_p="req_fast",
        timeout_ms=3000,
        version="deadbeef1234",
    )
    assert timeouts["req_post"] == 3.0

    def _fake_subproc_run(cmd, **kwargs):
        timeouts["node_run"] = float(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout='{"request_p":"ok"}', stderr="")

    monkeypatch.setattr(sentinel_quickjs.subprocess, "run", _fake_subproc_run)
    sentinel_quickjs._run_quickjs_action(
        action="requirements",
        sdk_file=sdk_file,
        quickjs_script=sentinel_quickjs._quickjs_script_path(),
        payload={"device_id": "did-fast"},
        timeout_ms=2000,
    )
    assert timeouts["node_run"] < 10.0
    assert timeouts["node_run"] == 2.5


def test_checkout_and_approve_sentinel_sync_oai_sc():
    class _FakeJar:
        def __init__(self):
            self.items: list[tuple[str, str, str]] = []

        def set(self, name, value, domain="", path=""):
            self.items.append((name, value, domain))

    jar = _FakeJar()
    fake_client = SimpleNamespace(
        session=SimpleNamespace(cookies=jar),
        device_id="did-sync-1",
        proxy="",
        ua="Mozilla/5.0 Chrome/136.0.7103.120 Safari/537.36",
        locale="en-IN",
        accept_language="en-IN,en;q=0.9",
        sec_ch_ua='"Chromium";v="136"',
        impersonate="chrome136",
        sec_ch_ua_platform='"Windows"',
    )

    def _fake_token(*args, **kwargs):
        sentinel_quickjs._set_last_oai_sc("sc_checkout_sync_1")
        return '{"p":"p1","c":"c1","id":"did-sync-1","flow":"chatgpt_checkout"}'

    try:
        with patch("sentinel_quickjs.get_sentinel_token_via_quickjs", side_effect=_fake_token), \
             patch("sentinel_quickjs.get_sentinel_so_token_via_quickjs", return_value=None):
            hdrs = upi_link_service._sentinel_checkout_headers(fake_client, page_url="https://chatgpt.com/pay")
            assert "OpenAI-Sentinel-Token" in hdrs
            assert any(name == "oai-sc" and val == "sc_checkout_sync_1" and domain == "auth.openai.com" for name, val, domain in jar.items)
            assert any(name == "oai-sc" and val == "sc_checkout_sync_1" and domain == "chatgpt.com" for name, val, domain in jar.items)
    finally:
        sentinel_quickjs._set_last_oai_sc("")


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_resolve_node_binary_env_override_and_which_fallback(monkeypatch):
    monkeypatch.setenv("PAYRAIL_NODE_PATH", "  /opt/custom/payrail-node  ")
    monkeypatch.setenv("OPENAI_SENTINEL_NODE_PATH", "/opt/custom/openai-node")
    monkeypatch.setattr(sentinel_quickjs.shutil, "which", lambda name: "/usr/bin/node")
    assert sentinel_quickjs._resolve_node_binary() == "/opt/custom/payrail-node"

    monkeypatch.delenv("PAYRAIL_NODE_PATH", raising=False)
    assert sentinel_quickjs._resolve_node_binary() == "/opt/custom/openai-node"

    monkeypatch.delenv("OPENAI_SENTINEL_NODE_PATH", raising=False)
    monkeypatch.setattr(sentinel_quickjs.shutil, "which", lambda name: "/custom/path/bin/node" if name == "node" else None)
    assert sentinel_quickjs._resolve_node_binary() == "/custom/path/bin/node"


def test_resolve_node_binary_nvm_newest_and_usr_fallbacks(tmp_path, monkeypatch):
    monkeypatch.delenv("PAYRAIL_NODE_PATH", raising=False)
    monkeypatch.delenv("OPENAI_SENTINEL_NODE_PATH", raising=False)
    monkeypatch.delenv("NVM_DIR", raising=False)
    monkeypatch.setattr(sentinel_quickjs.shutil, "which", lambda _name: None)
    monkeypatch.setattr(sentinel_quickjs.Path, "home", classmethod(lambda cls: tmp_path))

    nvm_versions = tmp_path / ".nvm" / "versions" / "node"
    _make_executable(nvm_versions / "v8.17.0" / "bin" / "node")
    _make_executable(nvm_versions / "v20.9.0" / "bin" / "node")
    _make_executable(nvm_versions / "v20.11.1" / "bin" / "node")
    newest = _make_executable(nvm_versions / "v24.22.3" / "bin" / "node")
    # Higher version directory with non-executable node file must be skipped
    broken_dir = nvm_versions / "v25.0.0" / "bin"
    broken_dir.mkdir(parents=True, exist_ok=True)
    (broken_dir / "node").write_text("not executable", encoding="utf-8")
    (broken_dir / "node").chmod(0o644)

    fake_usr_local = _make_executable(tmp_path / "usr" / "local" / "bin" / "node")
    fake_usr_bin = _make_executable(tmp_path / "usr" / "bin" / "node")
    monkeypatch.setattr(sentinel_quickjs, "_COMMON_NODE_PATHS", (fake_usr_local, fake_usr_bin))

    assert sentinel_quickjs._resolve_node_binary() == str(newest)

    # Without NVM directory, falls back to common /usr paths in order
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setattr(sentinel_quickjs.Path, "home", classmethod(lambda cls: empty_home))
    assert sentinel_quickjs._resolve_node_binary() == str(fake_usr_local)

    monkeypatch.setattr(sentinel_quickjs, "_COMMON_NODE_PATHS", (tmp_path / "missing" / "node", fake_usr_bin))
    assert sentinel_quickjs._resolve_node_binary() == str(fake_usr_bin)

    # Final fallback when nothing exists
    monkeypatch.setattr(sentinel_quickjs, "_COMMON_NODE_PATHS", (tmp_path / "missing1" / "node", tmp_path / "missing2" / "node"))
    assert sentinel_quickjs._resolve_node_binary() == "node"


def test_sanitized_node_env_includes_discovered_node_dir_in_path(tmp_path, monkeypatch):
    monkeypatch.delenv("PAYRAIL_NODE_PATH", raising=False)
    monkeypatch.delenv("OPENAI_SENTINEL_NODE_PATH", raising=False)
    monkeypatch.delenv("NVM_DIR", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("PAYRAIL_SECRET_KEY", "do-not-leak")
    monkeypatch.setattr(sentinel_quickjs.shutil, "which", lambda _name: None)
    monkeypatch.setattr(sentinel_quickjs.Path, "home", classmethod(lambda cls: tmp_path))

    nvm_node = _make_executable(tmp_path / ".nvm" / "versions" / "node" / "v24.22.3" / "bin" / "node")
    nvm_bin_dir = str(nvm_node.parent)

    env = sentinel_quickjs._sanitized_node_env(Path("/tmp/sdk.js"), Path("/tmp/q.js"), 10000)
    assert "PAYRAIL_SECRET_KEY" not in env
    path_parts = env["PATH"].split(sentinel_quickjs.os.pathsep)
    assert path_parts[0] == nvm_bin_dir
    assert "/usr/bin" in path_parts
    assert "/bin" in path_parts

    # No duplicate entry when node directory is already present in PATH
    monkeypatch.setenv("PATH", f"/usr/bin{sentinel_quickjs.os.pathsep}{nvm_bin_dir}")
    env_dedup = sentinel_quickjs._sanitized_node_env(Path("/tmp/sdk.js"), Path("/tmp/q.js"), 10000)
    dedup_parts = env_dedup["PATH"].split(sentinel_quickjs.os.pathsep)
    assert dedup_parts.count(nvm_bin_dir) == 1

    # When PATH is unset, still provides the discovered node directory
    monkeypatch.delenv("PATH", raising=False)
    env_no_path = sentinel_quickjs._sanitized_node_env(Path("/tmp/sdk.js"), Path("/tmp/q.js"), 10000)
    assert env_no_path["PATH"] == nvm_bin_dir

    # _run_quickjs_action passes the resolved node binary and PATH containing its directory
    seen: dict = {}

    def _fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs["env"]
        return SimpleNamespace(returncode=0, stdout='{"request_p":"ok"}', stderr="")

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(sentinel_quickjs.subprocess, "run", _fake_run)
    out = sentinel_quickjs._run_quickjs_action(
        action="requirements",
        sdk_file=Path("/tmp/sdk.js"),
        quickjs_script=Path("/tmp/q.js"),
        payload={"device_id": "did-path-test"},
        timeout_ms=5000,
    )
    assert out == {"request_p": "ok"}
    assert seen["cmd"][0] == str(nvm_node)
    assert seen["env"]["PATH"].split(sentinel_quickjs.os.pathsep)[0] == nvm_bin_dir
