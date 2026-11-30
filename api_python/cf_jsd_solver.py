"""Opt-in Cloudflare JSD beacon fetcher and parser (`window.__CF$cv$params`).

Pure leaf module for chunk A: resolves opt-in configuration, fetches a target
page through a caller-supplied HTTP session only when enabled, parses
``window.__CF$cv$params`` and any embedded JSD script URL, validates beacon
freshness (>300s is stale), and returns a pure result dictionary.

Disabled by default unless ``PAYRAIL_CF_JSD_ENABLED`` is truthy.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

try:
    from . import request_ledger
except ImportError:
    import request_ledger  # type: ignore[no-redef]

CF_COOKIE_NAMES: tuple[str, ...] = ("cf_clearance", "__cf_bm", "_cfuvid", "__cflb")
DEFAULT_MAX_AGE_SECONDS: float = 300.0
DEFAULT_TIMEOUT_SECONDS: float = 15.0
DEFAULT_MAIN_JS_PATH: str = "/cdn-cgi/challenge-platform/scripts/jsd/main.js"
DEFAULT_SANDBOX_SCRIPT_NAME: str = "cf_jsd_sandbox.mjs"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})

# Matches window.__CF$cv$params = { ... }, self.__CF$cv$params = { ... },
# globalThis.__CF$cv$params = { ... }, or bracket notation window['__CF$cv$params'] = { ... }.
_CF_CV_PARAMS_ASSIGN_RE = re.compile(
    r"""(?:window|self|globalThis)"""
    r"""(?:\s*\.\s*__CF\$cv\$params|\s*\[\s*['"]__CF\$cv\$params['"]\s*\])"""
    r"""\s*=\s*\{""",
    re.S,
)

# Matches JS object literal key-value entries inside __CF$cv$params.
_JS_KV_RE = re.compile(
    r"""(?:['"](?P<qkey>[A-Za-z0-9_$-]+)['"]|(?P<ukey>[A-Za-z_$][A-Za-z0-9_$-]*))\s*:\s*"""
    r"""(?:'(?P<sq>(?:\\.|[^'\\])*)'|"(?P<dq>(?:\\.|[^"\\])*)"|"""
    r"""(?P<arr>\[[^\]]*\])|(?P<lit>true|false|null|-?\d+(?:\.\d+)?))""",
    re.S,
)

_JSD_SCRIPT_SRC_RE = re.compile(
    r"""['"]([^'"]*/cdn-cgi/challenge-platform/[^'"]*jsd/main\.js(?:\?[^'"]*)?)['"]""",
    re.I,
)

_NUMERIC_RE = re.compile(r"^\d+(?:\.\d+)?$")


def is_cf_jsd_enabled() -> bool:
    """Return True only when ``PAYRAIL_CF_JSD_ENABLED`` is explicitly enabled."""
    raw = str(os.environ.get("PAYRAIL_CF_JSD_ENABLED", "") or "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return False


def resolve_main_js_setting(override: str = "") -> str:
    """Resolve optional override or ``PAYRAIL_CF_JSD_MAIN_JS``."""
    return str(override or os.environ.get("PAYRAIL_CF_JSD_MAIN_JS", "") or "").strip()


def resolve_timeout_seconds(override: float | None = None) -> float:
    """Resolve JSD timeout in seconds from override or ``PAYRAIL_CF_JSD_TIMEOUT``."""
    if override is not None:
        try:
            return max(1.0, min(120.0, float(override)))
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT_SECONDS
    raw = str(os.environ.get("PAYRAIL_CF_JSD_TIMEOUT", "") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        return max(1.0, min(120.0, float(raw)))
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def resolve_node_bin(override: str = "") -> str:
    """Resolve Node.js executable from override, ``PAYRAIL_NODE_BIN``, or ``PAYRAIL_NODE_PATH``."""
    return (
        str(override or "").strip()
        or str(os.environ.get("PAYRAIL_NODE_BIN", "") or "").strip()
        or str(os.environ.get("PAYRAIL_NODE_PATH", "") or "").strip()
        or "node"
    )


def _extract_balanced_object(text: str, open_brace_idx: int) -> str:
    """Extract a balanced ``{...}`` literal starting at ``open_brace_idx``."""
    depth = 0
    quote = ""
    escaped = False
    for idx in range(open_brace_idx, len(text)):
        ch = text[idx]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx : idx + 1]
    return ""


def _unescape_js_string(raw: str) -> str:
    return (
        raw.replace(r"\/", "/")
        .replace(r"\'", "'")
        .replace(r"\"", '"')
        .replace(r"\\", "\\")
    )


def parse_cf_cv_params(html: str) -> dict[str, Any] | None:
    """Parse ``window.__CF$cv$params = {...}`` from HTML without executing JS.

    Returns a dictionary of parsed fields (e.g. ``{"r": "...", "t": "..."}``)
    or ``None`` if no valid assignment is present.
    """
    raw_html = str(html or "")
    if not raw_html or "__CF$cv$params" not in raw_html:
        return None
    match = _CF_CV_PARAMS_ASSIGN_RE.search(raw_html)
    if not match:
        return None
    obj_literal = _extract_balanced_object(raw_html, match.end() - 1)
    if not obj_literal:
        return None

    try:
        parsed = json.loads(obj_literal)
        if isinstance(parsed, dict) and parsed:
            return parsed
    except json.JSONDecodeError:
        pass

    result: dict[str, Any] = {}
    for kv in _JS_KV_RE.finditer(obj_literal):
        key = kv.group("qkey") or kv.group("ukey")
        if not key:
            continue
        if kv.group("sq") is not None:
            result[key] = _unescape_js_string(kv.group("sq"))
        elif kv.group("dq") is not None:
            result[key] = _unescape_js_string(kv.group("dq"))
        elif kv.group("arr") is not None:
            arr_raw = kv.group("arr")
            try:
                result[key] = json.loads(arr_raw.replace("'", '"'))
            except json.JSONDecodeError:
                result[key] = arr_raw
        elif kv.group("lit") is not None:
            lit = kv.group("lit")
            if lit == "true":
                result[key] = True
            elif lit == "false":
                result[key] = False
            elif lit == "null":
                result[key] = None
            elif "." in lit:
                result[key] = float(lit)
            else:
                result[key] = int(lit)
    return result or None


def extract_jsd_script_url(html: str, base_url: str = "") -> str:
    """Extract the Cloudflare JSD ``main.js`` script URL from HTML, if present."""
    raw_html = str(html or "")
    if not raw_html:
        return ""
    match = _JSD_SCRIPT_SRC_RE.search(raw_html)
    if not match:
        return ""
    found = str(match.group(1) or "").strip()
    if not found:
        return ""
    return urljoin(base_url, found) if base_url else found


def decode_cf_param_timestamp(t_value: Any) -> float | None:
    """Decode ``__CF$cv$params.t`` into a Unix epoch timestamp in seconds.

    Supports base64-encoded ASCII unix seconds (standard Cloudflare JSD format,
    with or without padding), plain numeric strings, and int/float seconds or
    milliseconds.
    """
    if isinstance(t_value, bool) or t_value is None:
        return None
    if isinstance(t_value, (int, float)):
        ts = float(t_value)
        if ts > 1e12:
            ts /= 1000.0
        return ts if ts > 1e9 else None

    raw = str(t_value).strip()
    if not raw:
        return None

    if _NUMERIC_RE.match(raw):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        return ts if ts > 1e9 else None

    padded = raw + ("=" * (-len(raw) % 4))
    try:
        decoded = base64.b64decode(padded, validate=True).decode("ascii").strip()
    except Exception:
        return None
    if not _NUMERIC_RE.match(decoded):
        return None
    ts = float(decoded)
    if ts > 1e12:
        ts /= 1000.0
    return ts if ts > 1e9 else None


def check_params_freshness(
    cf_params: dict[str, Any] | None,
    *,
    now: float | None = None,
    max_age_sec: float = DEFAULT_MAX_AGE_SECONDS,
) -> tuple[bool, float | None, float | None, str]:
    """Validate freshness of parsed ``__CF$cv$params``.

    Returns ``(is_fresh, timestamp_sec, age_sec, reason)``.
    Any beacon older than ``max_age_sec`` (default ``300.0`` seconds) is stale.
    """
    if not isinstance(cf_params, dict) or not str(cf_params.get("r") or "").strip():
        return (False, None, None, "missing_params")

    if "t" not in cf_params or cf_params.get("t") in (None, ""):
        return (False, None, None, "missing_timestamp")

    ts = decode_cf_param_timestamp(cf_params.get("t"))
    if ts is None:
        return (False, None, None, "invalid_timestamp")

    ref_now = float(time.time() if now is None else now)
    age_sec = ref_now - ts
    if age_sec > float(max_age_sec):
        return (False, ts, age_sec, "stale")
    return (True, ts, age_sec, "fresh")


def _make_result(
    *,
    ok: bool,
    enabled: bool,
    skipped: bool,
    reason: str,
    url: str = "",
    status_code: int = 0,
    cf_params: dict[str, Any] | None = None,
    timestamp: float | None = None,
    age_sec: float | None = None,
    stale: bool = False,
    main_js_url: str = "",
    cookies: dict[str, str] | None = None,
    error: str = "",
) -> dict[str, Any]:
    """Build a pure, JSON-serializable result dict with a stable schema."""
    return {
        "ok": bool(ok),
        "enabled": bool(enabled),
        "skipped": bool(skipped),
        "reason": str(reason),
        "url": str(url or ""),
        "status_code": int(status_code or 0),
        "cf_params": dict(cf_params) if isinstance(cf_params, dict) else None,
        "timestamp": float(timestamp) if timestamp is not None else None,
        "age_sec": float(age_sec) if age_sec is not None else None,
        "stale": bool(stale),
        "main_js_url": str(main_js_url or ""),
        "cookies": dict(cookies or {}),
        "error": str(error or ""),
    }


def parse_beacon_html(
    html: str,
    *,
    target_url: str = "",
    status_code: int = 200,
    now: float | None = None,
    max_age_sec: float = DEFAULT_MAX_AGE_SECONDS,
    enabled: bool = True,
) -> dict[str, Any]:
    """Parse ``window.__CF$cv$params`` and check freshness from HTML offline."""
    cf_params = parse_cf_cv_params(html)
    main_js_url = extract_jsd_script_url(html, target_url)
    if not main_js_url and target_url:
        configured = resolve_main_js_setting()
        if configured.startswith(("http://", "https://", "/")):
            main_js_url = urljoin(target_url, configured)
        elif cf_params is not None:
            main_js_url = urljoin(target_url, DEFAULT_MAIN_JS_PATH)

    if cf_params is None:
        return _make_result(
            ok=False,
            enabled=enabled,
            skipped=True,
            reason="no_cf_params",
            url=target_url,
            status_code=status_code,
            cf_params=None,
            main_js_url=main_js_url,
        )

    is_fresh, ts, age_sec, reason = check_params_freshness(
        cf_params,
        now=now,
        max_age_sec=max_age_sec,
    )
    if not is_fresh:
        return _make_result(
            ok=False,
            enabled=enabled,
            skipped=True,
            reason=reason,
            url=target_url,
            status_code=status_code,
            cf_params=cf_params,
            timestamp=ts,
            age_sec=age_sec,
            stale=(reason == "stale"),
            main_js_url=main_js_url,
        )

    return _make_result(
        ok=True,
        enabled=enabled,
        skipped=False,
        reason="fresh",
        url=target_url,
        status_code=status_code,
        cf_params=cf_params,
        timestamp=ts,
        age_sec=age_sec,
        stale=False,
        main_js_url=main_js_url,
    )


def _session_get(
    session: Any,
    url: str,
    *,
    headers: dict[str, str] | None,
    proxies: dict[str, str] | None,
    timeout: float,
) -> Any:
    kwargs: dict[str, Any] = {"timeout": timeout}
    if headers is not None:
        kwargs["headers"] = headers
    if proxies is not None:
        kwargs["proxies"] = proxies
    try:
        return session.get(url, **kwargs)
    except TypeError:
        kwargs.pop("proxies", None)
        return session.get(url, **kwargs)


def fetch_cf_beacon(
    session: Any,
    target_url: str,
    *,
    headers: dict[str, str] | None = None,
    proxies: dict[str, str] | None = None,
    timeout: float | None = None,
    now: float | None = None,
    max_age_sec: float = DEFAULT_MAX_AGE_SECONDS,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch ``target_url`` via ``session`` and parse ``window.__CF$cv$params``.

    Opt-in: unless ``PAYRAIL_CF_JSD_ENABLED`` is truthy (or ``force=True``),
    returns immediately with ``skipped=True, reason="disabled"`` and performs
    no network I/O.
    """
    enabled = is_cf_jsd_enabled()
    url = str(target_url or "").strip()
    if not force and not enabled:
        return _make_result(
            ok=False,
            enabled=False,
            skipped=True,
            reason="disabled",
            url=url,
        )

    parsed_url = urlparse(url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return _make_result(
            ok=False,
            enabled=True,
            skipped=False,
            reason="invalid_url",
            url=url,
            error="target_url must be an absolute http(s) URL",
        )

    eff_timeout = resolve_timeout_seconds(timeout)
    try:
        resp = _session_get(
            session,
            url,
            headers=headers,
            proxies=proxies,
            timeout=eff_timeout,
        )
    except Exception as exc:
        return _make_result(
            ok=False,
            enabled=True,
            skipped=False,
            reason="fetch_error",
            url=url,
            error=str(exc),
        )

    status_code = int(getattr(resp, "status_code", 0) or 0)
    html = str(getattr(resp, "text", "") or "")
    final_url = str(getattr(resp, "url", "") or url)
    return parse_beacon_html(
        html,
        target_url=final_url,
        status_code=status_code,
        now=now,
        max_age_sec=max_age_sec,
        enabled=True,
    )


def resolve_sandbox_script_path(override: str = "") -> Path:
    """Resolve the JSD Node sandbox script path."""
    explicit = str(override or os.environ.get("PAYRAIL_CF_JSD_SANDBOX_SCRIPT", "") or "").strip()
    if explicit:
        return Path(explicit)
    return Path(__file__).resolve().parent.parent / DEFAULT_SANDBOX_SCRIPT_NAME


def _looks_like_url_or_web_path(value: str) -> bool:
    s = str(value or "").strip()
    return s.startswith(("http://", "https://", "/cdn-cgi/"))


def _sanitized_sandbox_env(
    *,
    params_file: Path,
    main_js_file: Path,
    ship_file: Path,
    target_url: str,
    user_agent: str,
    timeout_sec: float,
) -> dict[str, str]:
    """Minimal environment for the Node sandbox subprocess (no secrets/proxies)."""
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "NODE_PATH", "LANG", "LC_ALL"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["CF_JSD_PARAMS_FILE"] = str(params_file)
    env["CF_JSD_MAIN_JS_FILE"] = str(main_js_file)
    env["CF_JSD_SHIP_FILE"] = str(ship_file)
    env["CF_JSD_URL"] = str(target_url or "")
    if user_agent:
        env["CF_JSD_USER_AGENT"] = str(user_agent)
    env["CF_JSD_TIMEOUT_MS"] = str(max(1000, int(float(timeout_sec) * 1000)))
    return env


def _make_sandbox_result(
    *,
    ok: bool,
    enabled: bool,
    skipped: bool,
    reason: str,
    url: str = "",
    node_bin: str = "",
    sandbox_script: str = "",
    main_js_path: str = "",
    timeout_sec: float = DEFAULT_TIMEOUT_SECONDS,
    returncode: int | None = None,
    ship: list[dict[str, Any]] | None = None,
    stdout: str = "",
    stderr: str = "",
    error: str = "",
) -> dict[str, Any]:
    entries = list(ship or [])
    return {
        "ok": bool(ok),
        "enabled": bool(enabled),
        "skipped": bool(skipped),
        "reason": str(reason),
        "url": str(url or ""),
        "node_bin": str(node_bin or ""),
        "sandbox_script": str(sandbox_script or ""),
        "main_js_path": str(main_js_path or ""),
        "timeout_sec": float(timeout_sec),
        "returncode": int(returncode) if returncode is not None else None,
        "ship": entries,
        "ship_count": len(entries),
        "stdout": str(stdout or ""),
        "stderr": str(stderr or ""),
        "error": str(error or ""),
    }


def _read_ship_file(ship_file: Path) -> tuple[list[dict[str, Any]] | None, str]:
    """Read and normalize the JSON ship file emitted by the Node sandbox."""
    if not ship_file.exists():
        return (None, "noship")
    try:
        raw = ship_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return (None, f"ship_read_error: {exc}")
    if not raw:
        return ([], "")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return (None, f"invalid_ship_json: {exc}")

    items: Any = None
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        for key in ("posts", "requests", "ship", "beacons"):
            if isinstance(parsed.get(key), list):
                items = parsed[key]
                break
        if items is None and parsed.get("url"):
            items = [parsed]
        elif items is None:
            items = []
    else:
        return (None, "invalid_ship_shape")

    normalized = [dict(item) for item in items if isinstance(item, dict)]
    return (normalized, "")


def _prepare_main_js_file(
    tmp_dir: Path,
    *,
    target_url: str,
    main_js: str = "",
    main_js_source: str = "",
    main_js_url: str = "",
    session: Any = None,
    headers: dict[str, str] | None = None,
    proxies: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[Path | None, str, str]:
    """Resolve or fetch main.js into a readable file path.

    Returns ``(path_or_none, reason_on_failure, error_detail)``.
    """
    if main_js_source:
        dst = tmp_dir / "main.js"
        dst.write_text(str(main_js_source), encoding="utf-8")
        return (dst, "", "")

    configured = resolve_main_js_setting(main_js)
    if configured and not _looks_like_url_or_web_path(configured):
        candidate = Path(configured)
        if candidate.is_file():
            return (candidate, "", "")
        return (None, "main_js_not_found", f"configured main.js not found: {candidate}")

    fetch_url = ""
    if configured:
        fetch_url = urljoin(target_url, configured) if target_url else configured
    elif main_js_url:
        fetch_url = urljoin(target_url, main_js_url) if target_url else main_js_url
    elif target_url:
        fetch_url = urljoin(target_url, DEFAULT_MAIN_JS_PATH)

    parsed = urlparse(fetch_url)
    if session is None or not hasattr(session, "get") or parsed.scheme not in ("http", "https") or not parsed.netloc:
        return (None, "missing_main_js", "no local PAYRAIL_CF_JSD_MAIN_JS file or fetchable main_js_url")

    try:
        resp = _session_get(
            session,
            fetch_url,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
        )
    except Exception as exc:
        return (None, "main_js_fetch_error", str(exc))

    status = int(getattr(resp, "status_code", 0) or 0)
    body = str(getattr(resp, "text", "") or "")
    if status != 200 or not body.strip():
        return (None, "main_js_fetch_error", f"main.js HTTP {status}")

    dst = tmp_dir / "main.js"
    dst.write_text(body, encoding="utf-8")
    return (dst, "", "")


def invoke_jsd_sandbox(
    cf_params: dict[str, Any] | None,
    *,
    target_url: str = "",
    session: Any = None,
    main_js: str = "",
    main_js_source: str = "",
    main_js_url: str = "",
    sandbox_script: str = "",
    node_bin: str = "",
    timeout: float | None = None,
    user_agent: str = "",
    headers: dict[str, str] | None = None,
    proxies: dict[str, str] | None = None,
    now: float | None = None,
    max_age_sec: float = DEFAULT_MAX_AGE_SECONDS,
    check_freshness: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Run the Node JSD sandbox in a per-call tempdir and read its ship JSON file.

    Opt-in: unless ``PAYRAIL_CF_JSD_ENABLED`` is truthy (or ``force=True``),
    returns immediately with ``skipped=True, reason="disabled"`` and performs
    zero HTTP or subprocess work.
    """
    enabled = is_cf_jsd_enabled()
    eff_timeout = resolve_timeout_seconds(timeout)
    eff_node = resolve_node_bin(node_bin)
    script_path = resolve_sandbox_script_path(sandbox_script)

    if not force and not enabled:
        return _make_sandbox_result(
            ok=False,
            enabled=False,
            skipped=True,
            reason="disabled",
            url=target_url,
            node_bin=eff_node,
            sandbox_script=str(script_path),
            timeout_sec=eff_timeout,
        )

    if not isinstance(cf_params, dict) or not cf_params:
        return _make_sandbox_result(
            ok=False,
            enabled=True,
            skipped=True,
            reason="missing_params",
            url=target_url,
            node_bin=eff_node,
            sandbox_script=str(script_path),
            timeout_sec=eff_timeout,
        )

    if check_freshness:
        is_fresh, _ts, _age, fresh_reason = check_params_freshness(
            cf_params,
            now=now,
            max_age_sec=max_age_sec,
        )
        if not is_fresh:
            return _make_sandbox_result(
                ok=False,
                enabled=True,
                skipped=True,
                reason=fresh_reason,
                url=target_url,
                node_bin=eff_node,
                sandbox_script=str(script_path),
                timeout_sec=eff_timeout,
            )

    with tempfile.TemporaryDirectory(prefix="payrail-cf-jsd-") as tmp_str:
        tmp_dir = Path(tmp_str)
        main_file, main_reason, main_err = _prepare_main_js_file(
            tmp_dir,
            target_url=target_url,
            main_js=main_js,
            main_js_source=main_js_source,
            main_js_url=main_js_url,
            session=session,
            headers=headers,
            proxies=proxies,
            timeout=eff_timeout,
        )
        if main_file is None:
            return _make_sandbox_result(
                ok=False,
                enabled=True,
                skipped=False,
                reason=main_reason or "missing_main_js",
                url=target_url,
                node_bin=eff_node,
                sandbox_script=str(script_path),
                timeout_sec=eff_timeout,
                error=main_err,
            )

        params_file = tmp_dir / "params.json"
        ship_file = tmp_dir / "ship.json"
        params_payload = {
            "cf_params": dict(cf_params),
            "url": str(target_url or ""),
            "user_agent": str(user_agent or ""),
        }
        params_file.write_text(json.dumps(params_payload, ensure_ascii=False), encoding="utf-8")

        env = _sanitized_sandbox_env(
            params_file=params_file,
            main_js_file=main_file,
            ship_file=ship_file,
            target_url=target_url,
            user_agent=user_agent,
            timeout_sec=eff_timeout,
        )
        cmd = [eff_node, str(script_path), str(params_file), str(main_file), str(ship_file)]

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return _make_sandbox_result(
                ok=False,
                enabled=True,
                skipped=False,
                reason="timeout",
                url=target_url,
                node_bin=eff_node,
                sandbox_script=str(script_path),
                main_js_path=str(main_file),
                timeout_sec=eff_timeout,
                error=f"node sandbox timed out after {eff_timeout}s: {exc}",
            )
        except OSError as exc:
            return _make_sandbox_result(
                ok=False,
                enabled=True,
                skipped=False,
                reason="sandbox_launch_error",
                url=target_url,
                node_bin=eff_node,
                sandbox_script=str(script_path),
                main_js_path=str(main_file),
                timeout_sec=eff_timeout,
                error=str(exc),
            )

        stdout = str(getattr(proc, "stdout", "") or "").strip()
        stderr = str(getattr(proc, "stderr", "") or "").strip()
        returncode = int(getattr(proc, "returncode", 0) or 0)

        entries, ship_err = _read_ship_file(ship_file)
        if entries is None:
            if ship_err == "noship":
                if returncode != 0:
                    return _make_sandbox_result(
                        ok=False,
                        enabled=True,
                        skipped=False,
                        reason="sandbox_error",
                        url=target_url,
                        node_bin=eff_node,
                        sandbox_script=str(script_path),
                        main_js_path=str(main_file),
                        timeout_sec=eff_timeout,
                        returncode=returncode,
                        stdout=stdout,
                        stderr=stderr,
                        error=stderr or stdout or f"sandbox exited with code {returncode}",
                    )
                return _make_sandbox_result(
                    ok=False,
                    enabled=True,
                    skipped=False,
                    reason="noship",
                    url=target_url,
                    node_bin=eff_node,
                    sandbox_script=str(script_path),
                    main_js_path=str(main_file),
                    timeout_sec=eff_timeout,
                    returncode=returncode,
                    stdout=stdout,
                    stderr=stderr,
                )
            return _make_sandbox_result(
                ok=False,
                enabled=True,
                skipped=False,
                reason="invalid_ship",
                url=target_url,
                node_bin=eff_node,
                sandbox_script=str(script_path),
                main_js_path=str(main_file),
                timeout_sec=eff_timeout,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
                error=ship_err,
            )

        if not entries:
            return _make_sandbox_result(
                ok=False,
                enabled=True,
                skipped=False,
                reason="noship",
                url=target_url,
                node_bin=eff_node,
                sandbox_script=str(script_path),
                main_js_path=str(main_file),
                timeout_sec=eff_timeout,
                returncode=returncode,
                ship=[],
                stdout=stdout,
                stderr=stderr,
            )

        return _make_sandbox_result(
            ok=True,
            enabled=True,
            skipped=False,
            reason="ship",
            url=target_url,
            node_bin=eff_node,
            sandbox_script=str(script_path),
            main_js_path=str(main_file),
            timeout_sec=eff_timeout,
            returncode=returncode,
            ship=entries,
            stdout=stdout,
            stderr=stderr,
        )


def collect_jsd_ship(
    session: Any,
    target_url: str,
    *,
    headers: dict[str, str] | None = None,
    proxies: dict[str, str] | None = None,
    main_js: str = "",
    sandbox_script: str = "",
    node_bin: str = "",
    timeout: float | None = None,
    user_agent: str = "",
    now: float | None = None,
    max_age_sec: float = DEFAULT_MAX_AGE_SECONDS,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch beacon HTML via ``session`` and invoke the Node sandbox to collect ship entries.

    Disabled by default unless ``PAYRAIL_CF_JSD_ENABLED`` is truthy (or ``force=True``).
    Performs no HTTP replay or cookie extraction in this chunk.
    """
    enabled = is_cf_jsd_enabled()
    eff_timeout = resolve_timeout_seconds(timeout)
    eff_node = resolve_node_bin(node_bin)
    script_path = resolve_sandbox_script_path(sandbox_script)

    if not force and not enabled:
        return _make_sandbox_result(
            ok=False,
            enabled=False,
            skipped=True,
            reason="disabled",
            url=target_url,
            node_bin=eff_node,
            sandbox_script=str(script_path),
            timeout_sec=eff_timeout,
        )

    beacon = fetch_cf_beacon(
        session,
        target_url,
        headers=headers,
        proxies=proxies,
        timeout=eff_timeout,
        now=now,
        max_age_sec=max_age_sec,
        force=force,
    )
    if not beacon["ok"]:
        return _make_sandbox_result(
            ok=False,
            enabled=beacon["enabled"],
            skipped=beacon["skipped"],
            reason=beacon["reason"],
            url=beacon["url"],
            node_bin=eff_node,
            sandbox_script=str(script_path),
            timeout_sec=eff_timeout,
            error=beacon["error"],
        )

    return invoke_jsd_sandbox(
        beacon["cf_params"],
        target_url=beacon["url"] or target_url,
        session=session,
        main_js=main_js,
        main_js_url=beacon["main_js_url"],
        sandbox_script=sandbox_script,
        node_bin=eff_node,
        timeout=eff_timeout,
        user_agent=user_agent,
        headers=headers,
        proxies=proxies,
        now=now,
        max_age_sec=max_age_sec,
        check_freshness=False,
        force=force,
    )


def process_ship_result(
    ship_path: str | Path,
    session: Any = None,
    base_url: str = "",
    extra_headers: Mapping[str, Any] | None = None,
    allowed_cookie_names: Iterable[str] | None = None,
    replay: bool = False,
) -> dict[str, Any]:
    """Delegate local ship-ledger processing to ``request_ledger.process_ledger``."""
    return request_ledger.process_ledger(
        ship_path,
        session=session,
        base_url=base_url,
        extra_headers=extra_headers,
        allowed_cookie_names=allowed_cookie_names,
        replay=replay,
    )


def run_local_sandbox_with_ledger(
    cf_params: dict[str, Any] | None,
    *,
    target_url: str = "",
    session: Any = None,
    main_js: str = "",
    main_js_source: str = "",
    main_js_url: str = "",
    sandbox_script: str = "",
    node_bin: str = "",
    timeout: float | None = None,
    user_agent: str = "",
    headers: dict[str, str] | None = None,
    proxies: dict[str, str] | None = None,
    now: float | None = None,
    max_age_sec: float = DEFAULT_MAX_AGE_SECONDS,
    check_freshness: bool = True,
    force: bool = False,
    process_ledger_enabled: bool = False,
    replay: bool = False,
    ship_path: str | Path | None = None,
    base_url: str = "",
    extra_headers: Mapping[str, Any] | None = None,
    allowed_cookie_names: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Invoke the local sandbox and optionally process its ship ledger.

    Both ledger processing and replay are opt-in and disabled by default.
    Merges sandbox and ledger outputs into a JSON-serializable dict.
    """
    sandbox_res = invoke_jsd_sandbox(
        cf_params,
        target_url=target_url,
        session=session,
        main_js=main_js,
        main_js_source=main_js_source,
        main_js_url=main_js_url,
        sandbox_script=sandbox_script,
        node_bin=node_bin,
        timeout=timeout,
        user_agent=user_agent,
        headers=headers,
        proxies=proxies,
        now=now,
        max_age_sec=max_age_sec,
        check_freshness=check_freshness,
        force=force,
    )

    merged: dict[str, Any] = dict(sandbox_res)
    empty_ledger: dict[str, Any] = {"records": [], "replayed": 0, "cookies": {}}
    merged["ledger_processed"] = False
    merged["ledger"] = dict(empty_ledger)
    merged["records"] = []
    merged["replayed"] = 0
    merged["cookies"] = {}

    if not sandbox_res.get("ok") or not (process_ledger_enabled or replay):
        return merged

    if ship_path is not None:
        ledger_res = process_ship_result(
            ship_path,
            session=session,
            base_url=base_url,
            extra_headers=extra_headers,
            allowed_cookie_names=allowed_cookie_names,
            replay=bool(replay),
        )
    else:
        with tempfile.TemporaryDirectory(prefix="payrail-ledger-") as tmp_str:
            tmp_ship = Path(tmp_str) / "ship.json"
            tmp_ship.write_text(
                json.dumps(list(sandbox_res.get("ship") or []), ensure_ascii=False),
                encoding="utf-8",
            )
            ledger_res = process_ship_result(
                tmp_ship,
                session=session,
                base_url=base_url,
                extra_headers=extra_headers,
                allowed_cookie_names=allowed_cookie_names,
                replay=bool(replay),
            )

    records = list(ledger_res.get("records") or [])
    replayed = int(ledger_res.get("replayed") or 0)
    cookies = dict(ledger_res.get("cookies") or {})
    merged["ledger_processed"] = True
    merged["ledger"] = {
        "records": records,
        "replayed": replayed,
        "cookies": cookies,
    }
    merged["records"] = list(records)
    merged["replayed"] = replayed
    merged["cookies"] = dict(cookies)
    return merged
