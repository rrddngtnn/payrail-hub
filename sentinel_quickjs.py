"""QuickJS-driven Sentinel token generator.

Adapted from
https://github.com/zc-zhangchen/any-auto-register
platforms/chatgpt/sentinel_browser.py:`_get_sentinel_token_via_quickjs`
+ scripts/js/openai_sentinel_quickjs.js (MIT License).

Why this exists:
  Pure-Python `sentinel.py` computes a synthetic PoW that *passes* OpenAI's
  surface validation (200 OK on `/sentinel/req`, `/authorize/continue`, etc.)
  but the OTP-dispatch service runs the actual sentinel SDK JS server-side
  to verify the token. Our synthetic token fails the deeper check → email
  silent-drop. To pass, we must run OpenAI's real `sdk.js` (downloaded from
  `sentinel.openai.com/sentinel/<ver>/sdk.js`) inside a JS VM and emit the
  same token the real browser would.

Implementation:
  - Spawn `node -e <wrapper>` per token request
  - Wrapper loads OpenAI's sdk.js + `openai_sentinel_quickjs.js` (a thin
    adapter that exposes `requirements`/`solve` actions over stdin/stdout)
  - Two passes: action=requirements → `request_p`, then `/sentinel/req` →
    challenge, then action=solve → `final_p` + `t`
  - Returns the same JSON-string shape `{p, t, c, id, flow}` as our
    pure-Python `build_sentinel_token`, so callers don't need to change

Public API:
  - `get_sentinel_token_via_quickjs(session, device_id, *, flow=..., ...) -> str | None`
  - `get_sentinel_context_via_quickjs(session, device_id, *, flow=..., ...) -> dict`
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


DEFAULT_SENTINEL_VERSION = "20260810913b"
SENTINEL_FRAME_URL = "https://sentinel.openai.com/backend-api/sentinel/frame.html"
_SENTINEL_VERSION_RE = re.compile(r"/sentinel/([0-9a-f]{8,20})/sdk\.js")
_CACHED_SENTINEL_VERSION: Optional[str] = None
_OAI_SC_COOKIE_RE = re.compile(r'(?:^|[,;\s])oai-sc="?(?P<val>[^";,\r\n\s]*)"?')
_THREAD_STATE = threading.local()

SENTINEL_REQ_URL = "https://sentinel.openai.com/backend-api/sentinel/req"


def _set_last_oai_sc(value: str) -> None:
    _THREAD_STATE.last_oai_sc = str(value or "").strip()


def _get_last_oai_sc() -> str:
    return str(getattr(_THREAD_STATE, "last_oai_sc", "") or "").strip()


def _set_last_so_token(value: Optional[str]) -> None:
    _THREAD_STATE.last_so_token = str(value or "").strip() or None


def _get_last_so_token() -> Optional[str]:
    val = getattr(_THREAD_STATE, "last_so_token", None)
    return str(val).strip() if val else None


def _extract_oai_sc_from_response(resp: Any) -> str:
    """Extract `oai-sc` cookie value from Set-Cookie response headers or response cookies."""
    headers = getattr(resp, "headers", None)
    cookie_headers: list[str] = []
    if headers is not None:
        if hasattr(headers, "get_list"):
            try:
                for item in headers.get_list("set-cookie") or []:
                    if item:
                        cookie_headers.append(str(item))
            except Exception:
                pass
        if not cookie_headers and hasattr(headers, "multi_items"):
            try:
                for k, v in headers.multi_items():
                    if str(k).lower() == "set-cookie" and v:
                        cookie_headers.append(str(v))
            except Exception:
                pass
        if not cookie_headers and hasattr(headers, "items"):
            try:
                for k, v in headers.items():
                    if str(k).lower() == "set-cookie" and v:
                        if isinstance(v, (list, tuple)):
                            cookie_headers.extend(str(item) for item in v if item)
                        else:
                            cookie_headers.append(str(v))
            except Exception:
                pass

    seen_in_header = False
    found = ""
    for raw in cookie_headers:
        for match in _OAI_SC_COOKIE_RE.finditer(raw):
            seen_in_header = True
            val = (match.group("val") or "").strip()
            lower_raw = raw.lower()
            if not val or re.search(r";\s*max-age\s*=\s*-?0+(?:\s*;|\s*$)", lower_raw):
                found = ""
            else:
                found = val
    if seen_in_header:
        return found

    cookies = getattr(resp, "cookies", None)
    if cookies is not None:
        if hasattr(cookies, "get"):
            try:
                val = cookies.get("oai-sc")
                if val:
                    return str(val).strip()
            except Exception:
                pass
        try:
            for cookie in cookies:
                if getattr(cookie, "name", "") == "oai-sc":
                    val = str(getattr(cookie, "value", "") or "").strip()
                    if val:
                        return val
        except Exception:
            pass
    return ""


def __getattr__(name: str) -> str:
    if name == "SENTINEL_VERSION":
        return discover_sentinel_version()
    if name == "SENTINEL_SDK_URL":
        return f"https://sentinel.openai.com/sentinel/{discover_sentinel_version()}/sdk.js"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _looks_like_js_sdk(content: bytes) -> bool:
    """Reject empty payloads and HTML/XML error or challenge pages masquerading as sdk.js."""
    if not content:
        return False
    head = content[:2048].decode("utf-8", errors="ignore").lstrip()
    if not head:
        return False
    lower_head = head.lower()
    if lower_head.startswith(("<!doctype", "<html", "<head", "<body", "<script", "<?xml", "<")):
        return False
    if "<html" in lower_head[:512] or "<!doctype html" in lower_head[:512]:
        return False
    return True


def _extract_session_user_agent(session: Any, user_agent: str = "") -> str:
    explicit = str(user_agent or "").strip()
    if explicit:
        return explicit
    headers = getattr(session, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        try:
            for key in ("User-Agent", "user-agent"):
                val = str(headers.get(key) or "").strip()
                if val:
                    return val
        except Exception:
            pass
    return ""


def _normalize_so_token(
    raw_so: Any,
    *,
    expected_c: str = "",
    expected_id: str = "",
    expected_flow: str = "",
) -> Optional[str]:
    """Validate and normalize OpenAI-Sentinel-SO-Token, requiring c, id, and flow."""
    if not raw_so:
        return None
    exp_c = str(expected_c or "").strip()
    exp_id = str(expected_id or "").strip()
    exp_flow = str(expected_flow or "").strip()

    obj: Optional[dict[str, Any]] = None
    if isinstance(raw_so, dict):
        obj = dict(raw_so)
    else:
        text = str(raw_so).strip()
        if not text:
            return None
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except Exception:
                return None
            if not isinstance(parsed, dict):
                return None
            obj = dict(parsed)
        else:
            # Plain snapshot proof from a same-challenge JS solve: bind to c/id/flow only when all three exist.
            if not (exp_c and exp_id and exp_flow):
                return None
            obj = {"so": text, "c": exp_c, "id": exp_id, "flow": exp_flow}

    c_val = str(obj.get("c") or "").strip()
    id_val = str(obj.get("id") or "").strip()
    flow_val = str(obj.get("flow") or "").strip()
    if not (c_val and id_val and flow_val):
        return None
    if exp_c and c_val != exp_c:
        return None
    if exp_id and id_val != exp_id:
        return None
    if exp_flow and flow_val != exp_flow:
        return None
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def so_token_matches_primary(primary_token: str, so_token: str) -> bool:
    """Return True only if so_token has non-empty c/id/flow matching primary_token."""
    if not so_token:
        return False
    try:
        so_obj = json.loads(so_token) if isinstance(so_token, str) else so_token
    except Exception:
        return False
    if not isinstance(so_obj, dict):
        return False
    so_c = str(so_obj.get("c") or "").strip()
    so_id = str(so_obj.get("id") or "").strip()
    so_flow = str(so_obj.get("flow") or "").strip()
    if not (so_c and so_id and so_flow):
        return False
    if not primary_token:
        return True
    try:
        prim_obj = json.loads(primary_token) if isinstance(primary_token, str) else primary_token
    except Exception:
        return False
    if not isinstance(prim_obj, dict):
        return False
    prim_c = str(prim_obj.get("c") or "").strip()
    prim_id = str(prim_obj.get("id") or "").strip()
    prim_flow = str(prim_obj.get("flow") or "").strip()
    if not (prim_c and prim_id and prim_flow):
        return False
    return so_c == prim_c and so_id == prim_id and so_flow == prim_flow


def _session_request(session: Any, method: str, url: str, *, proxies: Optional[dict[str, str]] = None, **kwargs: Any) -> Any:
    fn = getattr(session, method.lower())
    if proxies:
        try:
            return fn(url, proxies=proxies, **kwargs)
        except TypeError:
            pass
    return fn(url, **kwargs)


def discover_sentinel_version(
    *,
    force_refresh: bool = False,
    timeout: float = 5.0,
    session: Any = None,
    proxy: str = "",
    user_agent: str = "",
    accept_language: str = "",
) -> str:
    """Auto-discover live Sentinel SDK version from frame.html with per-process cache.

    Respects PAYRAIL_SENTINEL_VERSION env override. Uses the caller's session/proxy/UA
    when available, falling back to DEFAULT_SENTINEL_VERSION on any error (offline-safe).
    """
    global _CACHED_SENTINEL_VERSION
    env_ver = (os.environ.get("PAYRAIL_SENTINEL_VERSION") or "").strip()
    if env_ver:
        return env_ver
    if _CACHED_SENTINEL_VERSION and not force_refresh:
        return _CACHED_SENTINEL_VERSION
    resolved_ua = _extract_session_user_agent(session, user_agent) or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    resolved_al = str(accept_language or "").strip() or "en-US,en;q=0.9"
    effective_proxy = _extract_session_proxy(session, proxy)
    headers = {
        "User-Agent": resolved_ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": resolved_al,
    }
    try:
        html = ""
        if session is not None and hasattr(session, "get"):
            resp = _session_request(
                session,
                "get",
                SENTINEL_FRAME_URL,
                headers=headers,
                proxies={"http": effective_proxy, "https": effective_proxy} if effective_proxy else None,
                timeout=timeout,
            )
            if getattr(resp, "status_code", 0) == 200:
                html = str(getattr(resp, "text", "") or "")
        else:
            req = urllib.request.Request(SENTINEL_FRAME_URL, headers=headers)
            if effective_proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": effective_proxy, "https": effective_proxy})
                )
                with opener.open(req, timeout=timeout) as resp:
                    raw = resp.read(256 * 1024)
            else:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read(256 * 1024)
            html = raw.decode("utf-8", errors="ignore")
        match = _SENTINEL_VERSION_RE.search(html)
        if match:
            _CACHED_SENTINEL_VERSION = match.group(1)
            return _CACHED_SENTINEL_VERSION
    except Exception as exc:
        logger.debug("Sentinel version discovery failed, falling back to %s: %s", DEFAULT_SENTINEL_VERSION, exc)
    _CACHED_SENTINEL_VERSION = DEFAULT_SENTINEL_VERSION
    return _CACHED_SENTINEL_VERSION


def _extract_session_proxy(session: Any, proxy: str = "") -> str:
    explicit = str(proxy or "").strip()
    if explicit:
        return explicit
    proxies = getattr(session, "proxies", None)
    if isinstance(proxies, dict):
        for key in ("https", "http", "all"):
            val = str(proxies.get(key) or "").strip()
            if val:
                return val
    return ""


_COMMON_NODE_PATHS: tuple[Path, ...] = (
    Path("/usr/local/bin/node"),
    Path("/usr/bin/node"),
)


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _nvm_version_sort_key(version_dir_name: str) -> tuple[int, int, int, int, str]:
    match = re.match(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$", version_dir_name)
    if not match:
        return (-1, -1, -1, 0, version_dir_name)
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    suffix = (match.group(4) or "").strip()
    is_stable = 1 if not suffix else 0
    return (major, minor, patch, is_stable, version_dir_name)


def _resolve_node_binary() -> str:
    """Discover Node.js binary: env overrides -> PATH -> NVM (newest) -> common /usr paths."""
    for env_key in ("PAYRAIL_NODE_PATH", "OPENAI_SENTINEL_NODE_PATH"):
        configured = os.getenv(env_key, "").strip()
        if configured:
            return configured

    which_node = shutil.which("node")
    if which_node:
        return which_node

    nvm_roots: list[Path] = []
    nvm_dir = os.getenv("NVM_DIR", "").strip()
    if nvm_dir:
        nvm_roots.append(Path(nvm_dir).expanduser())
    try:
        default_nvm = Path.home() / ".nvm"
        if default_nvm not in nvm_roots:
            nvm_roots.append(default_nvm)
    except (RuntimeError, OSError):
        pass

    for nvm_root in nvm_roots:
        versions_dir = nvm_root / "versions" / "node"
        try:
            if not versions_dir.is_dir():
                continue
            version_dirs = sorted(
                (entry for entry in versions_dir.iterdir() if entry.is_dir()),
                key=lambda entry: _nvm_version_sort_key(entry.name),
                reverse=True,
            )
        except OSError:
            continue
        for ver_dir in version_dirs:
            candidate = ver_dir / "bin" / "node"
            if _is_executable_file(candidate):
                return str(candidate)

    for candidate in _COMMON_NODE_PATHS:
        if _is_executable_file(candidate):
            return str(candidate)

    return "node"


def _quickjs_script_path() -> Path:
    return Path(__file__).resolve().parent / "openai_sentinel_quickjs.js"


def _timeout_sec(timeout_ms: int, *, grace_sec: float = 0.0) -> float:
    base = max(0.5, float(timeout_ms) / 1000.0)
    return base + max(0.0, float(grace_sec))


def _ensure_sdk_file(
    session: Any,
    timeout_ms: int,
    *,
    version: Optional[str] = None,
    proxy: str = "",
    user_agent: str = "",
    accept_language: str = "",
) -> Path:
    """Download OpenAI's actual sdk.js to /tmp cache (one-shot per version).

    Validates cached and freshly downloaded bytes look like JavaScript (not an
    HTML challenge/error page) before reusing or saving.
    """
    effective_proxy = _extract_session_proxy(session, proxy)
    resolved_ua = _extract_session_user_agent(session, user_agent)
    resolved_al = str(accept_language or "").strip() or "en-US,en;q=0.9"
    ver = (
        version
        or discover_sentinel_version(
            session=session,
            proxy=effective_proxy,
            user_agent=resolved_ua,
            accept_language=resolved_al,
        )
    ).strip() or DEFAULT_SENTINEL_VERSION
    sdk_url = f"https://sentinel.openai.com/sentinel/{ver}/sdk.js"
    cache_dir = Path(tempfile.gettempdir()) / "openai-sentinel-demo" / ver
    cache_dir.mkdir(parents=True, exist_ok=True)
    sdk_file = cache_dir / "sdk.js"
    if sdk_file.exists() and sdk_file.stat().st_size > 0:
        try:
            cached_bytes = sdk_file.read_bytes()
        except Exception:
            cached_bytes = b""
        if _looks_like_js_sdk(cached_bytes):
            return sdk_file
        try:
            sdk_file.unlink()
        except OSError:
            pass

    headers = {
        "accept": "*/*",
        "accept-language": resolved_al,
        "referer": f"https://sentinel.openai.com/backend-api/sentinel/frame.html?sv={ver}",
        "sec-fetch-dest": "script",
        "sec-fetch-mode": "no-cors",
        "sec-fetch-site": "same-site",
    }
    if resolved_ua:
        headers["user-agent"] = resolved_ua

    resp = _session_request(
        session,
        "get",
        sdk_url,
        headers=headers,
        proxies={"http": effective_proxy, "https": effective_proxy} if effective_proxy else None,
        timeout=_timeout_sec(timeout_ms),
    )
    if getattr(resp, "status_code", 0) != 200:
        raise RuntimeError(f"Failed to download sdk.js: HTTP {resp.status_code}")
    content = getattr(resp, "content", b"") or (resp.text or "").encode()
    if not content:
        raise RuntimeError("Failed to download sdk.js: empty response")
    if not _looks_like_js_sdk(content):
        raise RuntimeError("Failed to download sdk.js: response looks like HTML instead of JS")
    sdk_file.write_bytes(content)
    return sdk_file


_WRAPPER_JS = """
const fs = require('fs');
const http = require('http');
const https = require('https');
const tls = require('tls');
const zlib = require('zlib');
const timeoutMs = Number(process.env.OPENAI_SENTINEL_VM_TIMEOUT_MS || '10000');
const sdkFile = process.env.OPENAI_SENTINEL_SDK_FILE;
const scriptFile = process.env.OPENAI_SENTINEL_QUICKJS_SCRIPT;
const realSetTimeout = globalThis.setTimeout.bind(globalThis);
const realClearTimeout = globalThis.clearTimeout.bind(globalThis);

function normalizeHeaders(input) {
  const out = {};
  if (!input) return out;
  if (typeof input.forEach === 'function') {
    input.forEach((v, k) => { out[String(k)] = String(v); });
  } else if (Array.isArray(input)) {
    for (const pair of input) {
      if (Array.isArray(pair) && pair.length >= 2) out[String(pair[0])] = String(pair[1]);
    }
  } else if (typeof input === 'object') {
    for (const k of Object.keys(input)) {
      if (input[k] !== undefined) out[k] = String(input[k]);
    }
  }
  return out;
}

function normalizeBody(body) {
  if (body == null) return null;
  if (Buffer.isBuffer(body)) return body;
  if (typeof body === 'string') return Buffer.from(body, 'utf8');
  if (ArrayBuffer.isView(body)) return Buffer.from(body.buffer, body.byteOffset, body.byteLength);
  if (body instanceof ArrayBuffer) return Buffer.from(body);
  return Buffer.from(String(body), 'utf8');
}

function decodeBody(buf, encoding) {
  const enc = String(encoding || '').toLowerCase().trim();
  try {
    if (enc === 'gzip') return zlib.gunzipSync(buf);
    if (enc === 'deflate') return zlib.inflateSync(buf);
    if (enc === 'br' && typeof zlib.brotliDecompressSync === 'function') return zlib.brotliDecompressSync(buf);
  } catch (_e) {}
  return buf;
}

function buildFetchResponse(statusCode, statusMessage, rawHeaders, bodyBuf, finalUrl) {
  const hdrs = typeof Headers === 'function' ? new Headers() : null;
  const lowerMap = {};
  for (const k of Object.keys(rawHeaders || {})) {
    const val = Array.isArray(rawHeaders[k]) ? rawHeaders[k].join(', ') : String(rawHeaders[k] == null ? '' : rawHeaders[k]);
    lowerMap[k.toLowerCase()] = val;
    if (hdrs) {
      try { hdrs.append(k, val); } catch (_e) {}
    }
  }
  const headersObj = hdrs || {
    get(name) {
      const v = lowerMap[String(name || '').toLowerCase()];
      return v === undefined ? null : v;
    },
    has(name) {
      return Object.prototype.hasOwnProperty.call(lowerMap, String(name || '').toLowerCase());
    },
    forEach(cb) {
      for (const k of Object.keys(lowerMap)) cb(lowerMap[k], k, this);
    },
    entries() {
      return Object.entries(lowerMap)[Symbol.iterator]();
    },
  };
  return {
    status: statusCode,
    statusText: statusMessage || '',
    ok: statusCode >= 200 && statusCode < 300,
    url: finalUrl,
    headers: headersObj,
    async text() { return bodyBuf.toString('utf8'); },
    async json() { return JSON.parse(bodyBuf.toString('utf8')); },
    async arrayBuffer() {
      return bodyBuf.buffer.slice(bodyBuf.byteOffset, bodyBuf.byteOffset + bodyBuf.byteLength);
    },
    clone() {
      return buildFetchResponse(statusCode, statusMessage, rawHeaders, bodyBuf, finalUrl);
    },
  };
}

function proxyFetch(url, init, proxy) {
  const proxyRaw = String(proxy || '').trim();
  if (!proxyRaw) {
    if (typeof fetch !== 'function') {
      return Promise.reject(new Error('global fetch unavailable'));
    }
    return fetch(url, init);
  }

  const targetHref = typeof url === 'string' ? url : (url && url.url ? url.url : String(url));
  const targetUrl = new URL(targetHref);
  const normalizedProxy = /^[a-z]+:\\/\\//i.test(proxyRaw) ? proxyRaw : ('http://' + proxyRaw);
  const proxyUrl = new URL(normalizedProxy);
  const proxyPort = Number(proxyUrl.port) || (proxyUrl.protocol === 'https:' ? 443 : 80);
  const proxyMod = proxyUrl.protocol === 'https:' ? https : http;
  const targetPort = Number(targetUrl.port) || (targetUrl.protocol === 'https:' ? 443 : 80);

  const reqInit = init || {};
  const method = String(reqInit.method || 'GET').toUpperCase();
  const reqHeaders = normalizeHeaders(reqInit.headers);
  const bodyBuf = normalizeBody(reqInit.body);
  if (bodyBuf && !Object.keys(reqHeaders).some((k) => k.toLowerCase() === 'content-length')) {
    reqHeaders['Content-Length'] = String(bodyBuf.length);
  }

  let proxyAuthHeader = '';
  if (proxyUrl.username || proxyUrl.password) {
    const rawAuth = decodeURIComponent(proxyUrl.username || '') + ':' + decodeURIComponent(proxyUrl.password || '');
    proxyAuthHeader = 'Basic ' + Buffer.from(rawAuth, 'utf8').toString('base64');
  }

  return new Promise((resolve, reject) => {
    let settled = false;
    const finishResolve = (val) => { if (!settled) { settled = true; resolve(val); } };
    const finishReject = (err) => { if (!settled) { settled = true; reject(err); } };

    const handleResponse = (res) => {
      const chunks = [];
      res.on('data', (chunk) => chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)));
      res.on('end', () => {
        const rawBuf = Buffer.concat(chunks);
        const decoded = decodeBody(rawBuf, res.headers && res.headers['content-encoding']);
        finishResolve(buildFetchResponse(res.statusCode || 0, res.statusMessage || '', res.headers || {}, decoded, targetUrl.href));
      });
      res.on('error', (err) => finishReject(new Error('Proxy response error: ' + (err && err.message ? err.message : String(err)))));
    };

    if (targetUrl.protocol === 'https:') {
      const authority = targetUrl.hostname + ':' + targetPort;
      const connectHeaders = { Host: authority };
      if (proxyAuthHeader) connectHeaders['Proxy-Authorization'] = proxyAuthHeader;

      const connectReq = proxyMod.request({
        hostname: proxyUrl.hostname,
        port: proxyPort,
        method: 'CONNECT',
        path: authority,
        headers: connectHeaders,
        agent: false,
      });

      connectReq.setTimeout(timeoutMs, () => {
        connectReq.destroy(new Error('Proxy CONNECT timeout'));
      });

      connectReq.on('error', (err) => {
        finishReject(new Error('Proxy CONNECT error: ' + (err && err.message ? err.message : String(err))));
      });

      connectReq.on('connect', (connectRes, socket) => {
        if (connectRes.statusCode !== 200) {
          socket.destroy();
          finishReject(new Error('Proxy CONNECT failed: HTTP ' + connectRes.statusCode));
          return;
        }
        socket.on('error', (err) => finishReject(new Error('Proxy tunnel error: ' + (err && err.message ? err.message : String(err)))));
        const tlsSocket = tls.connect({
          socket: socket,
          servername: targetUrl.hostname,
        });
        tlsSocket.on('error', (err) => finishReject(new Error('Proxy TLS error: ' + (err && err.message ? err.message : String(err)))));

        const req = https.request({
          hostname: targetUrl.hostname,
          port: targetPort,
          path: (targetUrl.pathname || '/') + (targetUrl.search || ''),
          method: method,
          headers: reqHeaders,
          agent: false,
          createConnection: () => tlsSocket,
        }, handleResponse);

        req.setTimeout(timeoutMs, () => {
          req.destroy(new Error('Proxy HTTPS request timeout'));
        });
        req.on('error', (err) => finishReject(new Error('Proxy HTTPS error: ' + (err && err.message ? err.message : String(err)))));
        if (bodyBuf) req.write(bodyBuf);
        req.end();
      });

      connectReq.end();
      return;
    }

    const httpHeaders = Object.assign({ Host: targetUrl.host }, reqHeaders);
    if (proxyAuthHeader) httpHeaders['Proxy-Authorization'] = proxyAuthHeader;
    const req = proxyMod.request({
      hostname: proxyUrl.hostname,
      port: proxyPort,
      path: targetUrl.href,
      method: method,
      headers: httpHeaders,
      agent: false,
    }, handleResponse);
    req.setTimeout(timeoutMs, () => {
      req.destroy(new Error('Proxy HTTP request timeout'));
    });
    req.on('error', (err) => finishReject(new Error('Proxy HTTP error: ' + (err && err.message ? err.message : String(err)))));
    if (bodyBuf) req.write(bodyBuf);
    req.end();
  });
}

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => { input += chunk; });
process.stdin.on('end', async () => {
  try {
    const payload = JSON.parse(input || '{}');
    const proxyStr = String(payload.proxy || '').trim();
    delete payload.proxy;
    globalThis.__payload_json = JSON.stringify(payload);
    globalThis.__sdk_source = fs.readFileSync(sdkFile, 'utf8');
    globalThis.__vm_done = false;
    globalThis.__vm_output_json = '';
    globalThis.__vm_error = '';
    globalThis.__real_setTimeout = realSetTimeout;
    globalThis.__real_clearTimeout = realClearTimeout;
    if (payload.action === 'observer' || payload.action === 'token') {
      if (proxyStr) {
        globalThis.__real_fetch = (url, init) => proxyFetch(url, init, proxyStr);
      } else {
        globalThis.__real_fetch = (typeof fetch === 'function') ? fetch.bind(globalThis) : undefined;
      }
    }
    const script = fs.readFileSync(scriptFile, 'utf8');
    eval(script);

    const started = Date.now();
    while (!globalThis.__vm_done) {
      if ((Date.now() - started) > timeoutMs) {
        throw new Error('QuickJS script timeout');
      }
      await new Promise((resolve) => realSetTimeout(resolve, 1));
    }

    if (String(globalThis.__vm_error || '').trim()) {
      throw new Error(String(globalThis.__vm_error));
    }

    process.stdout.write(String(globalThis.__vm_output_json || ''));
  } catch (err) {
    const msg = err && err.stack ? String(err.stack) : String(err);
    process.stderr.write(msg);
    process.exit(1);
  }
});
""".strip()


def _sanitized_node_env(
    sdk_file: Path,
    quickjs_script: Path,
    timeout_ms: int,
    *,
    node_binary: Optional[str] = None,
) -> dict[str, str]:
    """Minimal environment for the child Node VM — never forward secrets/proxy creds."""
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "NODE_PATH", "LANG", "LC_ALL"):
        val = os.environ.get(key)
        if val:
            env[key] = val

    resolved_node = (node_binary if node_binary is not None else _resolve_node_binary()).strip()
    node_dir = ""
    if resolved_node:
        if os.path.dirname(resolved_node):
            node_dir = os.path.dirname(os.path.abspath(resolved_node))
        else:
            located = shutil.which(resolved_node)
            if located:
                node_dir = os.path.dirname(os.path.abspath(located))

    existing_path = env.get("PATH", "")
    path_entries = [p for p in existing_path.split(os.pathsep) if p] if existing_path else []
    if node_dir:
        norm_node_dir = os.path.normpath(node_dir)
        if not any(os.path.normpath(entry) == norm_node_dir for entry in path_entries):
            path_entries.insert(0, node_dir)
    if path_entries:
        env["PATH"] = os.pathsep.join(path_entries)

    env["OPENAI_SENTINEL_SDK_FILE"] = str(sdk_file)
    env["OPENAI_SENTINEL_QUICKJS_SCRIPT"] = str(quickjs_script)
    env["OPENAI_SENTINEL_VM_TIMEOUT_MS"] = str(min(timeout_ms, 60000))
    return env


def _run_quickjs_action(
    *,
    action: str,
    sdk_file: Path,
    quickjs_script: Path,
    payload: dict,
    timeout_ms: int,
) -> dict:
    body = dict(payload)
    body["action"] = action
    node_bin = _resolve_node_binary()
    proc = subprocess.run(
        [node_bin, "-e", _WRAPPER_JS],
        input=json.dumps(body, ensure_ascii=False),
        text=True,
        capture_output=True,
        timeout=_timeout_sec(timeout_ms, grace_sec=min(1.0, max(0.25, float(timeout_ms) / 4000.0))),
        env=_sanitized_node_env(sdk_file, quickjs_script, timeout_ms, node_binary=node_bin),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"QuickJS execution failed: {(proc.stderr or proc.stdout or 'unknown').strip()[:300]}")
    out = (proc.stdout or "").strip()
    if not out:
        raise RuntimeError("QuickJS returned empty output")
    data = json.loads(out)
    if not isinstance(data, dict):
        raise RuntimeError("QuickJS output is not a JSON object")
    return data


def _fetch_sentinel_challenge(
    session: Any,
    *,
    device_id: str,
    flow: str,
    request_p: str,
    timeout_ms: int,
    version: Optional[str] = None,
    proxy: str = "",
    user_agent: str = "",
    accept_language: str = "",
) -> dict:
    effective_proxy = _extract_session_proxy(session, proxy)
    resolved_ua = _extract_session_user_agent(session, user_agent)
    resolved_al = str(accept_language or "").strip() or "en-US,en;q=0.9"
    ver = (
        version
        or discover_sentinel_version(
            session=session,
            proxy=effective_proxy,
            user_agent=resolved_ua,
            accept_language=resolved_al,
        )
    ).strip() or DEFAULT_SENTINEL_VERSION
    body = {"p": request_p, "id": device_id, "flow": flow}
    headers = {
        "origin": "https://sentinel.openai.com",
        "referer": f"https://sentinel.openai.com/backend-api/sentinel/frame.html?sv={ver}",
        "content-type": "text/plain;charset=UTF-8",
        "accept": "*/*",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": resolved_al,
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
    }
    if resolved_ua:
        headers["user-agent"] = resolved_ua
    resp = _session_request(
        session,
        "post",
        SENTINEL_REQ_URL,
        data=json.dumps(body, separators=(",", ":")),
        headers=headers,
        proxies={"http": effective_proxy, "https": effective_proxy} if effective_proxy else None,
        timeout=_timeout_sec(timeout_ms),
    )
    if getattr(resp, "status_code", 0) != 200:
        raise RuntimeError(f"/sentinel/req HTTP {resp.status_code}")
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Sentinel challenge response is not a JSON object")
    _set_last_oai_sc(_extract_oai_sc_from_response(resp))
    return payload


def _resolve_languages(
    *,
    language: str = "",
    accept_language: str = "",
    languages: Optional[list[str]] = None,
) -> tuple[str, list[str]]:
    """Normalize primary navigator.language and navigator.languages list."""
    resolved_lang = str(language or "").strip()
    seen: set[str] = set()
    resolved_langs: list[str] = []

    def _add(tag: str) -> None:
        cleaned = str(tag or "").strip()
        if not cleaned or cleaned == "*":
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            resolved_langs.append(cleaned)

    if languages:
        for item in languages:
            _add(item)
    else:
        if resolved_lang:
            _add(resolved_lang)
        if accept_language:
            for part in str(accept_language).split(","):
                tag = part.split(";", 1)[0].strip()
                _add(tag)
        if resolved_lang and len(resolved_langs) == 1 and "-" in resolved_lang:
            _add(resolved_lang.split("-", 1)[0])

    if not resolved_lang and resolved_langs:
        resolved_lang = resolved_langs[0]
    return resolved_lang, resolved_langs


def get_sentinel_token_via_quickjs(
    session: Any,
    device_id: str,
    *,
    flow: str = "authorize_continue",
    timeout_ms: int = 45000,
    log: Optional[Callable[[str], None]] = None,
    page_url: str = "",
    proxy: str = "",
    user_agent: str = "",
    language: str = "",
    languages: Optional[list[str]] = None,
    accept_language: str = "",
    include_so_token: bool = False,
) -> Optional[str]:
    """Try the QuickJS path. Return JSON string on success, None on any failure.

    When ``include_so_token=True``, requests SO proof from the same ``solve`` call
    against the same ``/sentinel/req`` challenge (c/id/flow) and stores it in
    thread-local state for ``get_sentinel_context_via_quickjs``.
    """
    log = log or (lambda m: logger.info(m))
    _set_last_oai_sc("")
    _set_last_so_token(None)
    quickjs_script = _quickjs_script_path()
    if not quickjs_script.exists():
        log(f"Sentinel QuickJS script not found: {quickjs_script}")
        return None

    did = str(device_id or uuid.uuid4())
    resolved_page_url = str(page_url or "").strip() or "https://chatgpt.com/"
    effective_proxy = _extract_session_proxy(session, proxy)
    resolved_ua = _extract_session_user_agent(session, user_agent)
    resolved_al = str(accept_language or "").strip() or "en-US,en;q=0.9"
    resolved_lang, resolved_languages = _resolve_languages(
        language=language,
        accept_language=accept_language,
        languages=languages,
    )
    try:
        deadline = time.monotonic() + max(1.0, float(timeout_ms) / 1000.0)

        def _rem_ms() -> int:
            return max(1000, int((deadline - time.monotonic()) * 1000))

        ver = discover_sentinel_version(
            session=session,
            proxy=effective_proxy,
            user_agent=resolved_ua,
            accept_language=resolved_al,
        )
        sdk_file = _ensure_sdk_file(
            session,
            _rem_ms(),
            version=ver,
            proxy=effective_proxy,
            user_agent=resolved_ua,
            accept_language=resolved_al,
        )

        req_payload: dict[str, Any] = {
            "device_id": did,
            "page_url": resolved_page_url,
            "sentinel_version": ver,
        }
        if effective_proxy:
            req_payload["proxy"] = effective_proxy
        if resolved_ua:
            req_payload["user_agent"] = resolved_ua
        if resolved_lang:
            req_payload["language"] = resolved_lang
        if resolved_languages:
            req_payload["languages"] = resolved_languages
        requirements = _run_quickjs_action(
            action="requirements",
            sdk_file=sdk_file,
            quickjs_script=quickjs_script,
            payload=req_payload,
            timeout_ms=_rem_ms(),
        )
        request_p = str(requirements.get("request_p") or "").strip()
        if not request_p:
            log("Sentinel QuickJS failed: requirements did not return request_p")
            return None

        if time.monotonic() >= deadline:
            log("Sentinel QuickJS failed: deadline exceeded before challenge")
            return None
        challenge = _fetch_sentinel_challenge(
            session,
            device_id=did,
            flow=flow,
            request_p=request_p,
            timeout_ms=_rem_ms(),
            version=ver,
            proxy=effective_proxy,
            user_agent=resolved_ua,
            accept_language=resolved_al,
        )
        c_value = str(challenge.get("token") or "").strip()
        if not c_value:
            log("Sentinel QuickJS failed: challenge token is empty")
            return None

        if time.monotonic() >= deadline:
            log("Sentinel QuickJS failed: deadline exceeded before solve")
            return None
        solve_payload: dict[str, Any] = {
            "device_id": did,
            "flow": flow,
            "request_p": request_p,
            "challenge": challenge,
            "page_url": resolved_page_url,
            "sentinel_version": ver,
            "include_so_token": bool(include_so_token),
        }
        if effective_proxy:
            solve_payload["proxy"] = effective_proxy
        if resolved_ua:
            solve_payload["user_agent"] = resolved_ua
        if resolved_lang:
            solve_payload["language"] = resolved_lang
        if resolved_languages:
            solve_payload["languages"] = resolved_languages
        solved = _run_quickjs_action(
            action="solve",
            sdk_file=sdk_file,
            quickjs_script=quickjs_script,
            payload=solve_payload,
            timeout_ms=_rem_ms(),
        )
        final_p = str(solved.get("final_p") or solved.get("p") or "").strip()
        if not final_p:
            log("Sentinel QuickJS failed: solve did not return final_p")
            return None

        t_raw = solved.get("t")
        t_value: Optional[str] = None if t_raw is None else (str(t_raw).strip() or None)
        turnstile = challenge.get("turnstile")
        has_turnstile_dx = isinstance(turnstile, dict) and bool(str(turnstile.get("dx") or "").strip())
        if not t_value and has_turnstile_dx:
            log("Sentinel QuickJS failed: solve did not return a valid t")
            return None

        if include_so_token:
            so_normalized = _normalize_so_token(
                solved.get("so_token"),
                expected_c=c_value,
                expected_id=did,
                expected_flow=flow,
            )
            _set_last_so_token(so_normalized)

        token = json.dumps(
            {"p": final_p, "t": t_value, "c": c_value, "id": did, "flow": flow},
            separators=(",", ":"),
            ensure_ascii=False,
        )
        log(f"Sentinel QuickJS success (p_len={len(final_p)} t_len={len(t_value or '')} c_len={len(c_value)})")
        return token
    except Exception as e:
        log(f"Sentinel QuickJS exception: {e}")
        return None


def get_sentinel_so_token_via_quickjs(
    session: Any,
    device_id: str,
    *,
    flow: str = "checkout_session_approval",
    timeout_ms: int = 30000,
    log: Optional[Callable[[str], None]] = None,
    page_url: str = "",
    proxy: str = "",
    user_agent: str = "",
    language: str = "",
    languages: Optional[list[str]] = None,
    accept_language: str = "",
    expected_c: str = "",
    primary_token: str = "",
) -> Optional[str]:
    """Generate OpenAI-Sentinel-SO-Token via the SDK's `observer` action.

    Requires non-empty ``c``, ``id``, and ``flow`` (matching ``primary_token`` /
    ``expected_c`` when supplied); returns None rather than emitting an
    incomplete or mismatched SO token.
    """
    log = log or (lambda m: logger.info(m))
    quickjs_script = _quickjs_script_path()
    if not quickjs_script.exists():
        return None

    did = str(device_id or uuid.uuid4())
    exp_c = str(expected_c or "").strip()
    exp_id = did
    exp_flow = str(flow or "").strip()
    if primary_token:
        try:
            prim_obj = json.loads(primary_token)
            if isinstance(prim_obj, dict):
                if not exp_c:
                    exp_c = str(prim_obj.get("c") or "").strip()
                if prim_obj.get("id"):
                    exp_id = str(prim_obj.get("id") or "").strip()
                if prim_obj.get("flow"):
                    exp_flow = str(prim_obj.get("flow") or "").strip()
        except Exception:
            pass

    resolved_page_url = str(page_url or "").strip() or "https://chatgpt.com/"
    effective_proxy = _extract_session_proxy(session, proxy)
    resolved_ua = _extract_session_user_agent(session, user_agent)
    resolved_al = str(accept_language or "").strip() or "en-US,en;q=0.9"
    resolved_lang, resolved_languages = _resolve_languages(
        language=language,
        accept_language=accept_language,
        languages=languages,
    )
    try:
        ver = discover_sentinel_version(
            session=session,
            proxy=effective_proxy,
            user_agent=resolved_ua,
            accept_language=resolved_al,
        )
        sdk_file = _ensure_sdk_file(
            session,
            timeout_ms,
            version=ver,
            proxy=effective_proxy,
            user_agent=resolved_ua,
            accept_language=resolved_al,
        )
        obs_payload: dict[str, Any] = {
            "device_id": did,
            "flow": exp_flow or flow,
            "page_url": resolved_page_url,
            "sentinel_version": ver,
        }
        if effective_proxy:
            obs_payload["proxy"] = effective_proxy
        if resolved_ua:
            obs_payload["user_agent"] = resolved_ua
        if resolved_lang:
            obs_payload["language"] = resolved_lang
        if resolved_languages:
            obs_payload["languages"] = resolved_languages
        out = _run_quickjs_action(
            action="observer",
            sdk_file=sdk_file,
            quickjs_script=quickjs_script,
            payload=obs_payload,
            timeout_ms=timeout_ms,
        )
        raw_so = out.get("so_token")
        return _normalize_so_token(
            raw_so,
            expected_c=exp_c,
            expected_id=exp_id,
            expected_flow=exp_flow,
        )
    except Exception as e:
        log(f"Sentinel SO QuickJS exception: {e}")
        return None


def get_sentinel_context_via_quickjs(
    session: Any,
    device_id: str,
    *,
    flow: str = "authorize_continue",
    timeout_ms: int = 45000,
    log: Optional[Callable[[str], None]] = None,
    page_url: str = "",
    proxy: str = "",
    user_agent: str = "",
    language: str = "",
    languages: Optional[list[str]] = None,
    accept_language: str = "",
    include_so_token: bool = False,
) -> dict[str, Any]:
    """Generate primary Sentinel token, optional same-challenge SO token, and captured `oai-sc` cookie.

    Returns a dict containing at least `token`, `so_token`, `oai_sc`, `flow`, and `page_url`.
    SO token is only emitted when generated from the same `/sentinel/req` challenge
    and verified to share non-empty `c`, `id`, and `flow` with the primary token.
    """
    resolved_page_url = str(page_url or "").strip() or "https://chatgpt.com/"
    _set_last_oai_sc("")
    _set_last_so_token(None)
    try:
        try:
            token = get_sentinel_token_via_quickjs(
                session,
                device_id,
                flow=flow,
                timeout_ms=timeout_ms,
                log=log,
                page_url=resolved_page_url,
                proxy=proxy,
                user_agent=user_agent,
                language=language,
                languages=languages,
                accept_language=accept_language,
                include_so_token=include_so_token,
            )
        except TypeError:
            token = get_sentinel_token_via_quickjs(
                session,
                device_id,
                flow=flow,
                timeout_ms=timeout_ms,
                log=log,
                page_url=resolved_page_url,
                proxy=proxy,
                user_agent=user_agent,
                language=language,
                languages=languages,
                accept_language=accept_language,
            )
        oai_sc = _get_last_oai_sc()
        so_token: Optional[str] = None
        if include_so_token and token:
            candidate_so = _get_last_so_token()
            if candidate_so and so_token_matches_primary(token, candidate_so):
                so_token = candidate_so
        return {
            "token": token,
            "so_token": so_token,
            "oai_sc": oai_sc,
            "flow": flow,
            "page_url": resolved_page_url,
        }
    finally:
        _set_last_oai_sc("")
        _set_last_so_token(None)
