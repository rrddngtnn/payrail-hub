"""Offline unit tests for generic HTTP request-ledger helpers."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python.request_ledger import (  # noqa: E402
    absolutize_url,
    dedupe_records,
    limit_records,
    load_records,
    merge_headers,
    parse_set_cookie,
    process_ledger,
)


class _FakeResponse:
    def __init__(self, headers: dict[str, Any] | None = None) -> None:
        self.headers = headers or {}


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses or [])

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: str | None = None,
    ) -> _FakeResponse:
        self.calls.append(
            {
                "m": method,
                "u": url,
                "headers": dict(headers or {}),
                "data": data,
            }
        )
        idx = len(self.calls) - 1
        if idx < len(self._responses):
            return self._responses[idx]
        return _FakeResponse()


def _write_json(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_load_records_list_and_wrapped_and_missing(tmp_path: Path) -> None:
    list_file = _write_json(
        tmp_path / "list.json",
        [
            {"m": "post", "u": "/api/items", "h": {"X-Req": "1"}, "b": "abc", "at": 100},
            {"m": "GET", "u": "", "h": {}, "b": None, "at": 101},
            {"m": "GET", "u": "/api/ping", "h": None, "b": None, "at": 102},
        ],
    )
    loaded = load_records(list_file)
    assert len(loaded) == 2
    assert loaded[0] == {
        "m": "POST",
        "u": "/api/items",
        "h": {"X-Req": "1"},
        "b": "abc",
        "at": 100,
    }
    assert loaded[1] == {
        "m": "GET",
        "u": "/api/ping",
        "h": {},
        "b": None,
        "at": 102,
    }

    wrapped_file = _write_json(
        tmp_path / "wrapped.json",
        {"records": [{"m": "PUT", "u": "/api/item/1", "h": {}, "b": {"k": 1}, "at": "2026-01-01T00:00:00Z"}]},
    )
    wrapped = load_records(wrapped_file)
    assert len(wrapped) == 1
    assert wrapped[0]["m"] == "PUT"
    assert wrapped[0]["b"] == '{"k":1}'

    assert load_records(tmp_path / "does_not_exist.json") == []


def test_dedupe_records_uses_method_url_and_body_prefix() -> None:
    shared_prefix = "x" * 80
    records = [
        {"m": "POST", "u": "/api/events", "h": {}, "b": shared_prefix + "_first", "at": 1},
        {"m": "post", "u": "/api/events", "h": {}, "b": shared_prefix + "_second", "at": 2},
        {"m": "POST", "u": "/api/events", "h": {}, "b": "y" * 80 + "_diff", "at": 3},
        {"m": "GET", "u": "/api/events", "h": {}, "b": shared_prefix + "_first", "at": 4},
    ]

    deduped = dedupe_records(records)
    assert len(deduped) == 3
    assert [r["at"] for r in deduped] == [1, 3, 4]

    short_prefix = dedupe_records(
        [
            {"m": "POST", "u": "/api/a", "h": {}, "b": "hello_world_1", "at": 1},
            {"m": "POST", "u": "/api/a", "h": {}, "b": "hello_world_2", "at": 2},
            {"m": "POST", "u": "/api/a", "h": {}, "b": "hello_other_3", "at": 3},
        ],
        body_prefix_chars=12,
    )
    assert [r["at"] for r in short_prefix] == [1, 3]


def test_limit_records_default_and_custom() -> None:
    records = [{"m": "GET", "u": f"/api/{i}", "h": {}, "b": None, "at": i} for i in range(6)]

    default_limited = limit_records(records)
    assert len(default_limited) == 4
    assert [r["at"] for r in default_limited] == [0, 1, 2, 3]

    two_limited = limit_records(records, limit=2)
    assert [r["at"] for r in two_limited] == [0, 1]

    assert limit_records(records, limit=0) == []


def test_absolutize_url_relative_and_absolute() -> None:
    assert absolutize_url("/v1/items?page=1", "https://example.test") == "https://example.test/v1/items?page=1"
    assert absolutize_url("/v1/items", "https://example.test/") == "https://example.test/v1/items"
    assert absolutize_url("items/42", "https://example.test/api/") == "https://example.test/api/items/42"
    assert absolutize_url("https://other.example.test/z", "https://example.test") == "https://other.example.test/z"
    assert absolutize_url("/v1/items", "") == "/v1/items"
    assert absolutize_url("", "https://example.test") == ""


def test_merge_headers_case_insensitive_override() -> None:
    base = {"Content-Type": "application/json", "X-Origin": "ledger"}
    extra = {"content-type": "text/plain", "Accept": "*/*"}

    merged = merge_headers(base, extra)
    assert merged == {
        "X-Origin": "ledger",
        "content-type": "text/plain",
        "Accept": "*/*",
    }
    assert base == {"Content-Type": "application/json", "X-Origin": "ledger"}
    assert merge_headers(None, {"X-Test": "1"}) == {"X-Test": "1"}
    assert merge_headers({"X-Test": "1"}, None) == {"X-Test": "1"}
    assert merge_headers(None, None) == {}


def test_parse_set_cookie_single_combined_list_and_allowlist() -> None:
    combined = (
        "sid=abc123==; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Path=/; HttpOnly, "
        'theme="dark"; Max-Age=3600; Path=/, '
        "ignored_cookie=xyz; Path=/"
    )

    all_parsed = parse_set_cookie(combined, None)
    assert all_parsed == {
        "sid": "abc123==",
        "theme": "dark",
        "ignored_cookie": "xyz",
    }

    filtered = parse_set_cookie(combined, ["sid", "theme"])
    assert filtered == {"sid": "abc123==", "theme": "dark"}

    from_list = parse_set_cookie(
        ["a=1; Path=/; Secure", "b=2; Path=/", "a=3; Path=/"],
        ["a"],
    )
    assert from_list == {"a": "3"}

    assert parse_set_cookie(combined, []) == {}
    assert parse_set_cookie("", ["sid"]) == {}
    assert parse_set_cookie(None, ["sid"]) == {}


def test_process_ledger_replay_disabled_by_default(tmp_path: Path) -> None:
    ledger = _write_json(
        tmp_path / "ledger.json",
        [
            {"m": "POST", "u": "/v1/submit", "h": {"Content-Type": "application/json"}, "b": '{"a":1}', "at": 1},
            {"m": "POST", "u": "/v1/submit", "h": {"Content-Type": "application/json"}, "b": '{"a":1}', "at": 2},
            {"m": "GET", "u": "/v1/status", "h": {}, "b": None, "at": 3},
        ],
    )
    session = _FakeSession(
        responses=[_FakeResponse({"Set-Cookie": "sid=should_not_be_seen; Path=/"})]
    )

    result = process_ledger(
        ledger,
        session=session,
        base_url="https://example.test",
        extra_headers={"X-Harness": "offline"},
        allowed_cookie_names=["sid"],
    )

    assert session.calls == []
    assert result["replayed"] == 0
    assert result["cookies"] == {}
    assert len(result["records"]) == 2
    assert result["records"][0]["u"] == "https://example.test/v1/submit"
    assert result["records"][0]["h"]["X-Harness"] == "offline"
    assert json.loads(json.dumps(result)) == result


def test_process_ledger_replay_enabled_with_fake_session(tmp_path: Path) -> None:
    ledger = _write_json(
        tmp_path / "ledger.json",
        [
            {"m": "POST", "u": "/v1/step1", "h": {"X-Step": "1", "Accept": "text/html"}, "b": "body1", "at": 10},
            {"m": "POST", "u": "https://example.test/v1/step1", "h": {"X-Step": "dup"}, "b": "body1", "at": 11},
            {"m": "GET", "u": "/v1/step2", "h": {"X-Step": "2"}, "b": None, "at": 12},
            {"m": "GET", "u": "/v1/step3", "h": {}, "b": None, "at": 13},
            {"m": "GET", "u": "/v1/step4", "h": {}, "b": None, "at": 14},
            {"m": "GET", "u": "/v1/step5", "h": {}, "b": None, "at": 15},
        ],
    )
    session = _FakeSession(
        responses=[
            _FakeResponse(
                {
                    "Set-Cookie": "session_id=s1; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Path=/, extra=nope; Path=/"
                }
            ),
            _FakeResponse({"set-cookie": ["prefs=compact; Path=/", "other=skip; Path=/"]}),
            _FakeResponse(),
            _FakeResponse({"Set-Cookie": "session_id=s2; Path=/"}),
        ]
    )

    result = process_ledger(
        ledger,
        session=session,
        base_url="https://example.test",
        extra_headers={"accept": "application/json", "X-Client": "harness"},
        allowed_cookie_names=["session_id", "prefs"],
        replay=True,
    )

    assert result["replayed"] == 4
    assert len(result["records"]) == 4
    assert len(session.calls) == 4
    assert [c["u"] for c in session.calls] == [
        "https://example.test/v1/step1",
        "https://example.test/v1/step2",
        "https://example.test/v1/step3",
        "https://example.test/v1/step4",
    ]
    assert session.calls[0]["m"] == "POST"
    assert session.calls[0]["data"] == "body1"
    assert session.calls[0]["headers"] == {
        "X-Step": "1",
        "accept": "application/json",
        "X-Client": "harness",
    }
    assert session.calls[1]["m"] == "GET"
    assert session.calls[1]["data"] is None
    assert result["cookies"] == {"session_id": "s2", "prefs": "compact"}
    assert json.loads(json.dumps(result)) == result


def test_process_ledger_replay_true_without_session_does_no_network(tmp_path: Path) -> None:
    ledger = _write_json(
        tmp_path / "ledger.json",
        [{"m": "GET", "u": "/v1/check", "h": {}, "b": None, "at": 1}],
    )

    result = process_ledger(
        ledger,
        session=None,
        base_url="https://example.test",
        replay=True,
    )

    assert result["replayed"] == 0
    assert result["cookies"] == {}
    assert len(result["records"]) == 1
    assert result["records"][0]["u"] == "https://example.test/v1/check"
    assert json.loads(json.dumps(result)) == result


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                if "tmp_path" in fn.__code__.co_varnames:
                    sub = base / name
                    sub.mkdir(parents=True, exist_ok=True)
                    fn(sub)
                else:
                    fn()
                print(f"PASS {name}")
