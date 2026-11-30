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
import time
from typing import Any
from urllib.parse import urljoin, urlparse

CF_COOKIE_NAMES: tuple[str, ...] = ("cf_clearance", "__cf_bm", "_cfuvid", "__cflb")
DEFAULT_MAX_AGE_SECONDS: float = 300.0
DEFAULT_TIMEOUT_SECONDS: float = 15.0
DEFAULT_MAIN_JS_PATH: str = "/cdn-cgi/challenge-platform/scripts/jsd/main.js"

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
