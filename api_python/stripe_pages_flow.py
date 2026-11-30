"""Stripe payment_pages (cs_live) checkout, approval pool, redirect polling, and URL extraction."""
from __future__ import annotations

import json
import os
import random
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

try:  # package import
    from . import http_client
    from .identity import env_billing_identity
    from .proxy_routing import (
        _is_disabled_option,
        _mask_proxy_summary,
        _normalize_options,
        _proxy_with_fresh_sid,
        proxy_for_region,
    )
    from .response_alias import apply_extract_aliases
    from .session_auth import _jwt_email
except ImportError:  # flat import
    import http_client
    from identity import env_billing_identity
    from proxy_routing import (
        _is_disabled_option,
        _mask_proxy_summary,
        _normalize_options,
        _proxy_with_fresh_sid,
        proxy_for_region,
    )
    from response_alias import apply_extract_aliases
    from session_auth import _jwt_email

MAX_APPROVE_ATTEMPTS = 6
MAX_REDIRECT_POLL_ATTEMPTS = 15
APPROVED_REDIRECT_POLL_ATTEMPTS = 20

UPI_SCHEME_RE = re.compile('upi://pay[^\\s\\"\'<>]*', re.I)
STRIPE_HOSTED_RE = re.compile('https://hooks\\.stripe\\.com/redirect/[^\\s\\"\'<>]+', re.I)
STRIPE_PM_REDIRECT_RE = re.compile('https://pm-redirects\\.stripe\\.com/authorize/[^\\s\\"\'<>]+', re.I)
STRIPE_INTERMEDIATE_HOP_RE = re.compile('^https://(?:hooks\\.stripe\\.com/redirect/|pm-redirects\\.stripe\\.com/authorize/)', re.I)
STRIPE_UPI_INSTRUCTIONS_RE = re.compile('https://payments\\.stripe\\.com/upi/instructions/[^\\s\\"\'<>]+', re.I)
HTML_META_REFRESH_RE = re.compile(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url=([^"\'\s>]+)', re.I)
JS_LOCATION_REDIRECT_RE = re.compile(r'(?:window\.location(?:\.href)?|location\.replace)\s*(?:=|\()\s*["\'](https?://[^"\'\s<>]+)["\']', re.I)


def _svc():
    try:
        from . import upi_link_service as svc
    except ImportError:
        import upi_link_service as svc
    return svc


def _spec_regexes(spec: Any) -> tuple:
    if spec is None:
        try:
            from .rail_specs import _GENERIC_PAYMENT_PATTERNS
        except ImportError:
            from rail_specs import _GENERIC_PAYMENT_PATTERNS
        return tuple(re.compile(pat, re.I) for pat in _GENERIC_PAYMENT_PATTERNS)
    return tuple(re.compile(pat, re.I) for pat in spec.url_patterns)


def _is_rail_url(url: str, spec: Any = None) -> bool:
    u = str(url or '').strip()
    if not u:
        return False
    for regex in _spec_regexes(spec):
        if regex.search(u):
            return True
    return False


def _is_upi_url(url: str) -> bool:
    try:
        from .rail_specs import UPI_SPEC
    except ImportError:
        from rail_specs import UPI_SPEC
    return _is_rail_url(url, UPI_SPEC)


def _extract_rail_from_text(text: str, spec: Any = None) -> str:
    for regex in _spec_regexes(spec):
        m = regex.search(text or '')
        if m:
            return m.group(0)
    return ''


def _extract_upi_from_text(text: str) -> str:
    try:
        from .rail_specs import UPI_SPEC
    except ImportError:
        from rail_specs import UPI_SPEC
    return _extract_rail_from_text(text, UPI_SPEC)


def _payment_page_poll_summary(payload: Any) -> str:
    if not isinstance(payload, dict):
        return str(payload or '')[:180]
    keys = ','.join(list(payload.keys())[:8])
    state = payload.get('state')
    submission = payload.get('submission_attempt')
    if not state and isinstance(submission, dict):
        state = submission.get('state')
    status = payload.get('status') or payload.get('payment_status')
    setup_intent = payload.get('setup_intent')
    if not status and isinstance(setup_intent, dict):
        status = setup_intent.get('status')
    return f"keys=[{keys}]; state={state or '-'}; status={status or '-'}"


def _is_stripe_intermediate_hop(url: str) -> bool:
    return bool(STRIPE_INTERMEDIATE_HOP_RE.search(str(url or '').strip()))


def _is_terminal_rail_url(url: str, spec: Any = None) -> bool:
    u = str(url or '').strip()
    if not u or _is_stripe_intermediate_hop(u):
        return False
    return _is_rail_url(u, spec)


def _extract_terminal_rail_from_text(text: str, spec: Any = None) -> str:
    for regex in _spec_regexes(spec):
        for m in regex.finditer(text or ''):
            cand = m.group(0)
            if not _is_stripe_intermediate_hop(cand):
                return cand
    return ''


def _find_upi_action_url(value: Any, spec: Any = None) -> str:
    if isinstance(value, dict):
        na = value.get('next_action') or {}
        if isinstance(na, dict):
            for action_key in ('upi_handle_redirect_or_display_qr_code', 'display_upi_qr_code'):
                action = na.get(action_key) or {}
                if isinstance(action, dict):
                    hosted = str(action.get('hosted_instructions_url') or '').strip()
                    if hosted:
                        return hosted
                    qr_obj = action.get('qr_code') or {}
                    if isinstance(qr_obj, dict):
                        for qr_field in ('data', 'image_url_png', 'image_url_svg'):
                            qr = str(qr_obj.get(qr_field) or '').strip()
                            if qr and (_is_rail_url(qr, spec) or qr.lower().startswith('upi://') or qr_field != 'data'):
                                return qr
            redirect = na.get('redirect_to_url') or {}
            if isinstance(redirect, dict):
                url = str(redirect.get('url') or '').strip()
                if _is_rail_url(url, spec) or _is_stripe_intermediate_hop(url):
                    return url
            for sub_key, sub in na.items():
                if sub_key in ('type', 'upi_handle_redirect_or_display_qr_code', 'display_upi_qr_code', 'redirect_to_url'):
                    continue
                if isinstance(sub, dict):
                    for field in ('hosted_instructions_url', 'hosted_voucher_url', 'redirect_url', 'mobile_app_redirect_url', 'native_url', 'url'):
                        cand = str(sub.get(field) or '').strip()
                        if cand and (_is_rail_url(cand, spec) or _is_stripe_intermediate_hop(cand)):
                            return cand
                    qr_obj = sub.get('qr_code') or {}
                    if isinstance(qr_obj, dict):
                        for qr_field in ('data', 'image_url_png', 'image_url_svg'):
                            qr = str(qr_obj.get(qr_field) or '').strip()
                            if qr and (_is_rail_url(qr, spec) or qr_field != 'data'):
                                return qr
        for key in ('url', 'redirect_url', 'hosted_url'):
            url = str(value.get(key) or '').strip()
            if _is_rail_url(url, spec):
                return url
        for item in value.values():
            found = _find_upi_action_url(item, spec)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_upi_action_url(item, spec)
            if found:
                return found
    elif isinstance(value, str):
        return _extract_rail_from_text(value, spec)
    return ''


def _extract_redirect_url(payload: Any, spec: Any = None) -> str:
    if isinstance(payload, dict):
        found = _find_upi_action_url(payload, spec)
        if found:
            return found
        na = payload.get('next_action') or {}
        if isinstance(na, dict):
            redirect = na.get('redirect_to_url') or {}
            if isinstance(redirect, dict):
                url = str(redirect.get('url') or '').strip()
                if url:
                    return url
        for item in payload.values():
            found = _extract_redirect_url(item, spec)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _extract_redirect_url(item, spec)
            if found:
                return found
    elif isinstance(payload, str):
        return _extract_rail_from_text(payload, spec)
    return ''


def _confirm_requires_approval(payload: dict) -> bool:
    return str((payload.get('submission_attempt') or {}).get('state') or '') == 'requires_approval'


def _chatgpt_success_return_url(cs_id: str, processor_entity: str) -> str:
    return f'https://chatgpt.com/checkout/success?processor_entity={processor_entity}&checkout_session_id={cs_id}'


def _stripe_confirm_return_url(
    cs_id: str,
    processor_entity: str,
    stripe_hosted_url: str,
    *,
    rail_id: str = '',
    return_url_host: str | None = None,
) -> str:
    hosted = stripe_hosted_url.strip() or f'https://checkout.stripe.com/c/pay/{cs_id}'
    if return_url_host is None:
        target_host = ''
        if rail_id:
            try:
                from .rail_specs import SPECS
            except ImportError:
                from rail_specs import SPECS
            sp = SPECS.get(rail_id.lower())
            if sp is not None:
                target_host = sp.resolve_return_url_host()
    else:
        raw_host = str(return_url_host).strip()
        target_host = '' if _is_disabled_option(raw_host) else raw_host
    if target_host and hosted.startswith('https://checkout.stripe.com'):
        hosted = f'https://{target_host}' + hosted[len('https://checkout.stripe.com'):]
    parsed = urlparse(hosted)
    allowed_hosts = {'checkout.stripe.com'}
    if target_host:
        allowed_hosts.add(target_host)
    if parsed.hostname not in allowed_hosts:
        return hosted
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if 'success_return_url' not in query:
        query['success_return_url'] = _chatgpt_success_return_url(cs_id, processor_entity)
    new_query = urlencode(query)
    return parsed._replace(query=new_query).geturl()


def _stripe_poll_form(
    stripe_pk: str,
    *,
    elements_session_id: str = '',
    stripe_js_id: str = '',
    locale: str = 'en',
    stripe_version: str = '',
) -> dict[str, str]:
    eff_stripe_version = str(stripe_version or '').strip() or _svc()._resolve_stripe_version()
    return {
        'elements_session_client[client_betas][0]': 'custom_checkout_server_updates_1',
        'elements_session_client[client_betas][1]': 'custom_checkout_manual_approval_1',
        'elements_session_client[elements_init_source]': 'custom_checkout',
        'elements_session_client[referrer_host]': 'chatgpt.com',
        'elements_session_client[session_id]': elements_session_id or f'elements_session_{uuid.uuid4().hex[:11]}',
        'elements_session_client[stripe_js_id]': stripe_js_id or str(uuid.uuid4()),
        'elements_session_client[locale]': locale or 'en',
        'elements_session_client[is_aggregation_expected]': 'false',
        'elements_options_client[saved_payment_method][enable_save]': 'never',
        'elements_options_client[saved_payment_method][enable_redisplay]': 'never',
        'key': stripe_pk,
        '_stripe_version': eff_stripe_version,
    }


def _stripe_init_form(stripe_pk: str, spec: Any = None, *, stripe_version: str = '') -> dict[str, str]:
    eff_stripe_version = str(stripe_version or '').strip() or _svc()._resolve_stripe_version(spec)
    form = _stripe_poll_form(stripe_pk, stripe_version=eff_stripe_version)
    form['browser_locale'] = spec.browser_locale if spec is not None else 'en'
    form['browser_timezone'] = spec.timezone if spec is not None else 'UTC'
    return form


def _pool_approve_attempt(
    base_headers: dict,
    approve_body: dict,
    base_proxy: str,
    spec: Any,
) -> tuple[str, str, bool]:
    """One approve shot with its own client/SID. Returns (result, detail, has_sentinel)."""
    svc = _svc()
    proxy = _proxy_with_fresh_sid(base_proxy) if base_proxy else base_proxy
    client = http_client.UpiHttpClient(proxy, region=spec.country, accept_language=spec.accept_language, locale=spec.browser_locale)
    try:
        try:
            client.request(
                'POST',
                'https://chatgpt.com/backend-api/sentinel/ping',
                headers=http_client._target_headers(base_headers, '/backend-api/sentinel/ping', 'https://chatgpt.com/'),
                json_body={},
                proxy=proxy,
                timeout=20.0,
            )
        except Exception:
            pass
        ah = svc._attach_approve_sentinel(client, dict(base_headers))
        ah.pop('_upi_sentinel_flow', None)
        ah.pop('_upi_sentinel_error', None)
        has_sentinel = bool(ah.get('OpenAI-Sentinel-Token') or ah.get('openai-sentinel-token'))
        try:
            st, text, _ = client.request(
                'POST',
                'https://chatgpt.com/backend-api/payments/checkout/approve',
                headers=ah,
                json_body=approve_body,
                proxy=proxy,
                timeout=45.0,
            )
            payload = svc._json_or_error(st, text, 'chatgpt approve pool')
            result = svc._first_string(payload, ['result', 'status', 'state'])
            return result, f"result={result or 'empty'}; body={text[:180]}", has_sentinel
        except Exception as exc:
            return '', f'error={type(exc).__name__}: {str(exc)[:180]}', has_sentinel
    finally:
        try:
            client.close()
        except Exception:
            pass


def _resolve_pool_config(spec: Any, options: dict[str, Any] | None = None) -> tuple[int, int]:
    opts = _normalize_options(options)
    rid = str(getattr(spec, 'rail_id', '') or '').strip().upper()

    def _pick_int(opt_key: str, env_base: str) -> int:
        raw = opts.get(opt_key)
        if raw is not None and str(raw).strip() != '':
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                pass
        for key in ((f'{env_base}_{rid}', env_base) if rid else (env_base,)):
            env_val = str(os.environ.get(key) or '').strip()
            if env_val:
                try:
                    return max(0, int(env_val))
                except ValueError:
                    pass
        return 0

    keep = min(_pick_int('pool_keep', 'PAYRAIL_APPROVE_POOL_KEEP'), 50)
    total = min(_pick_int('pool_max', 'PAYRAIL_APPROVE_POOL_MAX'), 2000)
    return keep, total


def _approve_pool(
    headers: dict,
    approve_body: dict,
    approve_proxy: str,
    spec: Any,
    step: Any,
    *,
    options: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Fire concurrent approve shots across fresh proxy SIDs until one is approved."""
    keep, total = _resolve_pool_config(spec, options)
    if keep <= 1 or total <= 0:
        return False, ''
    step('approve pool', 'info', f'concurrency={keep}; max={total}; proxy={_mask_proxy_summary(approve_proxy)}')
    base_headers = http_client._target_headers(
        headers,
        '/backend-api/payments/checkout/approve',
        f'https://chatgpt.com/checkout/{approve_body.get("processor_entity", "")}/{approve_body.get("checkout_session_id", "")}',
    )
    fired = 0
    last_detail = ''
    with ThreadPoolExecutor(max_workers=keep) as executor:
        while fired < total:
            batch = min(keep, total - fired)
            futures = [executor.submit(_pool_approve_attempt, base_headers, approve_body, approve_proxy, spec) for _ in range(batch)]
            fired += batch
            for future in as_completed(futures):
                try:
                    result, detail, has_sentinel = future.result()
                except Exception as exc:
                    result, detail, has_sentinel = '', f'error={type(exc).__name__}: {str(exc)[:120]}', False
                last_detail = detail
                if result == 'approved':
                    step('approve pool', 'ok', f'hit at fired={fired}; sentinel={has_sentinel}; {detail}')
                    return True, detail
                if result == 'blocked':
                    last_detail = f'blocked; {detail}'
            step('approve pool tick', 'info', f'fired={fired}/{total}; last={last_detail[:120]}')
            time.sleep(0.5)
    return False, last_detail


def _poll_upi_redirect_after_approve(
    client: http_client.UpiHttpClient,
    cs_id: str,
    stripe_pk: str,
    steps: list[dict[str, str]],
    provider_proxy: str,
    step: Any,
    spec: Any = None,
    *,
    elements_session_id: str = '',
    stripe_js_id: str = '',
    locale: str = 'en',
    stripe_version: str = '',
) -> str:
    url = _poll_stripe_redirect(
        client,
        cs_id,
        stripe_pk,
        steps,
        provider_proxy,
        max_attempts=APPROVED_REDIRECT_POLL_ATTEMPTS,
        sleep_sec=1.0,
        spec=spec,
        elements_session_id=elements_session_id,
        stripe_js_id=stripe_js_id,
        locale=locale,
        stripe_version=stripe_version,
    )
    if url:
        return url
    step(
        'stripe redirect wait',
        'info',
        f'phase1={APPROVED_REDIRECT_POLL_ATTEMPTS} done; polling up to {MAX_REDIRECT_POLL_ATTEMPTS} more on same cs',
    )
    return _poll_stripe_redirect(
        client,
        cs_id,
        stripe_pk,
        steps,
        provider_proxy,
        max_attempts=MAX_REDIRECT_POLL_ATTEMPTS,
        sleep_sec=1.2,
        spec=spec,
        elements_session_id=elements_session_id,
        stripe_js_id=stripe_js_id,
        locale=locale,
        stripe_version=stripe_version,
    )


def _poll_stripe_redirect(
    client: http_client.UpiHttpClient,
    cs_id: str,
    stripe_pk: str,
    steps: list[dict[str, str]],
    provider_proxy: str,
    *,
    max_attempts: int | None = None,
    sleep_sec: float = 1.2,
    quiet: bool = False,
    spec: Any = None,
    elements_session_id: str = '',
    stripe_js_id: str = '',
    locale: str = 'en',
    stripe_version: str = '',
) -> str:
    try:
        from .poll_fallback import (
            StripePollFailure,
            build_intent_url,
            extract_intent_client_secret,
            extract_intent_id,
            extract_intent_redirect,
            inspect_poll_payload,
        )
    except ImportError:
        from poll_fallback import (
            StripePollFailure,
            build_intent_url,
            extract_intent_client_secret,
            extract_intent_id,
            extract_intent_redirect,
            inspect_poll_payload,
        )

    svc = _svc()
    eff_stripe_version = str(stripe_version or '').strip() or svc._resolve_stripe_version(spec)
    form = _stripe_poll_form(
        stripe_pk,
        elements_session_id=elements_session_id,
        stripe_js_id=stripe_js_id,
        locale=locale,
        stripe_version=eff_stripe_version,
    )
    last_summary = ''
    attempts = int(max_attempts or MAX_REDIRECT_POLL_ATTEMPTS)
    for attempt in range(1, attempts + 1):
        st, text, _ = client.request(
            'GET',
            f'https://api.stripe.com/v1/payment_pages/{cs_id}',
            headers=http_client._stripe_headers(client),
            form=form,
            proxy=provider_proxy,
        )
        payload = svc._json_or_error(st, text, 'stripe payment_pages poll')

        failure = inspect_poll_payload(payload)
        if failure is not None:
            steps.append({'name': 'stripe poll failure', 'status': 'fail', 'detail': f'{failure.reason_code}: {failure.detail[:180]}'})
            raise failure

        url = _extract_redirect_url(payload, spec) or _extract_rail_from_text(text, spec)
        if url:
            return url

        kind, intent_id = extract_intent_id(payload)
        if kind and intent_id:
            try:
                intent_secret = extract_intent_client_secret(payload)
                intent_st, intent_text, _ = client.request(
                    'GET',
                    build_intent_url(kind, intent_id, stripe_pk, intent_secret),
                    headers=http_client._stripe_headers(client),
                    proxy=provider_proxy,
                )
                if intent_st == 200:
                    intent_payload = svc._json_or_error(intent_st, intent_text, f'{kind} lookup')
                    fallback_failure = inspect_poll_payload(intent_payload)
                    if fallback_failure is not None:
                        steps.append({'name': 'stripe intent failure', 'status': 'fail', 'detail': f'{fallback_failure.reason_code}: {fallback_failure.detail[:180]}'})
                        raise fallback_failure
                    intent_url = extract_intent_redirect(intent_payload) or _extract_redirect_url(intent_payload, spec)
                    if intent_url:
                        steps.append({'name': 'stripe intent redirect', 'status': 'ok', 'detail': f'{kind}={intent_id}'})
                        return intent_url
            except StripePollFailure:
                raise
            except Exception as intent_exc:
                steps.append({'name': 'stripe intent lookup', 'status': 'warn', 'detail': str(intent_exc)[:160]})

        last_summary = _payment_page_poll_summary(payload)
        if attempt < attempts:
            if not quiet:
                steps.append({'name': 'stripe redirect retry', 'status': 'info', 'detail': f'attempt {attempt}/{attempts}; redirect not ready ({last_summary})'})
            time.sleep(max(0.4, random.uniform(sleep_sec * 0.7, sleep_sec * 1.6)))
    if quiet:
        return ''
    raise RuntimeError(f'redirect url resolution timeout after {attempts} poll(s): {last_summary}')


def _resolve_external_redirect(
    client: http_client.UpiHttpClient,
    redirect_url: str,
    provider_proxy: str,
    *,
    spec: Any = None,
) -> str:
    current = str(redirect_url or '').strip()
    for _ in range(6):
        if not current:
            break
        if _is_terminal_rail_url(current, spec):
            return current
        st, text, hdrs = client.request(
            'GET',
            current,
            headers=http_client._redirect_nav_headers(client, spec=spec),
            allow_redirects=False,
            proxy=provider_proxy,
        )
        location = hdrs.get('location', '').strip()
        if st in (301, 302, 303, 307, 308) and location:
            next_url = urljoin(current, location)
            if _is_terminal_rail_url(next_url, spec):
                return next_url
            if next_url == current:
                break
            current = next_url
            continue
        try:
            body_json = json.loads(text) if text.strip().startswith('{') else {}
        except json.JSONDecodeError:
            body_json = {}
        found = _extract_terminal_rail_from_text(text, spec)
        if found:
            return found
        if body_json:
            cand = _find_upi_action_url(body_json, spec)
            if cand and _is_terminal_rail_url(cand, spec):
                return cand
        meta_m = HTML_META_REFRESH_RE.search(text or '') or JS_LOCATION_REDIRECT_RE.search(text or '')
        if meta_m:
            next_url = urljoin(current, meta_m.group(1).strip())
            if _is_terminal_rail_url(next_url, spec):
                return next_url
            if next_url != current:
                current = next_url
                continue
        break
    return ''


def _run_upi_india_phase(
    client: http_client.UpiHttpClient,
    *,
    token: str,
    step: Any,
    steps: list[dict[str, str]],
    cs_id: str,
    processor_entity: str,
    stripe_pk: str,
    stripe_init: Any,
    referer: str,
    india_base: str,
    spec: Any,
    options: dict[str, Any] | None = None,
    attestation: str = '',
    account_id: str = '',
    stripe_version: str = '',
    job_id: str = '',
    stripe_client: http_client.UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    svc = _svc()
    opts = _normalize_options(options)
    eff_stripe_version = str(stripe_version or '').strip() or svc._resolve_stripe_version(spec, opts)
    sessionshift_bridge = svc._resolve_sessionshift_bridge(opts)
    provider_proxy = client.base_proxy or proxy_for_region(india_base, spec.country) or india_base
    approve_proxy = proxy_for_region(india_base, spec.country) or provider_proxy
    eff_stripe_client = stripe_client or client
    eff_stripe_proxy = provider_proxy if stripe_proxy is None else stripe_proxy
    headers = http_client._chatgpt_headers(client, token, sessionshift_bridge=sessionshift_bridge)
    if attestation:
        headers['oai-web-deployment-attestation'] = attestation
    if account_id:
        headers['ChatGPT-Account-Id'] = account_id
    step(f'{spec.country} reentry fingerprint', 'ok', f'{spec.country} chrome TLS={client.impersonate}; locale={client.locale}; did={client.device_id[:8]}; proxy={_mask_proxy_summary(provider_proxy)}')
    svc._warmup_india_client(client, token, provider_proxy)
    headers['cookie'] = http_client._merged_cookie_header(client)
    step(f'{spec.country} reentry warmup', 'ok', f'sentinel/ping on new {spec.country} IP')
    http_client._human_pause('med')
    init = stripe_init(eff_stripe_client, eff_stripe_proxy)
    amount = svc._expected_amount(init)
    amount_max = spec.resolve_amount_max()
    svc._ensure_payment_method_offered(init, spec, f'{spec.country} reentry')
    if amount_max is not None and amount > amount_max:
        raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after promotion: amount={amount}')
    step(f'{spec.country} reentry Stripe init', 'ok', f'amount={amount}')
    http_client._human_pause('med')
    email = _jwt_email(token)
    billing_overrides = opts.get('billing') if isinstance(opts.get('billing'), dict) else None
    billing = env_billing_identity(spec.country, env_prefix=spec.billing_env_prefix, overrides=billing_overrides, seed=job_id or None)
    taxes_body = {
        'checkout_session_id': cs_id,
        'checkout_email': email,
        'billing_country': spec.country,
        'billing_name': billing.name,
        'currency': spec.currency,
        'tax_id': None,
        'processor_entity': processor_entity,
        'billing_address': {
            'line1': billing.line1,
            'city': billing.city,
            'state': billing.state,
            'country': spec.country,
            'postal_code': billing.postal,
        },
    }
    _tx_st, _tx_text, _ = client.request(
        'POST',
        'https://chatgpt.com/backend-api/payments/checkout/taxes',
        headers=http_client._target_headers(headers, '/backend-api/payments/checkout/taxes', referer),
        json_body=taxes_body,
        proxy=provider_proxy,
    )
    tax_minor: int | None = None
    if _tx_st < 400 and _tx_text:
        try:
            _tx_json = json.loads(_tx_text)
            tax_minor = svc._extract_minor_units_amount(_tx_json)
        except Exception:
            tax_minor = None
    if amount_max is not None and tax_minor is not None and tax_minor > amount_max:
        raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after taxes: amount={tax_minor}')
    step(f'{spec.rail_id} ChatGPT taxes', 'ok', f'country={spec.country}')
    http_client._human_pause('short')
    tax_form = {
        'eid': 'NA',
        'tax_region[country]': spec.country,
        'tax_region[postal_code]': billing.postal,
        'tax_region[line1]': billing.line1,
        'tax_region[city]': billing.city,
        'tax_region[state]': billing.state,
        'key': stripe_pk,
    }
    _tr_st, _tr_text, _ = eff_stripe_client.request(
        'POST',
        f'https://api.stripe.com/v1/payment_pages/{cs_id}',
        headers=http_client._stripe_headers(eff_stripe_client),
        form=tax_form,
        proxy=eff_stripe_proxy,
    )
    tax_region_config_id = ''
    try:
        _tr_json = json.loads(_tr_text or '{}') if _tr_st == 200 else {}
        if isinstance(_tr_json, dict):
            tax_region_config_id = svc._first_string(_tr_json, ['config_id'])
    except Exception:
        tax_region_config_id = ''
    try:
        snap_payload = {
            'snapshot': {
                'billing_address': {
                    'name': billing.name,
                    'address': {
                        'line1': billing.line1,
                        'line2': '',
                        'city': billing.city,
                        'country': spec.country,
                        'postal_code': billing.postal,
                        'state': billing.state,
                    },
                }
            }
        }
        snap_headers = http_client._target_headers(headers, '/backend-api/payments/checkout/snapshot', referer)
        client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout/snapshot', headers=snap_headers, json_body=snap_payload, proxy=provider_proxy)
        step(f'{spec.rail_id} checkout snapshot', 'ok', 'billing snapshot submitted')
    except Exception as _snap_exc:
        step(f'{spec.rail_id} checkout snapshot', 'warn', str(_snap_exc)[:120])
    step(f'{spec.rail_id} Stripe tax region', 'ok', f'country={spec.country}')
    http_client._human_pause('short')
    init = stripe_init(eff_stripe_client, eff_stripe_proxy)
    init_minor = svc._extract_minor_units_amount(init)
    if init_minor is not None:
        amount = init_minor
    elif tax_minor is not None:
        amount = tax_minor
    else:
        amount = svc._expected_amount(init)
    svc._ensure_payment_method_offered(init, spec, 'tax refresh')
    if amount_max is not None and amount > amount_max:
        raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after tax sync: amount={amount}')
    step(f'{spec.rail_id} tax Stripe init', 'ok', f'amount={amount}')

    stripe_js_id = str(uuid.uuid4())
    elements_session_id = f'elements_session_{uuid.uuid4().hex[:11]}'
    elements_config_id = tax_region_config_id or svc._first_string(init, ['config_id'])
    try:
        es_params: dict[str, str] = {
            'type': 'deferred_intent',
            'deferred_intent[mode]': 'subscription',
            'deferred_intent[amount]': str(amount),
            'deferred_intent[currency]': spec.currency.lower(),
            'deferred_intent[setup_future_usage]': 'off_session',
            'deferred_intent[payment_method_types][0]': 'card',
            'checkout_session_id': cs_id,
            'stripe_js_id': stripe_js_id,
            'key': stripe_pk,
            '_stripe_version': eff_stripe_version,
            'elements_init_source': 'stripe.elements',
            'referrer_host': 'chatgpt.com',
            'locale': (spec.browser_locale or 'en').split('-')[0],
            'browser_timezone': spec.timezone,
        }
        if spec.payment_method_type != 'card':
            es_params['deferred_intent[payment_method_types][1]'] = spec.payment_method_type
        es_qs = urlencode(es_params)
        es_st, es_text, _ = eff_stripe_client.request(
            'GET',
            f'https://api.stripe.com/v1/elements/sessions?{es_qs}',
            headers=http_client._stripe_headers(eff_stripe_client),
            proxy=eff_stripe_proxy,
        )
        if es_st == 200:
            es_data = json.loads(es_text or '{}')
            if isinstance(es_data, dict):
                elements_session_id = svc._first_string(es_data, ['session_id']) or elements_session_id
                elements_config_id = svc._first_string(es_data, ['config_id']) or elements_config_id
                step('elements session', 'ok', f'sid={elements_session_id[:18]}; cfg={elements_config_id[:12]}')
    except Exception:
        pass

    http_client._human_pause('med')
    pm_form = {
        'billing_details[name]': billing.name,
        'billing_details[email]': email,
        'billing_details[address][country]': spec.country,
        'billing_details[address][line1]': billing.line1,
        'billing_details[address][city]': billing.city,
        'billing_details[address][state]': billing.state,
        'billing_details[address][postal_code]': billing.postal,
        'type': spec.payment_method_type,
        'client_attribution_metadata[checkout_session_id]': cs_id,
        'key': stripe_pk,
    }
    st, text, _ = eff_stripe_client.request(
        'POST',
        'https://api.stripe.com/v1/payment_methods',
        headers=http_client._stripe_headers(eff_stripe_client),
        form=pm_form,
        proxy=eff_stripe_proxy,
    )
    pm = svc._json_or_error(st, text, 'stripe payment_methods')
    pm_id = svc._first_string(pm, ['id'])
    if not pm_id.startswith('pm_'):
        raise RuntimeError('stripe payment_methods bad response')
    step('payment method', 'ok', pm_id)
    http_client._human_pause('long')
    sid = uuid.uuid4().hex
    checkout_config_id = tax_region_config_id or svc._first_string(init, ['config_id'])
    return_url_host = svc._resolve_return_url_host(spec, opts)
    confirm_form = {
        'eid': 'NA',
        'payment_method': pm_id,
        'expected_amount': str(amount),
        'expected_payment_method_type': spec.payment_method_type,
        'return_url': _stripe_confirm_return_url(cs_id, processor_entity, init.get('_stripe_hosted_url', ''), rail_id=spec.rail_id, return_url_host=return_url_host),
        'guid': sid,
        'muid': sid,
        'sid': sid,
        'key': stripe_pk,
        'init_checksum': svc._first_string(init, ['init_checksum']),
        'elements_session_client[session_id]': elements_session_id,
        'elements_session_client[stripe_js_id]': stripe_js_id,
        'elements_session_client[locale]': (spec.browser_locale or 'en').split('-')[0],
        'elements_session_client[referrer_host]': 'chatgpt.com',
        'elements_session_client[is_aggregation_expected]': 'false',
        'client_attribution_metadata[client_session_id]': stripe_js_id,
        'client_attribution_metadata[checkout_session_id]': cs_id,
        'client_attribution_metadata[elements_session_id]': elements_session_id,
        'client_attribution_metadata[elements_session_config_id]': elements_config_id,
        'client_attribution_metadata[merchant_integration_source]': 'checkout',
        'client_attribution_metadata[merchant_integration_version]': 'custom_checkout',
        'client_attribution_metadata[payment_method_selection_flow]': 'automatic',
        'client_attribution_metadata[checkout_config_id]': checkout_config_id,
        'link_brand': 'link',
    }
    try:
        try:
            from .gopay_runtime import apply_runtime_fingerprint
        except ImportError:
            from gopay_runtime import apply_runtime_fingerprint
        apply_runtime_fingerprint(confirm_form, rail_id=spec.rail_id, overrides=opts)
    except ImportError:
        confirm_form['_stripe_version'] = eff_stripe_version
        confirm_form['version'] = svc._resolve_stripe_runtime_version(spec, opts)
    st, text, _ = eff_stripe_client.request(
        'POST',
        f'https://api.stripe.com/v1/payment_pages/{cs_id}/confirm',
        headers=http_client._stripe_headers(eff_stripe_client),
        form=confirm_form,
        proxy=eff_stripe_proxy,
    )
    if st == 400 and 'terms of service' in (text or '').lower() and 'consent[terms_of_service]' not in confirm_form:
        step('stripe confirm tos', 'info', 'retrying confirm with consent[terms_of_service]=accepted')
        confirm_form['consent[terms_of_service]'] = 'accepted'
        st, text, _ = eff_stripe_client.request(
            'POST',
            f'https://api.stripe.com/v1/payment_pages/{cs_id}/confirm',
            headers=http_client._stripe_headers(eff_stripe_client),
            form=confirm_form,
            proxy=eff_stripe_proxy,
        )
    confirm = svc._json_or_error(st, text, 'stripe confirm')
    confirm_minor = svc._extract_minor_units_amount(confirm)
    if confirm_minor is not None:
        if amount_max is not None and confirm_minor > amount_max:
            raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after confirm: amount={confirm_minor}')
        amount = confirm_minor
    step('stripe confirm', 'ok', 'completed')
    http_client._human_pause('long')
    stripe_redirect = _extract_redirect_url(confirm, spec) or _extract_rail_from_text(text, spec)
    if not stripe_redirect and _confirm_requires_approval(confirm):
        approve_body = {'checkout_session_id': cs_id, 'processor_entity': processor_entity}
        approve_headers = http_client._target_headers(headers, '/backend-api/payments/checkout/approve', referer)
        approved = False
        last_approve_detail = ''

        pool_hit, pool_detail = _approve_pool(headers, approve_body, approve_proxy, spec, step, options=opts)
        last_approve_detail = pool_detail
        poll_ctx = {
            'elements_session_id': elements_session_id,
            'stripe_js_id': stripe_js_id,
            'locale': (spec.browser_locale or 'en').split('-')[0],
            'stripe_version': eff_stripe_version,
        }
        if pool_hit:
            polled = _poll_upi_redirect_after_approve(eff_stripe_client, cs_id, stripe_pk, steps, eff_stripe_proxy, step, spec=spec, **poll_ctx)
            if polled:
                stripe_redirect = polled
                approved = True
                step('approve pool redirect', 'ok', f'{spec.rail_id} redirect materialized')
            else:
                step('approve pool redirect', 'warn', 'approved but redirect not ready; falling back to sequential retry')

        max_approve = svc._resolve_positive_int(opts.get('setup_retry'), MAX_APPROVE_ATTEMPTS, minimum=1, maximum=20)
        if not approved:
            for i in range(1, max_approve + 1):
                current_approve_proxy = approve_proxy if i == 1 else _proxy_with_fresh_sid(approve_proxy)
                http_client._human_pause('short' if i == 1 else 'med')
                client.request(
                    'POST',
                    'https://chatgpt.com/backend-api/sentinel/ping',
                    headers=http_client._target_headers(headers, '/backend-api/sentinel/ping', 'https://chatgpt.com/'),
                    json_body={},
                    proxy=current_approve_proxy,
                )
                http_client._human_pause('short')
                current_approve_headers = svc._attach_approve_sentinel(client, approve_headers)
                sentinel_flow = str(current_approve_headers.pop('_upi_sentinel_flow', '') or '')
                sentinel_err = str(current_approve_headers.pop('_upi_sentinel_error', '') or '')
                has_sentinel = bool(current_approve_headers.get('OpenAI-Sentinel-Token') or current_approve_headers.get('openai-sentinel-token'))
                step(
                    'approve sentinel',
                    'ok' if has_sentinel else 'warn',
                    f"attached flow={sentinel_flow}; len={len((current_approve_headers.get('OpenAI-Sentinel-Token') or current_approve_headers.get('openai-sentinel-token') or ''))}"
                    if has_sentinel
                    else f"missing sentinel; err={sentinel_err or 'empty token'}",
                )
                if i > 1:
                    step('approve retry', 'info', f'attempt {i}/{max_approve}; fresh sid + sentinel')
                st, text, _ = client.request(
                    'POST',
                    'https://chatgpt.com/backend-api/payments/checkout/approve',
                    headers=current_approve_headers,
                    json_body=approve_body,
                    proxy=current_approve_proxy,
                )
                payload = svc._json_or_error(st, text, 'chatgpt approve')
                result = svc._first_string(payload, ['result', 'status', 'state'])
                last_approve_detail = f"result={result or 'empty'}; body={text[:240]}"
                if result == 'approved':
                    step('approve', 'ok', f'attempt {i}/{max_approve}')
                    polled = _poll_upi_redirect_after_approve(eff_stripe_client, cs_id, stripe_pk, steps, eff_stripe_proxy, step, spec=spec, **poll_ctx)
                    if polled:
                        stripe_redirect = polled
                        approved = True
                        break
                    raise RuntimeError('approved but redirect not ready after polling; rebuilding checkout from start')
                step('approve response', 'warn' if result == 'blocked' else 'info', last_approve_detail)
                if result == 'blocked':
                    raise RuntimeError('chatgpt approve blocked by risk control: result=blocked')
                quick_url = _poll_stripe_redirect(
                    eff_stripe_client,
                    cs_id,
                    stripe_pk,
                    steps,
                    eff_stripe_proxy,
                    max_attempts=2,
                    sleep_sec=0.8,
                    quiet=True,
                    spec=spec,
                    **poll_ctx,
                )
                if quick_url:
                    stripe_redirect = quick_url
                    approved = True
                    step('approve poll shortcut', 'ok', 'redirect ready before approve succeeded')
                    break
                time.sleep(1.0)
            if not approved:
                raise RuntimeError(f'chatgpt approve failed after retries: {last_approve_detail}')
    if not stripe_redirect:
        stripe_redirect = _poll_stripe_redirect(
            eff_stripe_client,
            cs_id,
            stripe_pk,
            steps,
            eff_stripe_proxy,
            spec=spec,
            elements_session_id=elements_session_id,
            stripe_js_id=stripe_js_id,
            locale=(spec.browser_locale or 'en').split('-')[0],
            stripe_version=eff_stripe_version,
        )
    long_url = _resolve_external_redirect(eff_stripe_client, stripe_redirect, eff_stripe_proxy, spec=spec) or stripe_redirect
    step('provider redirect', 'ok', long_url)
    qr_fields: dict[str, Any] = {}
    try:
        try:
            from .qr_payload import enrich_qr_payload
        except ImportError:
            from qr_payload import enrich_qr_payload
        qr_fields = enrich_qr_payload(
            eff_stripe_client,
            long_url,
            eff_stripe_proxy,
            stripe_headers=http_client._stripe_headers(eff_stripe_client),
            nav_headers=http_client._redirect_nav_headers(eff_stripe_client, spec=spec),
        )
    except Exception:
        qr_fields = {}
    result = {
        'success': True,
        'ok': True,
        'long_url': long_url,
        'cs_id': cs_id,
        'billing_country': spec.country,
        'currency': spec.currency,
        'payment_method_id': pm_id,
        'amount': amount,
        'rail_id': spec.rail_id,
        **qr_fields,
    }
    return apply_extract_aliases(result, spec.rail_id, spec=spec)
