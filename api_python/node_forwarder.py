"""Thread-safe NDJSON subprocess client for the local Node HTTP forwarder.

Communicates over stdin/stdout NDJSON with ``cf_jsd_forward.mjs`` (or
``example_http_forward.mjs``), maintaining an in-memory cookie jar and
demultiplexing responses by request ``id``.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
from typing import Any

DEFAULT_FORWARDER_SCRIPT_NAMES: tuple[str, ...] = (
    "cf_jsd_forward.mjs",
    "example_http_forward.mjs",
)
DEFAULT_TIMEOUT_SECONDS: float = 30.0


def resolve_node_bin(override: str = "") -> str:
    """Resolve Node executable from override, ``PAYRAIL_NODE_BIN``, or ``PAYRAIL_NODE_PATH``."""
    return (
        str(override or "").strip()
        or str(os.environ.get("PAYRAIL_NODE_BIN", "") or "").strip()
        or str(os.environ.get("PAYRAIL_NODE_PATH", "") or "").strip()
        or "node"
    )


def resolve_forwarder_script_path(override: str = "") -> Path:
    """Resolve the Node forwarder script path via override, env, or repo root discovery."""
    explicit = str(
        override or os.environ.get("PAYRAIL_NODE_FORWARDER_SCRIPT", "") or ""
    ).strip()
    if explicit:
        return Path(explicit)

    repo_root = Path(__file__).resolve().parent.parent
    for name in DEFAULT_FORWARDER_SCRIPT_NAMES:
        candidate = repo_root / name
        if candidate.is_file():
            return candidate
    return repo_root / DEFAULT_FORWARDER_SCRIPT_NAMES[0]


def _parse_cookie_header(raw: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for part in str(raw or "").split(";"):
        piece = part.strip()
        if "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            parsed[name] = value
    return parsed


def _merge_cookie_headers(
    headers: Mapping[str, Any] | None,
    jar: Mapping[str, str],
) -> dict[str, str]:
    """Return a copy of ``headers`` with ``jar`` cookies merged into ``Cookie``."""
    out: dict[str, str] = {}
    existing_cookie_key: str | None = None

    if isinstance(headers, Mapping):
        for raw_key, raw_val in headers.items():
            if raw_key is None or raw_val is None:
                continue
            key = str(raw_key).strip()
            if not key:
                continue
            val = str(raw_val)
            if key.lower() == "cookie":
                existing_cookie_key = key
            out[key] = val

    if not jar:
        return out

    merged_cookies: dict[str, str] = dict(jar)
    if existing_cookie_key is not None:
        merged_cookies.update(_parse_cookie_header(out[existing_cookie_key]))
        header_key = existing_cookie_key
    else:
        header_key = "Cookie"

    if merged_cookies:
        out[header_key] = "; ".join(f"{k}={v}" for k, v in merged_cookies.items())
    return out


class NodeForwarder:
    """Thread-safe NDJSON subprocess client for the Node HTTP forwarder script."""

    def __init__(
        self,
        script_path: str | Path = "",
        node_bin: str = "",
        env: Mapping[str, Any] | None = None,
    ) -> None:
        self.script_path: Path = resolve_forwarder_script_path(str(script_path or ""))
        self.node_bin: str = resolve_node_bin(node_bin)
        self._extra_env: dict[str, str] | None = (
            {str(k): str(v) for k, v in env.items() if v is not None}
            if isinstance(env, Mapping)
            else None
        )

        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._closed = False
        self._next_id = 0
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._jar: dict[str, str] = {}

    @property
    def jar(self) -> dict[str, str]:
        """Return a snapshot copy of the current in-memory cookie jar."""
        with self._lock:
            return dict(self._jar)

    def __enter__(self) -> NodeForwarder:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _build_env(self) -> dict[str, str] | None:
        if self._extra_env is None:
            return None
        merged = dict(os.environ)
        merged.update(self._extra_env)
        return merged

    def _ensure_started_locked(self) -> subprocess.Popen[str]:
        if self._closed:
            raise RuntimeError("NodeForwarder is closed")

        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        proc = subprocess.Popen(
            [self.node_bin, str(self.script_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=self._build_env(),
        )
        self._proc = proc
        reader = threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            name="node-forwarder-reader",
            daemon=True,
        )
        self._reader_thread = reader
        reader.start()
        return proc

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        stdout = getattr(proc, "stdout", None)
        try:
            if stdout is not None:
                for raw_line in stdout:
                    line = str(raw_line or "").strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    msg_id = parsed.get("id")
                    with self._lock:
                        waiter = self._pending.get(msg_id)
                    if waiter is not None:
                        waiter.put(parsed)
        except Exception:
            pass
        finally:
            with self._lock:
                if self._proc is proc:
                    for req_id, waiter in list(self._pending.items()):
                        waiter.put({"id": req_id, "error": "process_closed"})

    def _send_and_wait(
        self,
        payload: dict[str, Any],
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        eff_timeout = max(0.001, float(timeout))
        waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)

        with self._lock:
            proc = self._ensure_started_locked()
            self._next_id += 1
            req_id = self._next_id
            self._pending[req_id] = waiter

        message = dict(payload)
        message["id"] = req_id
        encoded = json.dumps(message, ensure_ascii=False) + "\n"

        try:
            with self._write_lock:
                stdin = getattr(proc, "stdin", None)
                if stdin is None:
                    raise RuntimeError("forwarder stdin is not available")
                stdin.write(encoded)
                stdin.flush()
        except Exception as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            return {"id": req_id, "error": str(exc)}

        try:
            response = waiter.get(timeout=eff_timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(req_id, None)
            return {"id": req_id, "error": "timeout"}

        with self._lock:
            self._pending.pop(req_id, None)
            resp_jar = response.get("jar")
            if isinstance(resp_jar, Mapping):
                self._jar = {str(k): str(v) for k, v in resp_jar.items() if v is not None}

        return response

    def set_cookie(
        self,
        name: str,
        value: str | None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Set (or delete when ``value is None``) a cookie in the local and remote jar."""
        cookie_name = str(name or "").strip()
        if not cookie_name:
            raise ValueError("cookie name must not be empty")

        cookie_val = None if value is None else str(value)
        with self._lock:
            if cookie_val is None:
                self._jar.pop(cookie_name, None)
            else:
                self._jar[cookie_name] = cookie_val

        return self._send_and_wait(
            {
                "_setjar": True,
                "name": cookie_name,
                "value": cookie_val,
            },
            timeout=timeout,
        )

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: Mapping[str, Any] | None = None,
        body: Any = None,
        redirect: str = "manual",
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Forward a single HTTP request through the Node NDJSON subprocess."""
        with self._lock:
            jar_snapshot = dict(self._jar)

        merged_headers = _merge_cookie_headers(headers, jar_snapshot)
        payload: dict[str, Any] = {
            "url": str(url or ""),
            "method": str(method or "GET").strip().upper() or "GET",
            "headers": merged_headers,
            "body": body,
            "redirect": str(redirect or "manual").strip() or "manual",
        }
        return self._send_and_wait(payload, timeout=timeout)

    def close(self) -> None:
        """Close stdin, terminate the subprocess if running, and wake pending callers."""
        with self._lock:
            self._closed = True
            proc = self._proc
            reader = self._reader_thread
            self._proc = None
            self._reader_thread = None
            for req_id, waiter in list(self._pending.items()):
                try:
                    waiter.put_nowait({"id": req_id, "error": "closed"})
                except queue.Full:
                    pass
            self._pending.clear()

        if proc is None:
            return

        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass

        try:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
        except Exception:
            pass

        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
