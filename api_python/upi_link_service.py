from __future__ import annotations
import json
import os
import threading
import time
import uuid
from typing import Any
from urllib.parse import quote
try:  # package import (api_python.upi_link_service)
    from . import http_client, job_queue, oaics_flow, proxy_routing, session_auth, stripe_pages_flow
except ImportError:  # flat import (scripts/ adds api_python/ to sys.path)
    import http_client
    import job_queue
    import oaics_flow
    import proxy_routing
    import session_auth
    import stripe_pages_flow
MAX_REBUILD_ATTEMPTS = 2
RESOLVE_TOKEN_PROXY_RETRY_ATTEMPTS = 3
AMOUNT_POLICY_MAX = 50000


_OPTIONAL_CHECKOUT_BODY_KEYS = (
    'checkout_source',
    'purchase_attempt_id',
    'supports_saved_payment_link',
    'checkout_appearance',
    'team_plan_data',
    'promo_code',
)


def _apply_promo_and_team_options(checkout_body: dict[str, Any], options: dict[str, Any] | None) -> dict[str, Any]:
    opts = options or {}
    promo_code = str(opts.get('promo_code') or '').strip()
    if promo_code:
        checkout_body.pop('promo_campaign', None)
        checkout_body['promo_code'] = promo_code

    workspace = str(opts.get('workspace_name') or '').strip()
    seats_raw = opts.get('seat_quantity')
    interval = str(opts.get('price_interval') or '').strip()
    team_data = opts.get('team_plan_data') if isinstance(opts.get('team_plan_data'), dict) else {}
    team_data = dict(team_data)
    if workspace:
        team_data['workspace_name'] = workspace
    if seats_raw is not None and str(seats_raw).strip():
        try:
            team_data['seat_quantity'] = int(seats_raw)
        except (TypeError, ValueError):
            pass
    if interval:
        team_data['price_interval'] = interval
    if team_data:
        checkout_body['team_plan_data'] = team_data
    return checkout_body


def _apply_optional_checkout_fields(checkout_body: dict[str, Any], options: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(options, dict):
        return checkout_body
    for key in _OPTIONAL_CHECKOUT_BODY_KEYS:
        if key not in options:
            continue
        val = options.get(key)
        if val is None:
            continue
        if isinstance(val, bool):
            checkout_body[key] = val
        elif isinstance(val, str):
            cleaned = val.strip()
            if cleaned:
                checkout_body[key] = cleaned
        elif isinstance(val, (dict, list)):
            if val:
                checkout_body[key] = val
        else:
            checkout_body[key] = val
    return checkout_body


def _resolve_sessionshift_bridge(options: dict[str, Any] | None) -> str:
    if not isinstance(options, dict):
        return ''
    for key in ('x-sessionshift-bridge', 'X-SessionShift-Bridge', 'x_sessionshift_bridge', 'sessionshift_bridge', 'sessionshiftBridge'):
        val = options.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    hdrs = options.get('headers')
    if isinstance(hdrs, dict):
        for k, v in hdrs.items():
            if str(k or '').strip().lower() == 'x-sessionshift-bridge' and isinstance(v, str) and v.strip():
                return v.strip()
    return ''


def _resolve_positive_int(raw: Any, default: int, *, minimum: int = 1, maximum: int = 50) -> int:
    if raw is not None and str(raw).strip() != '':
        try:
            return max(minimum, min(maximum, int(raw)))
        except (TypeError, ValueError):
            pass
    return default


def _default_stripe_version() -> str:
    try:
        from .gopay_runtime import _DEFAULT_STRIPE_VERSION
        return _DEFAULT_STRIPE_VERSION
    except ImportError:
        try:
            from gopay_runtime import _DEFAULT_STRIPE_VERSION
            return _DEFAULT_STRIPE_VERSION
        except ImportError:
            return '2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1'


def _resolve_stripe_version(spec: Any = None, options: dict[str, Any] | None = None) -> str:
    opts = proxy_routing._normalize_options(options)
    opt_val = str(opts.get('stripe_version') or '').strip()
    if opt_val:
        return opt_val
    rid = str(getattr(spec, 'rail_id', '') or '').strip().upper()
    keys = (f'PAYRAIL_STRIPE_VERSION_{rid}', 'PAYRAIL_STRIPE_VERSION') if rid else ('PAYRAIL_STRIPE_VERSION',)
    for key in keys:
        env_val = str(os.environ.get(key) or '').strip()
        if env_val:
            return env_val
    return _default_stripe_version()


def _resolve_stripe_runtime_version(spec: Any = None, options: dict[str, Any] | None = None) -> str:
    opts = proxy_routing._normalize_options(options)
    opt_val = str(opts.get('stripe_runtime_version') or '').strip()
    if opt_val:
        return opt_val
    rid = str(getattr(spec, 'rail_id', '') or '').strip()
    try:
        from .gopay_runtime import discover_stripe_runtime_version
        return discover_stripe_runtime_version(rail_id=rid)
    except ImportError:
        try:
            from gopay_runtime import discover_stripe_runtime_version
            return discover_stripe_runtime_version(rail_id=rid)
        except ImportError:
            return '01fea00c60'


def _resolve_promo_coupon(spec: Any = None, options: dict[str, Any] | None = None) -> str:
    opts = proxy_routing._normalize_options(options)
    if 'promo_campaign_id' in opts and opts['promo_campaign_id'] is not None:
        raw = str(opts['promo_campaign_id']).strip()
        return '' if (not raw or proxy_routing._is_disabled_option(raw)) else raw
    if spec is not None and hasattr(spec, 'resolve_promo_campaign'):
        return str(spec.resolve_promo_campaign() or '').strip()
    rid = str(getattr(spec, 'rail_id', '') or '').strip().upper()
    keys = [f'PAYRAIL_PROMO_{rid}', 'PAYRAIL_PROMO'] if rid else ['PAYRAIL_PROMO']
    keys.append('PAYRAIL_UPI_PROMO_COUPON')
    for key in keys:
        val = str(os.environ.get(key) or '').strip()
        if val:
            return '' if proxy_routing._is_disabled_option(val) else val
    return ''


def _resolve_return_url_host(spec: Any, opts: dict[str, Any]) -> str:
    if 'return_url_host' in opts and opts['return_url_host'] is not None:
        raw = str(opts['return_url_host']).strip()
        if not raw or proxy_routing._is_disabled_option(raw):
            return ''
        return raw
    if spec is not None and hasattr(spec, 'resolve_return_url_host'):
        return str(spec.resolve_return_url_host('') or '').strip()
    return ''

def _refresh_session_metadata(
    session_token: str,
    proxy: str,
    device_id: str,
    *,
    base_proxy: str = '',
    max_attempts: int = RESOLVE_TOKEN_PROXY_RETRY_ATTEMPTS,
) -> dict[str, Any]:
    from curl_cffi import requests as cr
    token = str(session_token or '').strip()
    if not token:
        return {}
    current_proxy = str(proxy or '').strip()
    rotation_source = str(base_proxy or current_proxy).strip()
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        active_proxy = (
            proxy_routing._proxy_with_fresh_sid(rotation_source)
            if attempt > 1 and rotation_source
            else current_proxy
        )
        session = cr.Session(impersonate='chrome131')
        session.trust_env = False
        for name in session_auth.SESSION_COOKIE_NAMES:
            try:
                session.cookies.set(name, token, domain='chatgpt.com', path='/')
            except Exception:
                pass
        try:
            r = session.get(
                'https://chatgpt.com/api/auth/session?refresh=true',
                headers={
                    'Accept': 'application/json',
                    'Referer': 'https://chatgpt.com/',
                    'Origin': 'https://chatgpt.com',
                    'oai-device-id': device_id,
                },
                proxies={'http': active_proxy, 'https': active_proxy} if active_proxy else None,
                timeout=30,
            )
            if r.status_code != 200:
                return {}
            data = r.json() if r.text else {}
            if not isinstance(data, dict):
                return {}
            access_token = str(data.get('accessToken') or '').strip()
            rotated_pairs: list[tuple[str, str]] = []
            try:
                jar = getattr(session.cookies, 'jar', None)
                if jar is not None:
                    for c in jar:
                        cname = str(getattr(c, 'name', '') or '').strip()
                        cval = str(getattr(c, 'value', '') or '').strip()
                        if cname and cval:
                            rotated_pairs.append((cname, cval))
                elif hasattr(session.cookies, 'items'):
                    for cname, cval in session.cookies.items():
                        rotated_pairs.append((str(cname), str(cval)))
            except Exception:
                pass
            new_session_token = session_auth._reassemble_chunked_session_cookies(rotated_pairs) or token
            user_obj = data.get('user') if isinstance(data.get('user'), dict) else {}
            account_obj = data.get('account') if isinstance(data.get('account'), dict) else {}
            return {
                'session': data,
                'accessToken': access_token,
                'sessionToken': new_session_token,
                'planType': str(account_obj.get('planType') or data.get('planType') or '').strip(),
                'email': str(user_obj.get('email') or '').strip(),
                'account_id': str(account_obj.get('id') or (session_auth._jwt_account_id(access_token) if access_token else '') or '').strip(),
                'session_rotated': bool(new_session_token and new_session_token != token),
            }
        except Exception as exc:
            if attempt >= attempts or not proxy_routing.is_retryable_proxy_error(exc):
                return {}
        finally:
            session.close()
    return {}

def _refresh_access_token_from_session(session_token: str, proxy: str, device_id: str) -> str:
    meta = _refresh_session_metadata(session_token, proxy, device_id)
    return str(meta.get('accessToken') or '').strip()

def _request_with_sid_retry(
    client: http_client.UpiHttpClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    proxy: str,
    base_proxy: str = '',
    max_attempts: int = RESOLVE_TOKEN_PROXY_RETRY_ATTEMPTS,
) -> tuple[int, str, dict[str, str], str]:
    attempts = max(1, int(max_attempts))
    current_proxy = str(proxy or '').strip()
    rotation_source = str(base_proxy or current_proxy).strip()
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        active_proxy = (
            proxy_routing._proxy_with_fresh_sid(rotation_source)
            if attempt > 1 and rotation_source
            else current_proxy
        )
        try:
            st, body, resp_headers = client.request(method, url, headers=headers, proxy=active_proxy)
            return (st, body, resp_headers, active_proxy)
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts or not proxy_routing.is_retryable_proxy_error(exc):
                raise
    assert last_exc is not None
    raise last_exc

def resolve_upi_access_token(raw: str, proxy: str='', *, region: str='', spec: Any=None) -> str:
    token = session_auth.normalize_access_token(raw)
    session_token = session_auth._extract_session_token_from_raw(raw)
    if not token and not session_token:
        return ''
    eff_region = str(region or (getattr(spec, 'country', '') if spec is not None else '') or '').strip().upper()
    if proxy:
        proxy_url = str(proxy).strip()
    elif spec is not None:
        proxy_url = str(proxy_routing.resolve_rail_proxy(spec.rail_id, spec=spec) or '').strip()
    else:
        proxy_url = str(proxy_routing.resolve_upi_proxy() or '').strip()
    if not proxy_url:
        return token
    accept_lang = getattr(spec, 'accept_language', '') if spec is not None else ''
    browser_loc = getattr(spec, 'browser_locale', '') if spec is not None else ''
    client = http_client.UpiHttpClient(proxy_url, region=eff_region, accept_language=accept_lang, locale=browser_loc)
    active_proxy = proxy_url
    try:
        if token:
            st, _, _, active_proxy = _request_with_sid_retry(
                client,
                'GET',
                'https://chatgpt.com/backend-api/me',
                headers=http_client._chatgpt_headers(client, token),
                proxy=active_proxy,
                base_proxy=proxy_url,
            )
            if st == 200:
                return token
        if not session_token:
            return token
        fresh = _refresh_access_token_from_session(session_token, active_proxy, client.device_id)
        if not fresh:
            return token
        st2, _, _, active_proxy = _request_with_sid_retry(
            client,
            'GET',
            'https://chatgpt.com/backend-api/me',
            headers=http_client._chatgpt_headers(client, fresh),
            proxy=active_proxy,
            base_proxy=proxy_url,
        )
        return fresh if st2 == 200 else token
    finally:
        client.close()

def _fetch_promo_coupon_state(token: str, proxy: str, *, coupon: str='', promo_region: str='', spec: Any=None, override_proxy: str='') -> str:
    eff_coupon = str(coupon or _resolve_promo_coupon(spec) or '').strip()
    eff_region = str(promo_region or (spec.resolve_promotion_region() if spec is not None and hasattr(spec, 'resolve_promotion_region') else '') or '').strip()
    if not eff_coupon:
        return 'unknown'
    client = _spawn_region_client(proxy, eff_region, promotion=True, override_proxy=override_proxy, spec=spec)
    try:
        headers = http_client._chatgpt_headers(client, token, promotion=True)
        account_id = session_auth._jwt_account_id(token)
        if account_id:
            headers['ChatGPT-Account-Id'] = account_id
        promo_proxy = client.base_proxy or proxy_routing.resolve_upi_promotion_proxy(proxy, promotion_region=eff_region, override_proxy=override_proxy, spec=spec)
        url = f'https://chatgpt.com/backend-api/promo_campaign/check_coupon?coupon={quote(eff_coupon, safe="")}&is_coupon_from_query_param=true'
        status, text, _ = client.request('GET', url, headers=headers, proxy=promo_proxy)
        if status >= 400:
            return 'unknown'
        try:
            data = json.loads(text or '{}')
        except json.JSONDecodeError:
            return 'unknown'
        if not isinstance(data, dict):
            return 'unknown'
        state = str(data.get('state') or '').strip().lower()
        if state == 'eligible':
            return 'eligible'
        redemption = data.get('redemption') if isinstance(data.get('redemption'), dict) else {}
        if redemption.get('redeemed_by_user') or redemption.get('redeemed'):
            return 'already_redeemed'
        if state in ('not_eligible', 'ineligible'):
            return 'not_eligible'
        return state or 'unknown'
    finally:
        client.close()

def _assert_upi_promo_eligible(token: str, proxy: str, *, state: str | None=None, rail_id: str='', coupon: str='', promo_region: str='', spec: Any=None, override_proxy: str='') -> None:
    eff_rail = str(rail_id or getattr(spec, 'rail_id', '') or 'rail').strip()
    resolved = state if state is not None else _fetch_promo_coupon_state(token, proxy, coupon=coupon, promo_region=promo_region, spec=spec, override_proxy=override_proxy)
    if resolved in ('eligible', 'unknown'):
        return
    if resolved == 'already_redeemed':
        raise RuntimeError(f'{eff_rail} promo already redeemed')
    raise RuntimeError(f'{eff_rail} promo not eligible: state={resolved}')

def _spawn_region_client(base_proxy: str, region: str, *, fresh_sid: bool=False, promotion: bool=False, accept_language: str='', locale: str='', override_proxy: str='', spec: Any=None) -> http_client.UpiHttpClient:
    eff_region = str(region or (getattr(spec, 'country', '') if spec is not None else '') or '').strip().upper()
    if promotion:
        proxy = proxy_routing.resolve_upi_promotion_proxy(base_proxy, promotion_region=eff_region, override_proxy=override_proxy, spec=spec)
    else:
        source_proxy = str(override_proxy or base_proxy or '').strip()
        proxy = (proxy_routing.proxy_for_region(source_proxy, eff_region) or source_proxy) if eff_region else source_proxy
        if fresh_sid:
            proxy = proxy_routing._proxy_with_fresh_sid(proxy)
    return http_client.UpiHttpClient(proxy, region=eff_region, accept_language=accept_language, locale=locale)

def _warmup_india_client(client: http_client.UpiHttpClient, token: str, proxy: str) -> None:
    headers = http_client._chatgpt_headers(client, token)
    try:
        client.request('POST', 'https://chatgpt.com/backend-api/sentinel/ping', headers=http_client._target_headers(headers, '/backend-api/sentinel/ping', 'https://chatgpt.com/'), json_body={}, proxy=proxy, timeout=20.0)
    except Exception:
        pass

def _import_build_sentinel_token():
    """Optional OpenAI sentinel helper. Falls back to bundled QuickJS runner if Node is available."""
    try:
        from .chatgpt_rt_oauth.core.direct_protocol import build_sentinel_token
        return build_sentinel_token
    except ImportError:
        pass
    try:
        from chatgpt_rt_oauth.core.direct_protocol import build_sentinel_token
        return build_sentinel_token
    except ImportError:
        pass
    if os.environ.get('PAYRAIL_QUICKJS_SENTINEL', '').strip().lower() in ('0', 'false', 'off'):
        return None
    import shutil
    try:
        from sentinel_quickjs import _resolve_node_binary, get_sentinel_token_via_quickjs
    except ImportError:
        return None
    node_bin = _resolve_node_binary()
    if not (os.path.isfile(node_bin) or shutil.which(node_bin)):
        return None

    def _quickjs_adapter(
        session: Any,
        device_id: str,
        *,
        flow: str = 'authorize_continue',
        page_url: str = '',
        proxy: str = '',
        user_agent: str = '',
        language: str = '',
        locale: str = '',
        accept_language: str = '',
        languages: list[str] | None = None,
        **_unused: Any,
    ):
        resolved_lang = str(language or locale or '').strip()
        return get_sentinel_token_via_quickjs(
            session,
            device_id,
            flow=flow,
            page_url=page_url,
            proxy=proxy,
            user_agent=user_agent,
            language=resolved_lang,
            languages=languages,
            accept_language=accept_language,
        )

    return _quickjs_adapter

def _sync_sentinel_oai_sc(client: Any, oai_sc: str = '') -> None:
    val = str(oai_sc or '').strip()
    if not val:
        try:
            from sentinel_quickjs import _get_last_oai_sc
            val = str(_get_last_oai_sc() or '').strip()
        except Exception:
            val = ''
    if not val:
        return
    jar = getattr(getattr(client, 'session', None), 'cookies', None)
    if jar is None or not hasattr(jar, 'set'):
        return
    for domain in ('chatgpt.com', '.chatgpt.com', 'auth.openai.com', '.auth.openai.com'):
        try:
            jar.set('oai-sc', val, domain=domain, path='/')
        except Exception:
            pass

def _sentinel_checkout_headers(client: http_client.UpiHttpClient, *, page_url: str = '') -> dict[str, str]:
    """Sentinel headers required by the current payments/checkout create + update endpoints."""
    out: dict[str, str] = {}
    try:
        build_sentinel_token = _import_build_sentinel_token()
        if build_sentinel_token is None:
            return out
        resolved_page_url = str(page_url or '').strip() or 'https://chatgpt.com/'
        client_ua = str(getattr(client, 'ua', '') or '').strip()
        client_locale = str(getattr(client, 'locale', '') or '').strip()
        client_accept_lang = str(getattr(client, 'accept_language', '') or '').strip()
        try:
            token = build_sentinel_token(
                client.session,
                client.device_id,
                flow='chatgpt_checkout',
                page_url=resolved_page_url,
                proxy=client.proxy,
                user_agent=client_ua,
                language=client_locale,
                accept_language=client_accept_lang,
            )
        except TypeError:
            try:
                token = build_sentinel_token(
                    client.session,
                    client.device_id,
                    flow='chatgpt_checkout',
                    page_url=resolved_page_url,
                    proxy=client.proxy,
                )
            except TypeError:
                token = build_sentinel_token(client.session, client.device_id, flow='chatgpt_checkout')
        if token:
            out['OpenAI-Sentinel-Token'] = token
            out['OAI-Telemetry'] = '[1,null]'
            _sync_sentinel_oai_sc(client)
    except Exception:
        pass
    return out

def _attach_approve_sentinel(client: http_client.UpiHttpClient, headers: dict[str, str]) -> dict[str, str]:
    out = dict(headers)
    out['x-oai-is-client-observation'] = 'true'
    page_url = str(headers.get('referer') or headers.get('Referer') or 'https://chatgpt.com/').strip() or 'https://chatgpt.com/'
    client_ua = str(getattr(client, 'ua', '') or '').strip()
    client_locale = str(getattr(client, 'locale', '') or '').strip()
    client_accept_lang = str(getattr(client, 'accept_language', '') or '').strip()
    try:
        build_sentinel_token = _import_build_sentinel_token()
        if build_sentinel_token is None:
            out['_upi_sentinel_error'] = 'optional chatgpt_rt_oauth module not installed'
            return out
        for flow in ('checkout_session_approval', 'chatgpt_checkout', 'authorize_continue', 'checkout_pay', 'checkout_approve'):
            try:
                token = build_sentinel_token(client.session, client.device_id, flow=flow, user_agent=client_ua, sec_ch_ua=client.sec_ch_ua, impersonate=client.impersonate, sec_ch_ua_platform=client.sec_ch_ua_platform, accept_language=client_accept_lang, locale=client_locale, language=client_locale, page_url=page_url, proxy=client.proxy)
            except TypeError:
                try:
                    token = build_sentinel_token(client.session, client.device_id, flow=flow, user_agent=client_ua, sec_ch_ua=client.sec_ch_ua, impersonate=client.impersonate, sec_ch_ua_platform=client.sec_ch_ua_platform, accept_language=client_accept_lang, locale=client_locale)
                except TypeError:
                    token = build_sentinel_token(client.session, client.device_id, flow=flow)
            if token:
                out['OpenAI-Sentinel-Token'] = token
                out['OAI-Telemetry'] = '[1,null]'
                out['_upi_sentinel_flow'] = flow
                _sync_sentinel_oai_sc(client)
                break
        if out.get('OpenAI-Sentinel-Token') and not out.get('OpenAI-Sentinel-SO-Token'):
            try:
                from sentinel_quickjs import get_sentinel_so_token_via_quickjs
                so_tok = get_sentinel_so_token_via_quickjs(
                    client.session,
                    client.device_id,
                    flow=out.get('_upi_sentinel_flow') or 'checkout_session_approval',
                    page_url=page_url,
                    proxy=client.proxy,
                    user_agent=client_ua,
                    language=client_locale,
                    accept_language=client_accept_lang,
                )
                if so_tok:
                    out['OpenAI-Sentinel-SO-Token'] = so_tok
            except Exception:
                pass
    except Exception as exc:
        out['_upi_sentinel_error'] = str(exc)[:240]
    return out

def _first_string(data: Any, keys: list[str]) -> str:
    if not isinstance(data, dict):
        return ''
    for key in keys:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ''

def _coerce_minor_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_minor_units_amount(payload: Any, *, _depth: int = 0) -> int | None:
    if not isinstance(payload, dict) or _depth > 6:
        return None
    paths = (
        ('checkout_state', 'total', 'total', 'minorUnitsAmount'),
        ('checkout_state', 'total', 'total', 'minor_units_amount'),
        ('checkout_state', 'total', 'due', 'minorUnitsAmount'),
        ('checkout_state', 'total', 'due', 'minor_units_amount'),
        ('checkout_state', 'total', 'due_today', 'minorUnitsAmount'),
        ('checkout_state', 'total', 'minorUnitsAmount'),
        ('checkout_state', 'total', 'minor_units_amount'),
        ('checkout_state', 'due_today', 'minorUnitsAmount'),
        ('checkout_state', 'total_due', 'minorUnitsAmount'),
        ('checkout_state', 'amount_due', 'minorUnitsAmount'),
        ('checkout_state', 'minorUnitsAmount'),
        ('checkout_state', 'minor_units_amount'),
        ('total', 'total', 'minorUnitsAmount'),
        ('total', 'total', 'minor_units_amount'),
        ('total', 'due', 'minorUnitsAmount'),
        ('total', 'due', 'minor_units_amount'),
        ('total', 'minorUnitsAmount'),
        ('total', 'minor_units_amount'),
        ('due_today', 'minorUnitsAmount'),
        ('total_due', 'minorUnitsAmount'),
        ('amount_due', 'minorUnitsAmount'),
        ('minorUnitsAmount',),
        ('minor_units_amount',),
    )
    for path in paths:
        cur: Any = payload
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                cur = None
                break
            cur = cur.get(key)
        parsed = _coerce_minor_int(cur)
        if parsed is not None:
            return parsed
    for wrapper_key in ('checkout_state', 'checkout', 'checkout_session', 'session', 'data', 'result', 'summary', 'totals', 'pricing'):
        sub = payload.get(wrapper_key)
        if isinstance(sub, dict):
            found = _extract_minor_units_amount(sub, _depth=_depth + 1)
            if found is not None:
                return found
    return None


def _expected_amount(payload: dict) -> int:
    minor = _extract_minor_units_amount(payload)
    if minor is not None:
        return minor
    due = payload.get('total_summary', {}).get('due') if isinstance(payload.get('total_summary'), dict) else None
    if due is not None:
        try:
            return int(due)
        except (TypeError, ValueError):
            pass
    invoice = payload.get('invoice', {})
    if isinstance(invoice, dict) and invoice.get('amount_due') is not None:
        try:
            return int(invoice['amount_due'])
        except (TypeError, ValueError):
            pass
    total = 0
    found = False
    for item in payload.get('line_items') or []:
        if isinstance(item, dict) and item.get('amount') is not None:
            try:
                total += int(item['amount'])
                found = True
            except (TypeError, ValueError):
                pass
    return total if found else 0

def _payment_method_types(payload: dict) -> list[str]:
    methods: list[str] = []

    def push(val: Any) -> None:
        if isinstance(val, str):
            m = val.strip().lower()
            if m and m not in methods:
                methods.append(m)
        elif isinstance(val, list):
            for item in val:
                push(item)
        elif isinstance(val, dict) and isinstance(val.get('type'), str):
            push(val['type'])
    push(payload.get('payment_method_types'))
    return methods

def _ensure_payment_method_offered(payload: dict, spec: Any, phase: str) -> None:
    methods = _payment_method_types(payload)
    if spec.payment_method_type not in methods:
        raise RuntimeError(f"{phase} checkout does not offer {spec.payment_method_type} ({spec.country}); methods={','.join(methods) or 'none'}; need egress proxy (region-{spec.country}) for checkout/provider stages")

def _json_or_error(status: int, text: str, label: str) -> dict:
    if status >= 400:
        preview = (text or '')[:240]
        raise RuntimeError(f'{label} failed: HTTP {status} {preview}')
    try:
        data = json.loads(text or '{}')
    except json.JSONDecodeError as exc:
        raise RuntimeError(f'{label} invalid JSON') from exc
    if not isinstance(data, dict):
        raise RuntimeError(f'{label} unexpected response')
    return data

def extract_upi_link(
    access_token: str,
    proxy: str | None = None,
    *,
    job_id: str = '',
    on_step: Any = None,
    spec: Any = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        from .rail_specs import UPI_SPEC
    except ImportError:
        from rail_specs import UPI_SPEC
    opts = proxy_routing._normalize_options(options)
    spec = (spec or UPI_SPEC).with_overrides(opts)
    proxy_url = str(proxy or opts.get('proxy') or proxy_routing.resolve_rail_proxy(spec.rail_id, spec=spec) or '').strip()
    if not proxy_url and not proxy_routing.direct_egress_allowed(opts):
        raise RuntimeError(f'proxy is required for {spec.rail_id} extraction (or pass allow_direct when local egress country matches billing country)')
    raw_session = str(access_token or '').strip()
    orig_token = session_auth.normalize_access_token(raw_session)
    token = resolve_upi_access_token(raw_session, proxy_url, region=spec.country, spec=spec)
    if not token:
        raise ValueError('Access Token is required')
    steps: list[dict[str, str]] = []
    last_error: Exception | None = None

    def step(name: str, status: str, detail: str) -> None:
        steps.append({'name': name, 'status': status, 'detail': detail})
        if callable(on_step):
            try:
                on_step(list(steps))
            except Exception:
                pass
    if token != orig_token:
        step('session refresh', 'ok', 'accessToken refreshed via sessionToken')
    max_attempts = _resolve_positive_int(opts.get('retry_count'), MAX_REBUILD_ATTEMPTS, minimum=1, maximum=10)
    for attempt in range(1, max_attempts + 1):
        active_proxy = proxy_routing._proxy_with_fresh_sid(proxy_url) if attempt > 1 else proxy_url
        if attempt > 1:
            step('rebuild checkout', 'info', f'attempt {attempt}/{max_attempts}; fresh SID')
        client = http_client.UpiHttpClient(active_proxy, region=spec.country, accept_language=spec.accept_language, locale=spec.browser_locale)
        try:
            result = _run_upi_attempt(client, token, step, steps, spec=spec, options=opts, job_id=job_id)
            result['steps'] = steps
            return result
        except Exception as exc:
            last_error = exc
            detail = str(exc)
            if 'blocked by risk control' in detail.lower():
                raise
            if not _is_rebuild_retryable(exc) or attempt >= max_attempts:
                raise
            step('rebuild retry', 'warn', detail)
            http_client._human_pause('long')
        finally:
            try:
                client.close()
            except Exception:
                pass
    raise last_error or RuntimeError('extract failed after rebuild retries')


def _run_upi_attempt(
    client: http_client.UpiHttpClient,
    token: str,
    step: Any,
    steps: list[dict[str, str]],
    *,
    spec: Any,
    options: dict[str, Any] | None = None,
    job_id: str = '',
) -> dict[str, Any]:
    opts = proxy_routing._normalize_options(options)
    stripe_version = _resolve_stripe_version(spec, opts)
    sessionshift_bridge = _resolve_sessionshift_bridge(opts)
    india_base = client.base_proxy
    checkout_proxy = proxy_routing.proxy_for_region(india_base, spec.country) or india_base
    stripe_proxy = proxy_routing._resolve_stripe_proxy(checkout_proxy, spec=spec, options=opts)
    headers = http_client._chatgpt_headers(client, token, sessionshift_bridge=sessionshift_bridge)
    step('browser fingerprint', 'ok', f'{spec.country} chrome TLS={client.impersonate}; ua=Chrome/{client.chrome_full}; locale={client.locale}; did={client.device_id[:8]}')
    http_client._human_pause('short')
    checkout_body = spec.checkout_body(
        plan_name=str(opts.get('plan_name') or '').strip() or None,
        ui_mode=str(opts.get('checkout_ui_mode') or '').strip(),
    )
    _apply_optional_checkout_fields(checkout_body, opts)
    _apply_promo_and_team_options(checkout_body, opts)
    ch = dict(headers)
    ch['x-openai-target-path'] = '/backend-api/payments/checkout'
    ch['x-openai-target-route'] = '/backend-api/payments/checkout'
    attestation = ''
    account_id = ''
    # Warm up chatgpt.com/ and sentinel/ping BEFORE building the sentinel token and
    # sending checkout so __cf_bm + edge cookies are populated first.
    try:
        try:
            from .gopay_runtime import attestation_from_env, extract_attestation, jwt_account_id as _rt_account_id
        except ImportError:
            from gopay_runtime import attestation_from_env, extract_attestation, jwt_account_id as _rt_account_id
        _att = attestation_from_env(spec.rail_id, str(opts.get('attestation') or '').strip())
        _promo_q = (checkout_body.get('promo_campaign') or {}).get('promo_campaign_id') or ''
        _warm_url = f'https://chatgpt.com/?promo_campaign={_promo_q}' if _promo_q else 'https://chatgpt.com/'
        _ws, _wtext, _ = client.request('GET', _warm_url, headers={'accept': 'text/html,application/xhtml+xml', 'user-agent': client.ua}, proxy=checkout_proxy)
        if not _att:
            _att = extract_attestation(_wtext)
        if _att:
            attestation = _att
            ch['oai-web-deployment-attestation'] = _att
        _acct = _rt_account_id(token)
        if _acct:
            account_id = _acct
            ch['ChatGPT-Account-Id'] = _acct
    except ImportError:
        account_id = session_auth._jwt_account_id(token)
        if account_id:
            ch['ChatGPT-Account-Id'] = account_id
    headers['cookie'] = http_client._merged_cookie_header(client)
    ch['cookie'] = headers['cookie']
    _warmup_india_client(client, token, checkout_proxy)
    try:
        client.request(
            'GET',
            f'https://chatgpt.com/backend-api/checkout_pricing_config/configs/{spec.country}',
            headers=http_client._target_headers(headers, f'/backend-api/checkout_pricing_config/configs/{spec.country}', 'https://chatgpt.com/'),
            proxy=checkout_proxy,
            timeout=20.0,
        )
    except Exception:
        pass
    headers['cookie'] = http_client._merged_cookie_header(client)
    ch['cookie'] = headers['cookie']
    ch.update(_sentinel_checkout_headers(client, page_url='https://chatgpt.com/'))
    status, text, _ = client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout', headers=ch, json_body=checkout_body, proxy=checkout_proxy)
    headers['cookie'] = http_client._merged_cookie_header(client)
    checkout = _json_or_error(status, text, 'checkout create')
    checkout_minor = _extract_minor_units_amount(checkout)
    checkout_amount = oaics_flow._oaics_amount_minor(checkout)
    cs_id = _first_string(checkout, ['checkout_session_id', 'session_id', 'id'])
    if not cs_id or not (cs_id.startswith('cs_') or cs_id.startswith('oaics_')):
        raise RuntimeError(f'checkout missing cs_id: {text[:200]}')
    processor_entity = _first_string(checkout, ['processor_entity', 'processorEntity']) or 'openai_ie'
    stripe_pk = _first_string(checkout, ['publishable_key']) or ''
    step('checkout', 'ok', f'{spec.country} bootstrap cs={cs_id}')

    stripe_client: http_client.UpiHttpClient | None = None
    if stripe_proxy != checkout_proxy:
        stripe_client = http_client.UpiHttpClient(
            stripe_proxy, region=spec.country,
            accept_language=spec.accept_language, locale=spec.browser_locale,
        )
        step('stripe route', 'ok', 'direct' if not stripe_proxy else 'separate egress')
    try:
        if cs_id.startswith('oaics_'):
            return oaics_flow._run_oaics_flow(
                client, token, cs_id, processor_entity, stripe_pk, checkout_proxy,
                step, steps,
                spec=spec, opts=opts,
                attestation=attestation,
                account_id=account_id,
                stripe_version=stripe_version,
                job_id=job_id,
                sessionshift_bridge=sessionshift_bridge,
                checkout_amount=checkout_amount,
                checkout_minor=checkout_minor,
                stripe_client=stripe_client, stripe_proxy=stripe_proxy,
            )

        http_client._human_pause('med')

        def stripe_init(active: http_client.UpiHttpClient, proxy: str) -> dict:
            form = stripe_pages_flow._stripe_init_form(stripe_pk, spec, stripe_version=stripe_version)
            st, body, _ = active.request('POST', f'https://api.stripe.com/v1/payment_pages/{cs_id}/init', headers=http_client._stripe_headers(active), form=form, proxy=proxy)
            data = _json_or_error(st, body, 'stripe init')
            hosted = _first_string(data, ['stripe_hosted_url'])
            if not hosted:
                raise RuntimeError('stripe init missing stripe_hosted_url')
            data['_stripe_hosted_url'] = hosted
            return data
        init = stripe_init(stripe_client or client, stripe_proxy)
        _ensure_payment_method_offered(init, spec, f'{spec.country} bootstrap')
        bootstrap_amount = _expected_amount(init)
        step('stripe init', 'ok', f"amount={bootstrap_amount}; methods={','.join(_payment_method_types(init))}")
        http_client._human_pause('med')
        promo_region = spec.resolve_promotion_region()
        promo_campaign = spec.resolve_promo_campaign()
        # Live finding (Aug 2026): if initial /checkout already attached promo_campaign and
        # init amount is already 0 within the same region, re-calling checkout/update can
        # reset Stripe's snapshot back to full price. Only call checkout/update for cross-region
        # handoffs or when amount is not yet zero.
        needs_promo_update = bool(promo_region and promo_campaign) and (
            promo_region.upper() != spec.country.upper()
            or 'promo_campaign' not in checkout_body
            or bootstrap_amount != 0
        )
        if needs_promo_update:
            promo_override = str(opts.get('promotion_proxy') or '').strip()
            vn_client = _spawn_region_client(india_base, promo_region, promotion=True, override_proxy=promo_override, spec=spec)
            promotion_proxy = vn_client.base_proxy or proxy_routing.resolve_upi_promotion_proxy(india_base, promotion_region=promo_region, override_proxy=promo_override, spec=spec)
            promo_headers = http_client._chatgpt_headers(vn_client, token, promotion=True, sessionshift_bridge=sessionshift_bridge)
            step(f'{promo_region} promo fingerprint', 'ok', f'{promo_region} chrome TLS={vn_client.impersonate}; locale={vn_client.locale}; did={vn_client.device_id[:8]}; proxy={proxy_routing._mask_proxy_summary(promotion_proxy)}')
            http_client._human_pause('short')
            referer = f'https://chatgpt.com/checkout/{processor_entity}/{cs_id}'
            promo_body = {'checkout_session_id': cs_id, 'processor_entity': processor_entity, 'plan_name': checkout_body['plan_name'], 'price_interval': 'month', 'seat_quantity': 1, 'promo_campaign': {'promo_campaign_id': promo_campaign, 'is_coupon_from_query_param': False}}
            try:
                update_headers = http_client._target_headers(promo_headers, '/backend-api/payments/checkout/update', referer)
                update_headers.update(_sentinel_checkout_headers(vn_client, page_url=referer))
                if attestation:
                    update_headers['oai-web-deployment-attestation'] = attestation
                if account_id:
                    update_headers['ChatGPT-Account-Id'] = account_id
                st, text, _ = vn_client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout/update', headers=update_headers, json_body=promo_body, proxy=promotion_proxy)
                promo = _json_or_error(st, text, 'checkout promotion update')
                if promo.get('success') is False:
                    raise RuntimeError(f'promotion update rejected: {text[:200]}')
                step(f'{promo_region} promotion update', 'ok', f'checkout/update via {promo_region} IP succeeded')
            finally:
                vn_client.close()
            step('region handoff', 'info', f'cooling down after {promo_region} promo; spawning fresh {spec.country} identity')
            http_client._human_pause('handoff')
            client.close()
            india = _spawn_region_client(india_base, spec.country, fresh_sid=True, accept_language=spec.accept_language, locale=spec.browser_locale, spec=spec)
            try:
                return stripe_pages_flow._run_upi_india_phase(india, token=token, step=step, steps=steps, cs_id=cs_id, processor_entity=processor_entity, stripe_pk=stripe_pk, stripe_init=stripe_init, referer=referer, india_base=india_base, spec=spec, options=opts, attestation=attestation, account_id=account_id, stripe_version=stripe_version, job_id=job_id, stripe_client=stripe_client, stripe_proxy=stripe_proxy if stripe_proxy != checkout_proxy else None)
            finally:
                india.close()
        referer = f'https://chatgpt.com/checkout/{processor_entity}/{cs_id}'
        return stripe_pages_flow._run_upi_india_phase(client, token=token, step=step, steps=steps, cs_id=cs_id, processor_entity=processor_entity, stripe_pk=stripe_pk, stripe_init=stripe_init, referer=referer, india_base=india_base, spec=spec, options=opts, attestation=attestation, account_id=account_id, stripe_version=stripe_version, job_id=job_id, stripe_client=stripe_client, stripe_proxy=stripe_proxy if stripe_proxy != checkout_proxy else None)
    finally:
        if stripe_client is not None:
            stripe_client.close()

def _is_rebuild_retryable(exc: Exception) -> bool:
    detail = str(exc).lower()
    if 'blocked by risk control' in detail or 'result=blocked' in detail:
        return False
    if 'network request failed' in detail or 'proxy connect' in detail or 'curl:' in detail:
        return False
    if 'amount policy' in detail:
        return True
    if 'redirect not ready' in detail or 'redirect url resolution' in detail:
        return True
    if 'unusual activity' in detail:
        return True
    return any((code in detail for code in ('502', '503', '504')))

def _run_job(
    job_id: str,
    access_token: str,
    proxy: str,
    user_id: str,
    *,
    spec: Any = None,
    options: dict[str, Any] | None = None,
) -> None:
    from .upi_link_admin_service import finalize_upi_link_record
    from .portal_tools_service import sanitize_upi_extract_message
    from .rail_specs import UPI_SPEC
    opts = proxy_routing._normalize_options(options)
    spec = (spec or UPI_SPEC).with_overrides(opts)
    promo_region = spec.resolve_promotion_region()
    promo_override = str(opts.get('promotion_proxy') or '').strip()
    promo_proxy = proxy_routing.resolve_upi_promotion_proxy(proxy, promotion_region=promo_region, override_proxy=promo_override, spec=spec) if promo_region else ''
    debug_ctx = {
        'rail_id': spec.rail_id,
        'checkout_region': spec.country,
        'promotion_region': promo_region or '',
        'provider_region': spec.country,
        'proxy': proxy_routing._mask_proxy_summary(proxy_routing.proxy_for_region(proxy, spec.country)),
        'promotion_proxy': proxy_routing._mask_proxy_summary(promo_proxy),
        'tls_impersonate': f'chrome-{spec.country.lower()}',
        'human_delay': True,
    }
    steps_snapshot: list[dict[str, str]] = []

    def step_hook(steps: list[dict[str, str]]) -> None:
        nonlocal steps_snapshot
        steps_snapshot = steps
        job_queue._persist_job_progress(job_id, steps=steps, debug=debug_ctx)
    lock_fd = -1
    job_queue._queue_register_waiting(job_id)
    try:
        lock_fd = job_queue._acquire_extract_slot(job_id)
        existing = job_queue._get_job(job_id)
        if existing and str(existing.get('status') or '') != 'processing':
            return
        job_queue._queue_set_active(job_id)
        output = extract_upi_link(access_token, proxy=proxy, job_id=job_id, on_step=step_hook, spec=spec, options=opts)
        steps = output.get('steps') or steps_snapshot
        finalize_upi_link_record(job_id, status='completed', rail_id=spec.rail_id, long_url=str(output.get('long_url') or '').strip(), currency=str(output.get('currency') or spec.currency), result_message='', steps_json=json.dumps(steps, ensure_ascii=False), debug_json=json.dumps({**debug_ctx, 'amount': output.get('amount')}, ensure_ascii=False), amount=output.get('amount'))
        job_queue._write_debug_artifact(job_id, {'job_id': job_id, 'rail_id': spec.rail_id, 'status': 'completed', 'steps': steps, 'debug': debug_ctx, 'output': output, 'updated_at': time.time()})
        job_queue._patch_job(job_id, status='completed', output=output, error='')
    except Exception as exc:
        job = job_queue._get_job(job_id) or {}
        steps = steps_snapshot or ((job.get('output') or {}).get('steps') if isinstance(job.get('output'), dict) else []) or []
        raw = sanitize_upi_extract_message(exc)
        fail_stage = job_queue._infer_fail_stage(steps, raw)
        finalize_upi_link_record(job_id, status='failed', rail_id=spec.rail_id, currency=spec.currency, result_message=raw, result_message_raw=raw, steps_json=json.dumps(steps, ensure_ascii=False), debug_json=json.dumps(debug_ctx, ensure_ascii=False), fail_stage=fail_stage)
        job_queue._write_debug_artifact(job_id, {'job_id': job_id, 'rail_id': spec.rail_id, 'status': 'failed', 'error': raw, 'fail_stage': fail_stage, 'steps': steps, 'debug': debug_ctx, 'updated_at': time.time()})
        job_queue._patch_job(job_id, status='failed', error=raw, output={'steps': steps})
    finally:
        job_queue._release_extract_slot(lock_fd)
        job_queue._queue_unregister(job_id)

def start_rail_extract(
    rail_id: str,
    access_token: str,
    *,
    user_id: str = '',
    proxy: str = '',
    spec: Any = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from .upi_link_admin_service import insert_upi_link_record
    from .rail_specs import get_spec
    opts = proxy_routing._normalize_options(options)
    base_spec = spec if spec is not None else get_spec(rail_id)
    effective_spec = base_spec.with_overrides(opts)
    raw_session = str(access_token or '').strip()
    resolved_proxy = str(proxy or opts.get('proxy') or proxy_routing.resolve_rail_proxy(effective_spec.rail_id, spec=effective_spec) or '').strip()
    if not resolved_proxy and not proxy_routing.direct_egress_allowed(opts):
        return {'success': False, 'error': f'proxy is required for {effective_spec.rail_id} extraction ({effective_spec.proxy_env_var or "PAYRAIL_PROXY"}); or pass allow_direct when local egress country matches billing country'}
    token = resolve_upi_access_token(raw_session, resolved_proxy, region=effective_spec.country, spec=effective_spec)
    if not token:
        return {'success': False, 'error': 'Please paste a valid accessToken or session JSON'}
    email = session_auth._jwt_email(token)
    promo_campaign = effective_spec.resolve_promo_campaign()
    promo_region = effective_spec.resolve_promotion_region()
    promo_override = str(opts.get('promotion_proxy') or '').strip()
    promo_state = ''
    if promo_campaign and promo_region:
        promo_state = _fetch_promo_coupon_state(token, resolved_proxy, coupon=promo_campaign, promo_region=promo_region, spec=effective_spec, override_proxy=promo_override)
        try:
            _assert_upi_promo_eligible(token, resolved_proxy, state=promo_state, rail_id=effective_spec.rail_id, coupon=promo_campaign, promo_region=promo_region, spec=effective_spec, override_proxy=promo_override)
        except Exception as exc:
            fail_id = uuid.uuid4().hex
            insert_upi_link_record(job_id=fail_id, rail_id=effective_spec.rail_id, user_id=user_id, email=email, promo_state=promo_state, currency=effective_spec.currency, status='failed', result_message=str(exc), result_message_raw=str(exc), fail_stage='precheck')
            return {'success': False, 'error': str(exc)}
    job_id = uuid.uuid4().hex
    now = time.time()
    promo_proxy_masked = proxy_routing._mask_proxy_summary(proxy_routing.resolve_upi_promotion_proxy(resolved_proxy, promotion_region=promo_region, override_proxy=promo_override, spec=effective_spec)) if promo_region else ''
    insert_upi_link_record(
        job_id=job_id,
        rail_id=effective_spec.rail_id,
        user_id=user_id,
        email=email,
        promo_state=promo_state,
        currency=effective_spec.currency,
        status='processing',
        debug_json=json.dumps({
            'rail_id': effective_spec.rail_id,
            'checkout_region': effective_spec.country,
            'promotion_region': promo_region or '',
            'proxy': proxy_routing._mask_proxy_summary(proxy_routing.proxy_for_region(resolved_proxy, effective_spec.country)),
            'promotion_proxy': promo_proxy_masked,
        }, ensure_ascii=False),
    )
    job_queue._set_job({'job_id': job_id, 'rail_id': effective_spec.rail_id, 'status': 'processing', 'user_id': str(user_id or ''), 'error': '', 'output': None, 'created_at': now, 'updated_at': now})
    threading.Thread(target=_run_job, args=(job_id, raw_session, resolved_proxy, user_id), kwargs={'spec': effective_spec, 'options': opts}, daemon=True, name=f'payrail-{effective_spec.rail_id}-{job_id[:8]}').start()
    return {'success': True, 'job_id': job_id, 'rail_id': effective_spec.rail_id, 'status': 'processing', **job_queue.get_upi_queue_snapshot(job_id)}

def start_upi_link_extract(
    access_token: str,
    *,
    user_id: str = '',
    proxy: str = '',
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return start_rail_extract('upi', access_token, user_id=user_id, proxy=proxy, options=options)

def get_upi_link_status(job_id: str, *, user_id: str='') -> dict[str, Any]:
    jid = str(job_id or '').strip()
    if not jid:
        return {'success': False, 'error': 'Missing job_id'}
    job = job_queue._get_job(jid)
    if not job:
        return {'success': False, 'error': 'Job not found or expired'}
    job = job_queue._recover_stale_job(job)
    created = float(job.get('created_at') or 0)
    if created and time.time() - created > job_queue._JOB_TTL_SEC:
        return {'success': False, 'error': 'Job not found or expired'}
    owner = str(job.get('user_id') or '')
    if owner and user_id and (owner != str(user_id)):
        return {'success': False, 'error': 'Job not found or expired'}
    status = str(job.get('status') or 'processing')
    from .portal_tools_service import sanitize_upi_extract_message
    rail_id = str(job.get('rail_id') or '').strip()
    payload: dict[str, Any] = {'success': True, 'job_id': jid, 'rail_id': rail_id, 'status': status, 'error': sanitize_upi_extract_message(job.get('error'))}
    if status == 'processing':
        payload.update(job_queue.get_upi_queue_snapshot(jid))
    output = job.get('output')
    if isinstance(output, dict):
        eff_rail = str(output.get('rail_id') or rail_id).strip()
        default_currency = ''
        if eff_rail:
            try:
                from .rail_specs import SPECS
            except ImportError:
                from rail_specs import SPECS
            sp = SPECS.get(eff_rail.lower())
            if sp is not None:
                default_currency = sp.currency
        payload['long_url'] = output.get('long_url') or ''
        payload['currency'] = output.get('currency') or default_currency
        payload['rail_id'] = eff_rail
        payload['steps'] = output.get('steps') if isinstance(output.get('steps'), list) else []
        if output.get('amount') is not None:
            payload['amount'] = output.get('amount')
        for qr_key in ('qr_data', 'qr_image_url', 'qr_image_url_svg', 'mobile_auth_url', 'qr_expires_at'):
            if output.get(qr_key) not in (None, ''):
                payload[qr_key] = output.get(qr_key)
    return payload
