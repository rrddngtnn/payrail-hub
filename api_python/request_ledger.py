"""Generic HTTP request-ledger helpers for offline test harnesses.

Loads local JSON request records (keys: ``m``, ``u``, ``h``, ``b``, ``at``),
normalizes URLs and headers, deduplicates and limits records, optionally
replays them against a caller-supplied session, and parses response cookies.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

_SET_COOKIE_SPLIT_RE = re.compile(r",\s*(?=[!#$%&'*+\-.^_`|~0-9A-Za-z]+=)")


def _normalize_body(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    return str(value)


def _normalize_record(item: Mapping[str, Any]) -> dict[str, Any] | None:
    url = str(item.get("u") or "").strip()
    if not url:
        return None
    method = str(item.get("m") or "GET").strip().upper() or "GET"
    raw_headers = item.get("h")
    headers = merge_headers(raw_headers if isinstance(raw_headers, Mapping) else None, None)
    body = _normalize_body(item.get("b"))
    at = item.get("at")
    if at is not None and not isinstance(at, (str, int, float, bool)):
        at = str(at)
    return {
        "m": method,
        "u": url,
        "h": headers,
        "b": body,
        "at": at,
    }


def load_records(path: str | Path) -> list[dict[str, Any]]:
    """Load HTTP request records from a local JSON file.

    Accepts either a top-level JSON list of record objects or a JSON object
    containing a ``records`` list. Returns normalized records with keys
    ``m``, ``u``, ``h``, ``b``, and ``at``.
    """
    ledger_path = Path(path)
    if not ledger_path.is_file():
        return []

    raw_text = ledger_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []

    payload = json.loads(raw_text)
    if isinstance(payload, dict) and isinstance(payload.get("records"), list):
        items = payload["records"]
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    records: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        normalized = _normalize_record(item)
        if normalized is not None:
            records.append(normalized)
    return records


def dedupe_records(
    records: Iterable[Mapping[str, Any]],
    body_prefix_chars: int = 80,
) -> list[dict[str, Any]]:
    """Deduplicate records by method, URL, and leading body prefix."""
    prefix_len = max(0, int(body_prefix_chars))
    seen: set[tuple[str, str, str]] = set()
    out: list[dict[str, Any]] = []

    for item in records:
        if not isinstance(item, Mapping):
            continue
        rec = _normalize_record(item)
        if rec is None:
            continue
        body_text = rec["b"] or ""
        key = (rec["m"], rec["u"], body_text[:prefix_len])
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)

    return out


def limit_records(
    records: Iterable[Mapping[str, Any]],
    limit: int = 4,
) -> list[dict[str, Any]]:
    """Return at most ``limit`` records while preserving order."""
    if limit is None:
        return [dict(r) for r in records if isinstance(r, Mapping)]
    cap = int(limit)
    if cap <= 0:
        return []

    out: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        out.append(dict(rec))
        if len(out) >= cap:
            break
    return out


def absolutize_url(u: str, base_url: str) -> str:
    """Resolve a relative URL ``u`` against ``base_url`` when needed."""
    url = (u or "").strip()
    base = (base_url or "").strip()
    if not url or not base:
        return url
    parsed = urlsplit(url)
    if parsed.scheme:
        return url
    return urljoin(base, url)


def merge_headers(
    h: Mapping[str, Any] | None,
    extra_headers: Mapping[str, Any] | None,
) -> dict[str, str]:
    """Merge base headers ``h`` with ``extra_headers`` (case-insensitive override)."""
    merged: dict[str, str] = {}
    key_index: dict[str, str] = {}

    for source in (h, extra_headers):
        if not isinstance(source, Mapping):
            continue
        for raw_key, raw_val in source.items():
            if raw_key is None or raw_val is None:
                continue
            key = str(raw_key).strip()
            if not key:
                continue
            lower = key.lower()
            existing_key = key_index.get(lower)
            if existing_key is not None and existing_key != key:
                del merged[existing_key]
            key_index[lower] = key
            merged[key] = str(raw_val)

    return merged


def parse_set_cookie(
    raw: str | Iterable[str] | None,
    allowed_names: Iterable[str] | None = None,
) -> dict[str, str]:
    """Parse ``Set-Cookie`` header value(s) into a ``{name: value}`` mapping.

    When ``allowed_names`` is provided (not ``None``), only cookies whose name
    appears in ``allowed_names`` are included.
    """
    if raw is None:
        return {}

    if isinstance(raw, str):
        raw_values = [raw]
    else:
        raw_values = [str(v) for v in raw if v is not None]

    allowed_set = set(allowed_names) if allowed_names is not None else None
    cookies: dict[str, str] = {}

    for header_val in raw_values:
        text = header_val.strip()
        if not text:
            continue
        for entry in _SET_COOKIE_SPLIT_RE.split(text):
            first_pair = entry.split(";", 1)[0].strip()
            if "=" not in first_pair:
                continue
            name, value = first_pair.split("=", 1)
            name = name.strip()
            value = value.strip()
            if not name:
                continue
            if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                value = value[1:-1]
            if allowed_set is not None and name not in allowed_set:
                continue
            cookies[name] = value

    return cookies


def _extract_set_cookie_headers(response: Any) -> list[str]:
    headers = getattr(response, "headers", None)
    if headers is None:
        return []

    for method_name in ("get_list", "getlist"):
        getter = getattr(headers, method_name, None)
        if callable(getter):
            values = getter("set-cookie") or getter("Set-Cookie")
            if values:
                return [str(v) for v in values if v is not None]

    collected: list[str] = []
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).lower() != "set-cookie" or value is None:
                continue
            if isinstance(value, str):
                collected.append(value)
            elif isinstance(value, Iterable):
                collected.extend(str(v) for v in value if v is not None)
            else:
                collected.append(str(value))
    return collected


def process_ledger(
    path: str | Path,
    *,
    session: Any = None,
    base_url: str = "",
    extra_headers: Mapping[str, Any] | None = None,
    allowed_cookie_names: Iterable[str] | None = None,
    replay: bool = False,
    body_prefix_chars: int = 80,
    limit: int = 4,
) -> dict[str, Any]:
    """Load, normalize, deduplicate, limit, and optionally replay a request ledger.

    Replay is disabled by default (``replay=False``) and requires a non-``None``
    ``session`` providing ``session.request(m, u, headers=..., data=b)``.
    """
    loaded = load_records(path)

    resolved: list[dict[str, Any]] = []
    for rec in loaded:
        item = dict(rec)
        item["u"] = absolutize_url(item["u"], base_url)
        resolved.append(item)

    deduped = dedupe_records(resolved, body_prefix_chars=body_prefix_chars)
    limited = limit_records(deduped, limit=limit)

    prepared: list[dict[str, Any]] = []
    for rec in limited:
        item = dict(rec)
        item["h"] = merge_headers(item.get("h"), extra_headers)
        prepared.append(item)

    replayed = 0
    cookies: dict[str, str] = {}

    if replay and session is not None:
        for rec in prepared:
            response = session.request(
                rec["m"],
                rec["u"],
                headers=rec["h"],
                data=rec["b"],
            )
            replayed += 1
            raw_set_cookies = _extract_set_cookie_headers(response)
            if raw_set_cookies:
                cookies.update(parse_set_cookie(raw_set_cookies, allowed_cookie_names))

    return {
        "records": prepared,
        "replayed": replayed,
        "cookies": cookies,
    }
