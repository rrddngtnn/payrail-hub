"""Offline unit tests for api_python/node_forwarder.py (mocked subprocess/streams)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import sys
import threading
from typing import Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import node_forwarder  # noqa: E402


class _FakeStdout:
    def __init__(self) -> None:
        self._lines: queue.Queue[str | None] = queue.Queue()
        self.closed = False

    def push_line(self, text: str) -> None:
        self._lines.put(text)

    def push_json(self, obj: dict[str, Any]) -> None:
        self._lines.put(json.dumps(obj) + "\n")

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._lines.put(None)

    def __iter__(self):
        while True:
            item = self._lines.get()
            if item is None:
                break
            yield item


class _FakeStdin:
    def __init__(self, on_line) -> None:
        self._on_line = on_line
        self._buf = ""
        self.closed = False

    def write(self, data: str) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file")
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self._on_line(line)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakePopen:
    def __init__(self, cmd, *, handler, env=None) -> None:
        self.cmd = list(cmd)
        self.env = env
        self.written: list[dict[str, Any]] = []
        self._handler = handler
        self._lock = threading.Lock()
        self.stdout = _FakeStdout()
        self.stderr = _FakeStdout()
        self.stdin = _FakeStdin(self._handle_raw_line)
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def _handle_raw_line(self, line: str) -> None:
        msg = json.loads(line)
        with self._lock:
            self.written.append(msg)
        self._handler(msg, self.stdout)

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        self.stdout.close()
        return 0

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self.stdout.close()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.close()


def test_config_resolution_env_and_repo_discovery(monkeypatch):
    monkeypatch.delenv("PAYRAIL_NODE_BIN", raising=False)
    monkeypatch.delenv("PAYRAIL_NODE_PATH", raising=False)
    monkeypatch.delenv("PAYRAIL_NODE_FORWARDER_SCRIPT", raising=False)

    assert node_forwarder.resolve_node_bin() == "node"
    discovered = node_forwarder.resolve_forwarder_script_path()
    assert discovered.name in node_forwarder.DEFAULT_FORWARDER_SCRIPT_NAMES
    assert discovered.is_file()

    monkeypatch.setenv("PAYRAIL_NODE_BIN", "/custom/bin/node")
    monkeypatch.setenv("PAYRAIL_NODE_FORWARDER_SCRIPT", "/opt/scripts/custom_forward.mjs")
    assert node_forwarder.resolve_node_bin() == "/custom/bin/node"
    assert node_forwarder.resolve_forwarder_script_path() == Path("/opt/scripts/custom_forward.mjs")

    # Explicit overrides win over env
    assert node_forwarder.resolve_node_bin("/override/node") == "/override/node"
    assert node_forwarder.resolve_forwarder_script_path("/override/fwd.mjs") == Path("/override/fwd.mjs")


def test_set_cookie_merges_into_request_and_syncs_response_jar(monkeypatch):
    monkeypatch.setenv("PAYRAIL_NODE_BIN", "/fake/node")
    spawned: list[_FakePopen] = []

    def _handler(msg: dict[str, Any], stdout: _FakeStdout) -> None:
        if msg.get("_setjar") is True:
            stdout.push_json({"id": msg["id"], "ok": True})
            return
        # Emit an invalid JSON line first to ensure reader skips it gracefully.
        stdout.push_line("{not-valid-json\n")
        stdout.push_json(
            {
                "id": msg["id"],
                "status": 200,
                "headers": {"content-type": "text/plain"},
                "body": "ok",
                "jar": {"seed": "abc", "from_server": "xyz"},
            }
        )

    def _fake_popen(cmd, **kwargs):
        proc = _FakePopen(cmd, handler=_handler, env=kwargs.get("env"))
        spawned.append(proc)
        return proc

    monkeypatch.setattr(node_forwarder.subprocess, "Popen", _fake_popen)

    with node_forwarder.NodeForwarder(
        script_path="/tmp/fake_forward.mjs",
        env={"CUSTOM_FLAG": "1"},
    ) as fwd:
        assert fwd.jar == {}

        set_res = fwd.set_cookie("seed", "abc")
        assert set_res == {"id": 1, "ok": True}
        assert fwd.jar == {"seed": "abc"}

        # First request: no caller Cookie header -> seed jar injected
        orig_headers = {"X-Trace": "t1"}
        res1 = fwd.request(
            "https://example.test/items",
            method="post",
            headers=orig_headers,
            body="payload",
        )
        assert orig_headers == {"X-Trace": "t1"}  # caller dict not mutated
        assert res1["status"] == 200
        assert res1["body"] == "ok"
        assert fwd.jar == {"seed": "abc", "from_server": "xyz"}

        # Second request: caller Cookie overrides matching key while preserving other jar cookies
        res2 = fwd.request(
            "https://example.test/next",
            headers={"Cookie": "seed=override; extra=9"},
            redirect="follow",
        )
        assert res2["status"] == 200

    assert len(spawned) == 1
    proc = spawned[0]
    assert proc.cmd == ["/fake/node", "/tmp/fake_forward.mjs"]
    assert proc.env is not None and proc.env["CUSTOM_FLAG"] == "1"
    assert proc.stdin.closed is True
    assert proc.stdout.closed is True

    # Verify wire payloads sent to subprocess stdin
    assert proc.written[0] == {"id": 1, "_setjar": True, "name": "seed", "value": "abc"}
    assert proc.written[1] == {
        "id": 2,
        "url": "https://example.test/items",
        "method": "POST",
        "headers": {"X-Trace": "t1", "Cookie": "seed=abc"},
        "body": "payload",
        "redirect": "manual",
    }
    sent_cookie_pairs = dict(
        part.strip().split("=", 1)
        for part in proc.written[2]["headers"]["Cookie"].split(";")
    )
    assert sent_cookie_pairs == {
        "seed": "override",
        "from_server": "xyz",
        "extra": "9",
    }
    assert proc.written[2]["redirect"] == "follow"


def test_concurrent_out_of_order_responses_demultiplexed_by_id(monkeypatch):
    received: list[dict[str, Any]] = []
    release_lock = threading.Lock()

    def _handler(msg: dict[str, Any], stdout: _FakeStdout) -> None:
        with release_lock:
            received.append(msg)
            if len(received) == 2:
                # Reply in reverse order (second request first, first request second)
                for item in reversed(received):
                    stdout.push_json(
                        {
                            "id": item["id"],
                            "status": 200,
                            "headers": {},
                            "body": item["url"],
                            "jar": {},
                        }
                    )

    monkeypatch.setattr(
        node_forwarder.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakePopen(cmd, handler=_handler, env=kwargs.get("env")),
    )

    with node_forwarder.NodeForwarder() as fwd:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(fwd.request, "https://example.test/one", timeout=5)
            f2 = pool.submit(fwd.request, "https://example.test/two", timeout=5)
            r1 = f1.result(timeout=5)
            r2 = f2.result(timeout=5)

    assert r1["body"] == "https://example.test/one"
    assert r2["body"] == "https://example.test/two"
    assert r1["id"] != r2["id"]


def test_request_timeout_returns_structured_timeout_error(monkeypatch):
    def _never_reply(msg: dict[str, Any], stdout: _FakeStdout) -> None:
        return None

    monkeypatch.setattr(
        node_forwarder.subprocess,
        "Popen",
        lambda cmd, **kwargs: _FakePopen(cmd, handler=_never_reply, env=kwargs.get("env")),
    )

    with node_forwarder.NodeForwarder() as fwd:
        res = fwd.request("https://example.test/slow", timeout=0.05)

    assert res == {"id": 1, "error": "timeout"}


def test_forwarder_scripts_guard_empty_string_body():
    repo_root = Path(__file__).resolve().parent.parent
    for script_name in node_forwarder.DEFAULT_FORWARDER_SCRIPT_NAMES:
        script_path = repo_root / script_name
        assert script_path.is_file()
        source = script_path.read_text(encoding="utf-8")
        assert 'msg.body !== ""' in source
        guard_idx = source.index('msg.body !== ""')
        assign_idx = source.index("fetchInit.body =")
        assert guard_idx < assign_idx
