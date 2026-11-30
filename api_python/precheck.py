"""Account pre-check helper for PayRail Hub.

Verifies an account's access token, subscription plan, and promo coupon
eligibility before starting an extraction flow. Pure ``curl_cffi`` HTTP calls
with configurable timeout (``PAYRAIL_PRECHECK_TIMEOUT``, default 12s), optional
proxy, local JWT expiry validation, and safe error handling (never raises on
network failure).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from typing import Any
from urllib.parse import quote

try:
    from . import proxy_routing
except ImportError:
    import proxy_routing

ACCOUNTS_CHECK_URL = "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27"
COUPON_CHECK_URL = "https://chatgpt.com/backend-api/promo_campaign/check_coupon"
PROMO_ELIGIBILITY_URL_TEMPLATE = "https://chatgpt.com/backend-api/promotions/eligibility/{code}?type=promo"
DEFAULT_COUPON = "plus-1-month-free"
DEFAULT_PRECHECK_TIMEOUT = 12.0
PRECHECK_PROXY_RETRY_ATTEMPTS = 3


def _is_disabled_coupon(raw: Any) -> bool:
    return str(raw or "").strip().lower() in ("none", "off", "0", "false", "unlimited")


def resolve_default_coupon(rail: str = "", *, spec: Any = None) -> str:
    """Resolve default promo coupon at call time from rail spec or env vars."""
    if spec is not None and hasattr(spec, "resolve_promo_campaign"):
        resolved = spec.resolve_promo_campaign()
        return str(resolved or "").strip()
    rid = str(rail or "").strip().upper()
    if rid:
        env_val = str(os.environ.get(f"PAYRAIL_PROMO_{rid}", "") or "").strip()
        if env_val:
            return "" if _is_disabled_coupon(env_val) else env_val
    global_env = str(os.environ.get("PAYRAIL_PROMO", "") or "").strip()
    if global_env:
        return "" if _is_disabled_coupon(global_env) else global_env
    if rid:
        try:
            from .rail_specs import get_spec
            resolved = get_spec(rid).resolve_promo_campaign()
            return str(resolved or "").strip()
        except Exception:
            pass
    return DEFAULT_COUPON


def _is_valid_jwt_format(token: str) -> bool:
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return False
    return bool(_decode_jwt_payload(token))

PAID_PLAN_TYPES = frozenset(
    {
        "plus",
        "pro",
        "team",
        "enterprise",
        "chatgptplusplan",
        "chatgptproplan",
        "chatgptteamplan",
        "chatgptenterpriseplan",
    }
)

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _precheck_timeout() -> float:
    raw = str(os.environ.get("PAYRAIL_PRECHECK_TIMEOUT", "") or "").strip()
    if not raw:
        return DEFAULT_PRECHECK_TIMEOUT
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_PRECHECK_TIMEOUT
    if val <= 0:
        return DEFAULT_PRECHECK_TIMEOUT
    return min(val, 120.0)


def _extract_token_and_hint_email(raw: Any) -> tuple[str, str]:
    """Normalize raw JWT, ``Bearer <token>``, or Session JSON into ``(token, email)``."""
    text = str(raw or "").strip()
    if not text:
        return ("", "")
    if text.lower().startswith("bearer "):
        return (text[7:].strip(), "")
    if text.startswith('"') and text.endswith('"'):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, str):
            return (parsed.strip(), "")

    hint_email = ""
    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None:
            token = _find_token_in_json(parsed)
            hint_email = _find_email_in_json(parsed)
            return (token, hint_email)

    return (text, hint_email)


def _find_token_in_json(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("accessToken", "access_token", "token"):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                cand = val.strip()
                return cand[7:].strip() if cand.lower().startswith("bearer ") else cand
        for key, item in value.items():
            if key in ("sessionToken", "session_token", "__Secure-next-auth.session-token", "next-auth.session-token"):
                continue
            found = _find_token_in_json(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_token_in_json(item)
            if found:
                return found
    return ""


def _find_email_in_json(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("email", "email_address"):
            val = value.get(key)
            if isinstance(val, str) and "@" in val:
                return val.strip()
        for item in value.values():
            found = _find_email_in_json(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_email_in_json(item)
            if found:
                return found
    return ""


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    try:
        segment = parts[1]
        pad = "=" * (-len(segment) % 4)
        decoded = base64.urlsafe_b64decode(segment + pad)
        data = json.loads(decoded)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _jwt_claims(token: str) -> tuple[str, str, float | None]:
    """Return ``(email, account_id, exp)`` decoded locally from a JWT payload."""
    data = _decode_jwt_payload(token)
    if not data:
        return ("", "", None)

    email = ""
    profile = data.get("https://api.openai.com/profile")
    if isinstance(profile, dict):
        cand = str(profile.get("email") or profile.get("email_address") or "").strip()
        if "@" in cand:
            email = cand
    if not email:
        cand = str(data.get("email") or data.get("preferred_username") or "").strip()
        if "@" in cand:
            email = cand

    account_id = ""
    auth = data.get("https://api.openai.com/auth")
    if isinstance(auth, dict):
        account_id = str(auth.get("chatgpt_account_id") or "").strip()
    if not account_id:
        account_id = str(data.get("account_id") or "").strip()

    exp_raw = data.get("exp")
    exp: float | None = None
    if isinstance(exp_raw, (int, float)):
        exp = float(exp_raw)
    elif isinstance(exp_raw, str):
        try:
            exp = float(exp_raw.strip())
        except ValueError:
            exp = None

    return (email, account_id, exp)


def _build_headers(token: str, *, account_id: str = "") -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "User-Agent": _DEFAULT_USER_AGENT,
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    return headers


def _http_get(
    url: str,
    *,
    headers: dict[str, str],
    proxy: str = "",
    timeout: float = DEFAULT_PRECHECK_TIMEOUT,
) -> tuple[int, str]:
    """Perform a single GET request via ``curl_cffi`` and return ``(status, text)``."""
    from curl_cffi import requests as curl_requests

    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        session = curl_requests.Session(impersonate="chrome")
    except Exception:
        session = curl_requests.Session()
    try:
        resp = session.get(
            url,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            allow_redirects=True,
        )
        return (int(resp.status_code), str(resp.text or ""))
    finally:
        session.close()


def _http_get_with_retry(
    url: str,
    *,
    headers: dict[str, str],
    proxy: str = "",
    timeout: float = DEFAULT_PRECHECK_TIMEOUT,
    base_proxy: str = "",
    max_attempts: int = PRECHECK_PROXY_RETRY_ATTEMPTS,
) -> tuple[int, str, str]:
    """Perform GET via ``_http_get`` with auto-rotated SID retry on proxy/network failures."""
    attempts = max(1, int(max_attempts))
    current_proxy = str(proxy or "").strip()
    rotation_source = str(base_proxy or current_proxy).strip()
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        active_proxy = (
            proxy_routing._proxy_with_fresh_sid(rotation_source)
            if attempt > 1 and rotation_source
            else current_proxy
        )
        try:
            status, text = _http_get(url, headers=headers, proxy=active_proxy, timeout=timeout)
            return (status, text, active_proxy)
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts or not proxy_routing.is_retryable_proxy_error(exc):
                raise
    assert last_exc is not None
    raise last_exc


def _is_paid_plan(plan_type: str) -> bool:
    norm = str(plan_type or "").strip().lower()
    if not norm or norm == "free":
        return False
    if norm in PAID_PLAN_TYPES:
        return True
    return any(token in norm for token in ("plus", "pro", "team", "enterprise"))


def _parse_accounts_payload(data: Any) -> tuple[str, str, str]:
    """Extract ``(plan_type, email, account_id)`` from ``accounts/check`` JSON."""
    if not isinstance(data, dict):
        return ("", "", "")

    entries: list[dict[str, Any]] = []
    accounts = data.get("accounts")
    if isinstance(accounts, list):
        for item in accounts:
            if isinstance(item, dict):
                entries.append(item)
    elif isinstance(accounts, dict):
        ordering = data.get("account_ordering")
        seen: set[str] = set()
        if isinstance(ordering, list):
            for key in ordering:
                k = str(key)
                if k in accounts and isinstance(accounts[k], dict):
                    entries.append(accounts[k])
                    seen.add(k)
        default_entry = accounts.get("default")
        if isinstance(default_entry, dict) and "default" not in seen:
            entries.append(default_entry)
            seen.add("default")
        for key, item in accounts.items():
            if str(key) not in seen and isinstance(item, dict):
                entries.append(item)
    entries.append(data)

    plan_type = ""
    email = ""
    account_id = ""

    for entry in entries:
        if not plan_type:
            for cand in (
                entry.get("plan_type"),
                entry.get("subscription_plan"),
                entry.get("plan"),
                (entry.get("account") or {}).get("plan_type") if isinstance(entry.get("account"), dict) else None,
                (entry.get("account") or {}).get("subscription_plan") if isinstance(entry.get("account"), dict) else None,
                (entry.get("account") or {}).get("plan") if isinstance(entry.get("account"), dict) else None,
                (entry.get("entitlement") or {}).get("subscription_plan") if isinstance(entry.get("entitlement"), dict) else None,
                (entry.get("entitlement") or {}).get("plan_type") if isinstance(entry.get("entitlement"), dict) else None,
            ):
                if isinstance(cand, str) and cand.strip():
                    plan_type = cand.strip().lower()
                    break

        if not email:
            for cand in (
                entry.get("email"),
                (entry.get("account") or {}).get("email") if isinstance(entry.get("account"), dict) else None,
                (entry.get("user") or {}).get("email") if isinstance(entry.get("user"), dict) else None,
            ):
                if isinstance(cand, str) and "@" in cand:
                    email = cand.strip()
                    break

        if not account_id:
            for cand in (
                entry.get("account_id"),
                entry.get("id"),
                (entry.get("account") or {}).get("account_id") if isinstance(entry.get("account"), dict) else None,
            ):
                if isinstance(cand, str) and cand.strip() and cand.strip().lower() != "default":
                    account_id = cand.strip()
                    break

        if plan_type and email and account_id:
            break

    return (plan_type, email, account_id)


def _make_result(
    *,
    ok: bool,
    token_ok: bool,
    plan_type: str = "",
    already_paid: bool = False,
    coupon_state: str = "",
    eligible: bool = False,
    reason: str = "",
    email: str = "",
    account_id: str = "",
    needs_proxy: bool = False,
    eligibility_source: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": bool(ok),
        "token_ok": bool(token_ok),
        "plan_type": str(plan_type or ""),
        "already_paid": bool(already_paid),
        "coupon_state": str(coupon_state or ""),
        "eligible": bool(eligible),
        "reason": str(reason or ""),
        "email": str(email or ""),
        "account_id": str(account_id or ""),
        "needs_proxy": bool(needs_proxy),
    }
    if eligibility_source:
        result["eligibility_source"] = str(eligibility_source)
    return result


def _check_promo_eligibility_fallback(
    coupon_slug: str,
    *,
    headers: dict[str, str],
    proxy: str,
    timeout: float,
    plan_type: str,
    email: str,
    account_id: str,
    base_proxy: str = "",
) -> dict[str, Any] | None:
    """Fallback coupon capability check via ``/backend-api/promotions/eligibility/{code}?type=promo``."""
    promo_url = PROMO_ELIGIBILITY_URL_TEMPLATE.format(code=quote(coupon_slug, safe=""))
    try:
        e_status, e_text, _ = _http_get_with_retry(
            promo_url,
            headers=headers,
            proxy=proxy,
            base_proxy=base_proxy or proxy,
            timeout=timeout,
        )
    except Exception:
        return None

    if e_status == 401:
        return _make_result(
            ok=False,
            token_ok=False,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="",
            eligible=False,
            reason="token-401",
            email=email,
            account_id=account_id,
            needs_proxy=False,
            eligibility_source="promotions_eligibility",
        )

    if e_status != 200:
        return None

    try:
        elig_data = json.loads(e_text or "{}")
    except json.JSONDecodeError:
        return None

    if not isinstance(elig_data, dict):
        return None

    raw_state = str(elig_data.get("state") or "").strip().lower()
    ineligible_reason = str(
        elig_data.get("ineligible_reason") or elig_data.get("reason") or ""
    ).strip().lower()
    redemption = elig_data.get("redemption") if isinstance(elig_data.get("redemption"), dict) else {}
    is_eligible = elig_data.get("is_eligible")
    if is_eligible is None and isinstance(elig_data.get("eligible"), bool):
        is_eligible = elig_data.get("eligible")

    if (
        raw_state == "already_redeemed"
        or redemption.get("redeemed_by_user")
        or redemption.get("redeemed_by_workspace")
        or redemption.get("redeemed")
        or "already_redeemed" in ineligible_reason
        or "redeemed" in ineligible_reason
    ):
        return _make_result(
            ok=True,
            token_ok=True,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="already_redeemed",
            eligible=False,
            reason="already-redeemed",
            email=email,
            account_id=account_id,
            needs_proxy=False,
            eligibility_source="promotions_eligibility",
        )

    if is_eligible is True or raw_state == "eligible":
        return _make_result(
            ok=True,
            token_ok=True,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="eligible",
            eligible=True,
            reason="ok",
            email=email,
            account_id=account_id,
            needs_proxy=False,
            eligibility_source="promotions_eligibility",
        )

    if is_eligible is False or raw_state in ("not_eligible", "ineligible") or bool(ineligible_reason):
        return _make_result(
            ok=True,
            token_ok=True,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="not_eligible",
            eligible=False,
            reason="not-eligible",
            email=email,
            account_id=account_id,
            needs_proxy=False,
            eligibility_source="promotions_eligibility",
        )

    return None


def check_promos_sync(
    access_token: str,
    coupons: list[str] | tuple[str, ...] | None,
    proxy: str = "",
) -> dict[str, Any]:
    """Check several campaign coupons against one account in a single pass."""
    token, hint_email = _extract_token_and_hint_email(access_token)
    result: dict[str, Any] = {"success": True, "token_ok": False, "email": hint_email, "promos": []}
    if not token or not _is_valid_jwt_format(token):
        result["success"] = False
        result["reason"] = "invalid-token-format"
        return result
    jwt_email, jwt_account_id, exp = _jwt_claims(token)
    if exp is not None and exp <= time.time():
        result["success"] = False
        result["reason"] = "jwt-expired"
        result["email"] = jwt_email or hint_email
        return result
    result["token_ok"] = True
    result["email"] = jwt_email or hint_email
    result["account_id"] = jwt_account_id

    slug_list: list[str] = []
    for raw in coupons or ():
        slug = str(raw or "").strip()
        if slug and slug not in slug_list and not _is_disabled_coupon(slug):
            slug_list.append(slug)
    if not slug_list:
        slug_list = ["plus-1-month-free", "team-1-month-free", "plus-1-month-50-pct-off"]

    headers = _build_headers(token, account_id=jwt_account_id)
    timeout = _precheck_timeout()
    base_proxy = str(proxy or "").strip()
    proxy_url = base_proxy
    try:
        status, text, proxy_url = _http_get_with_retry(
            ACCOUNTS_CHECK_URL,
            headers=headers,
            proxy=proxy_url,
            base_proxy=base_proxy,
            timeout=timeout,
        )
    except Exception:
        result["success"] = False
        result["reason"] = "fetch-error"
        return result
    if status != 200:
        result["success"] = False
        result["reason"] = "token-401" if status == 401 else "fetch-error"
        return result
    try:
        acct_data = json.loads(text or "{}")
    except json.JSONDecodeError:
        result["success"] = False
        result["reason"] = "fetch-error"
        return result
    plan, parsed_email, parsed_id = _parse_accounts_payload(acct_data)
    result["plan_type"] = plan or "free"
    result["email"] = result.get("email") or parsed_email
    result["account_id"] = result.get("account_id") or parsed_id
    if result["account_id"]:
        headers["ChatGPT-Account-Id"] = result["account_id"]
    if _is_paid_plan(result["plan_type"]):
        result["already_paid"] = True
        for slug in slug_list:
            result["promos"].append({
                "coupon": slug,
                "state": "skipped",
                "eligible": False,
                "reason": "already-paid",
            })
        return result

    for slug in slug_list:
        url = f"{COUPON_CHECK_URL}?coupon={quote(slug, safe='')}&is_coupon_from_query_param=true"
        item: dict[str, Any] = {"coupon": slug, "state": "offline", "eligible": False, "reason": "fetch-error"}
        try:
            c_status, c_text, proxy_url = _http_get_with_retry(
                url,
                headers=headers,
                proxy=proxy_url,
                base_proxy=base_proxy,
                timeout=timeout,
            )
        except Exception:
            item["reason"] = "fetch-error"
            result["promos"].append(item)
            continue
        if c_status != 200:
            item["reason"] = "token-401" if c_status == 401 else "coupon-check-failed"
            result["promos"].append(item)
            continue
        try:
            data = json.loads(c_text or "{}")
        except json.JSONDecodeError:
            item["reason"] = "coupon-check-failed"
            result["promos"].append(item)
            continue
        if not isinstance(data, dict):
            item["reason"] = "coupon-check-failed"
            result["promos"].append(item)
            continue
        state = str(data.get("state") or "").strip().lower() or "unknown"
        redemption = data.get("redemption") if isinstance(data.get("redemption"), dict) else {}
        if state == "eligible":
            item.update(state="eligible", eligible=True, reason="ok")
        elif state == "already_redeemed" or any(redemption.get(k) for k in ("redeemed_by_user", "redeemed_by_workspace", "redeemed")):
            item.update(state="already_redeemed", eligible=False, reason="already-redeemed")
        else:
            item.update(state=state or "not_eligible", eligible=False, reason="not-eligible")
        result["promos"].append(item)
    return result


def precheck_account_sync(
    access_token: str,
    proxy: str = "",
    *,
    coupon: str | None = None,
    promoId: str | None = None,
    rail: str = "",
    spec: Any = None,
) -> dict[str, Any]:
    """Synchronous implementation of account pre-check (never raises on network errors)."""
    token, hint_email = _extract_token_and_hint_email(access_token)
    if not token:
        return _make_result(ok=False, token_ok=False, reason="empty-token")

    if not _is_valid_jwt_format(token):
        return _make_result(
            ok=False,
            token_ok=False,
            reason="invalid-token-format",
            email=hint_email,
        )

    jwt_email, jwt_account_id, exp = _jwt_claims(token)
    email = jwt_email or hint_email
    account_id = jwt_account_id

    if exp is not None and exp <= time.time():
        return _make_result(
            ok=False,
            token_ok=False,
            reason="jwt-expired",
            email=email,
            account_id=account_id,
        )

    timeout = _precheck_timeout()
    base_proxy = str(proxy or "").strip()
    proxy_url = base_proxy
    headers = _build_headers(token, account_id=account_id)

    try:
        status, text, proxy_url = _http_get_with_retry(
            ACCOUNTS_CHECK_URL,
            headers=headers,
            proxy=proxy_url,
            base_proxy=base_proxy,
            timeout=timeout,
        )
    except Exception:
        return _make_result(
            ok=False,
            token_ok=False,
            reason="fetch-error",
            email=email,
            account_id=account_id,
            needs_proxy=True,
        )

    if status == 401:
        return _make_result(
            ok=False,
            token_ok=False,
            reason="token-401",
            email=email,
            account_id=account_id,
            needs_proxy=False,
        )

    if status != 200:
        return _make_result(
            ok=False,
            token_ok=False,
            reason="fetch-error",
            email=email,
            account_id=account_id,
            needs_proxy=True,
        )

    try:
        acct_data = json.loads(text or "{}")
    except json.JSONDecodeError:
        return _make_result(
            ok=False,
            token_ok=False,
            reason="fetch-error",
            email=email,
            account_id=account_id,
            needs_proxy=True,
        )

    parsed_plan, parsed_email, parsed_account_id = _parse_accounts_payload(acct_data)
    plan_type = parsed_plan or "free"
    email = email or parsed_email
    account_id = account_id or parsed_account_id
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id

    if _is_paid_plan(plan_type):
        return _make_result(
            ok=True,
            token_ok=True,
            plan_type=plan_type,
            already_paid=True,
            coupon_state="",
            eligible=False,
            reason="already-paid",
            email=email,
            account_id=account_id,
            needs_proxy=False,
        )

    if coupon is not None:
        raw_coupon = coupon
    elif promoId is not None:
        raw_coupon = promoId
    else:
        raw_coupon = resolve_default_coupon(rail=rail, spec=spec)
    coupon_slug = str(raw_coupon or "").strip()
    if not coupon_slug or _is_disabled_coupon(coupon_slug):
        return _make_result(
            ok=True,
            token_ok=True,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="skipped",
            eligible=True,
            reason="ok",
            email=email,
            account_id=account_id,
            needs_proxy=False,
        )

    coupon_url = f"{COUPON_CHECK_URL}?coupon={quote(coupon_slug, safe='')}&is_coupon_from_query_param=true"
    primary_result: dict[str, Any] | None = None
    try:
        c_status, c_text, proxy_url = _http_get_with_retry(
            coupon_url,
            headers=headers,
            proxy=proxy_url,
            base_proxy=base_proxy,
            timeout=timeout,
        )
    except Exception:
        primary_result = _make_result(
            ok=False,
            token_ok=True,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="offline",
            eligible=False,
            reason="fetch-error",
            email=email,
            account_id=account_id,
            needs_proxy=True,
        )
        c_status, c_text = 0, ""

    if primary_result is None and c_status == 401:
        return _make_result(
            ok=False,
            token_ok=False,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="",
            eligible=False,
            reason="token-401",
            email=email,
            account_id=account_id,
            needs_proxy=False,
        )

    if primary_result is None and c_status != 200:
        primary_result = _make_result(
            ok=False,
            token_ok=True,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="offline",
            eligible=False,
            reason="coupon-check-failed",
            email=email,
            account_id=account_id,
            needs_proxy=c_status in (403, 429) or c_status >= 500,
        )

    coupon_data: Any = None
    if primary_result is None:
        try:
            coupon_data = json.loads(c_text or "{}")
        except json.JSONDecodeError:
            primary_result = _make_result(
                ok=False,
                token_ok=True,
                plan_type=plan_type,
                already_paid=False,
                coupon_state="offline",
                eligible=False,
                reason="coupon-check-failed",
                email=email,
                account_id=account_id,
                needs_proxy=True,
            )

    if primary_result is None and not isinstance(coupon_data, dict):
        primary_result = _make_result(
            ok=False,
            token_ok=True,
            plan_type=plan_type,
            already_paid=False,
            coupon_state="offline",
            eligible=False,
            reason="coupon-check-failed",
            email=email,
            account_id=account_id,
            needs_proxy=False,
        )

    if primary_result is None:
        raw_state = str(coupon_data.get("state") or "").strip().lower()
        redemption = coupon_data.get("redemption") if isinstance(coupon_data.get("redemption"), dict) else {}

        if (
            raw_state == "already_redeemed"
            or redemption.get("redeemed_by_user")
            or redemption.get("redeemed_by_workspace")
            or redemption.get("redeemed")
        ):
            return _make_result(
                ok=True,
                token_ok=True,
                plan_type=plan_type,
                already_paid=False,
                coupon_state="already_redeemed",
                eligible=False,
                reason="already-redeemed",
                email=email,
                account_id=account_id,
                needs_proxy=False,
            )

        if raw_state == "eligible":
            return _make_result(
                ok=True,
                token_ok=True,
                plan_type=plan_type,
                already_paid=False,
                coupon_state="eligible",
                eligible=True,
                reason="ok",
                email=email,
                account_id=account_id,
                needs_proxy=False,
            )

        if raw_state in ("not_eligible", "ineligible"):
            return _make_result(
                ok=True,
                token_ok=True,
                plan_type=plan_type,
                already_paid=False,
                coupon_state="not_eligible",
                eligible=False,
                reason="not-eligible",
                email=email,
                account_id=account_id,
                needs_proxy=False,
            )

        if raw_state == "offline":
            primary_result = _make_result(
                ok=False,
                token_ok=True,
                plan_type=plan_type,
                already_paid=False,
                coupon_state="offline",
                eligible=False,
                reason="coupon-check-failed",
                email=email,
                account_id=account_id,
                needs_proxy=False,
            )
        else:
            primary_result = _make_result(
                ok=True,
                token_ok=True,
                plan_type=plan_type,
                already_paid=False,
                coupon_state=raw_state or "not_eligible",
                eligible=False,
                reason="not-eligible",
                email=email,
                account_id=account_id,
                needs_proxy=False,
            )

    fallback_result = _check_promo_eligibility_fallback(
        coupon_slug,
        headers=headers,
        proxy=proxy_url,
        base_proxy=base_proxy,
        timeout=timeout,
        plan_type=plan_type,
        email=email,
        account_id=account_id,
    )
    if fallback_result is not None:
        return fallback_result
    return primary_result


async def precheck_account(
    access_token: str,
    proxy: str = "",
    *,
    coupon: str | None = None,
    promoId: str | None = None,
    rail: str = "",
    spec: Any = None,
) -> dict[str, Any]:
    """Run account pre-check off the event loop via ``asyncio.to_thread``."""
    return await asyncio.to_thread(
        precheck_account_sync,
        access_token,
        proxy,
        coupon=coupon,
        promoId=promoId,
        rail=rail,
        spec=spec,
    )
