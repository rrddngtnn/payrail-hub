"""OAICS-A (Stripe Elements deferred intent) and OAICS-B (custom payment method) flows."""
from __future__ import annotations

import os
import re
import uuid
from typing import Any
from urllib.parse import urlencode

try:  # package import
    from . import http_client, stripe_pages_flow
    from .identity import BillingIdentity, env_billing_identity
    from .response_alias import apply_extract_aliases
    from .session_auth import _jwt_email
except ImportError:  # flat import
    import http_client
    import stripe_pages_flow
    from identity import BillingIdentity, env_billing_identity
    from response_alias import apply_extract_aliases
    from session_auth import _jwt_email


def _svc():
    try:
        from . import upi_link_service as svc
    except ImportError:
        import upi_link_service as svc
    return svc


def _import_oaics_runtime():
    try:
        from .gopay_runtime import expected_amount_minor, extract_redirect_candidate
    except ImportError:
        from gopay_runtime import expected_amount_minor, extract_redirect_candidate
    return expected_amount_minor, extract_redirect_candidate


def _oaics_headers(
    client: http_client.UpiHttpClient,
    token: str,
    path: str,
    referer: str,
    *,
    attestation: str = '',
    account_id: str = '',
    with_sentinel: bool = True,
    sessionshift_bridge: str = '',
) -> dict[str, str]:
    hdrs = http_client._target_headers(
        http_client._chatgpt_headers(client, token, sessionshift_bridge=sessionshift_bridge),
        path,
        referer,
    )
    if with_sentinel:
        hdrs.update(_svc()._sentinel_checkout_headers(client, page_url=referer))
    if attestation:
        hdrs['oai-web-deployment-attestation'] = attestation
    if account_id:
        hdrs['ChatGPT-Account-Id'] = account_id
    return hdrs


def _oaics_amount_minor(payload: dict[str, Any] | None) -> int | None:
    if not isinstance(payload, dict):
        return None
    minor = _svc()._extract_minor_units_amount(payload)
    if minor is not None:
        return minor
    expected_amount_minor, _ = _import_oaics_runtime()
    amt = expected_amount_minor(payload)
    if amt is not None:
        return amt
    for key in ('amount_due', 'amount', 'total_amount', 'expected_amount'):
        if payload.get(key) is not None:
            try:
                return int(payload[key])
            except (TypeError, ValueError):
                pass
    line_items = payload.get('line_items')
    if isinstance(line_items, list) and line_items:
        total = 0
        found = False
        for item in line_items:
            if isinstance(item, dict) and item.get('amount') is not None:
                try:
                    total += int(item['amount'])
                    found = True
                except (TypeError, ValueError):
                    pass
        if found:
            return total
    return None


def _usable_custom_methods(state: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(state, dict):
        return []
    raw = state.get('custom_payment_methods')
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, dict) and str(m.get('id') or '').strip()]


def _explicit_custom_method_override(spec: Any, opts: dict[str, Any]) -> str:
    opt_val = str(opts.get('custom_method_id') or '').strip()
    if opt_val:
        return opt_val
    rid = str(getattr(spec, 'rail_id', '') or '').strip().upper()
    for key in ((f'PAYRAIL_CUSTOM_METHOD_ID_{rid}', 'PAYRAIL_CUSTOM_METHOD_ID') if rid else ('PAYRAIL_CUSTOM_METHOD_ID',)):
        env_val = str(os.environ.get(key) or '').strip()
        if env_val:
            return env_val
    return str(getattr(spec, 'custom_method_id', '') or '').strip()


def _match_custom_method(methods: list[dict[str, Any]], pm_type: str, explicit_id: str = '') -> str:
    if explicit_id:
        for m in methods:
            if str(m.get('id') or '').strip() == explicit_id:
                return explicit_id
    needle = re.sub(r'[^a-z0-9]', '', str(pm_type or '').lower())
    if not needle:
        return ''
    for m in methods:
        for field in ('id', 'type', 'payment_method_type', 'name', 'display_name', 'label', 'code'):
            val = re.sub(r'[^a-z0-9]', '', str(m.get(field) or '').lower())
            if val and (needle == val or needle in val or val in needle):
                return str(m['id']).strip()
    return ''


def _resolve_oaics_cpmt_id(spec: Any, opts: dict[str, Any], state: dict[str, Any] | None) -> str:
    explicit = _explicit_custom_method_override(spec, opts)
    if explicit:
        return explicit
    methods = _usable_custom_methods(state)
    matched = _match_custom_method(methods, spec.payment_method_type)
    if matched:
        return matched
    if methods:
        return str(methods[0]['id']).strip()
    return spec.resolve_custom_method_id('')


def _fetch_oaics_state(
    client: http_client.UpiHttpClient,
    token: str,
    cs_id: str,
    processor_entity: str,
    proxy: str,
    *,
    attestation: str = '',
    account_id: str = '',
    sessionshift_bridge: str = '',
) -> dict[str, Any]:
    path = f'/backend-api/payments/checkout/{processor_entity}/{cs_id}'
    referer = f'https://chatgpt.com/checkout/{processor_entity}/{cs_id}'
    hdrs = _oaics_headers(
        client, token, path, referer,
        attestation=attestation, account_id=account_id, sessionshift_bridge=sessionshift_bridge,
    )
    st, text, _ = client.request('GET', f'https://chatgpt.com{path}', headers=hdrs, proxy=proxy)
    return _svc()._json_or_error(st, text, 'oaics state')


def _oaics_submit_taxes(
    client: http_client.UpiHttpClient,
    token: str,
    cs_id: str,
    processor_entity: str,
    referer: str,
    proxy: str,
    *,
    spec: Any,
    billing: BillingIdentity,
    email: str,
    attestation: str = '',
    account_id: str = '',
    sessionshift_bridge: str = '',
) -> dict[str, Any]:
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
    hdrs = _oaics_headers(
        client, token, '/backend-api/payments/checkout/taxes', referer,
        attestation=attestation, account_id=account_id, sessionshift_bridge=sessionshift_bridge,
    )
    st, text, _ = client.request(
        'POST', 'https://chatgpt.com/backend-api/payments/checkout/taxes',
        headers=hdrs, json_body=taxes_body, proxy=proxy,
    )
    return _svc()._json_or_error(st, text, 'oaics-a taxes')


def _oaics_elements_session(
    client: http_client.UpiHttpClient,
    pk: str,
    customer_secret: str,
    amount: int,
    stripe_js_id: str,
    proxy: str,
    *,
    spec: Any,
    stripe_version: str = '',
    options: dict[str, Any] | None = None,
) -> tuple[str, str]:
    svc = _svc()
    eff_stripe_version = str(stripe_version or '').strip() or svc._resolve_stripe_version(spec, options)
    es_params: dict[str, str] = {
        'type': 'deferred_intent',
        'deferred_intent[mode]': 'subscription',
        'deferred_intent[amount]': str(amount),
        'deferred_intent[currency]': spec.currency.lower(),
        'deferred_intent[setup_future_usage]': 'off_session',
        'customer_session_client_secret': customer_secret,
        'stripe_js_id': stripe_js_id,
        'key': pk,
        '_stripe_version': eff_stripe_version,
        'elements_init_source': 'stripe.elements',
        'referrer_host': 'chatgpt.com',
        'locale': (spec.browser_locale or 'en').split('-')[0],
        'browser_timezone': spec.timezone,
        'deferred_intent[payment_method_types][0]': 'card',
    }
    if spec.payment_method_type != 'card':
        es_params['deferred_intent[payment_method_types][1]'] = spec.payment_method_type
    st, text, _ = client.request(
        'GET', f'https://api.stripe.com/v1/elements/sessions?{urlencode(es_params)}',
        headers=http_client._stripe_headers(client), proxy=proxy,
    )
    es_data = svc._json_or_error(st, text, 'oaics-a elements/sessions')
    sid = svc._first_string(es_data, ['session_id']) or f'elements_session_{uuid.uuid4().hex[:11]}'
    cfg = svc._first_string(es_data, ['config_id'])
    return sid, cfg


def _oaics_confirmation_token(
    client: http_client.UpiHttpClient,
    pk: str,
    billing: BillingIdentity,
    email: str,
    return_url: str,
    stripe_js_id: str,
    elements_session_id: str,
    elements_config_id: str,
    proxy: str,
    *,
    spec: Any,
    stripe_version: str = '',
    options: dict[str, Any] | None = None,
) -> str:
    svc = _svc()
    hdrs = http_client._stripe_headers(client)
    hdrs['authorization'] = f'Bearer {pk}'
    hdrs['accept'] = 'application/json'
    eff_stripe_version = str(stripe_version or '').strip() or svc._resolve_stripe_version(spec, options)
    form: dict[str, str] = {
        'payment_method_data[type]': spec.payment_method_type,
        'payment_method_data[billing_details][name]': billing.name,
        'payment_method_data[billing_details][email]': email,
        'payment_method_data[billing_details][address][country]': spec.country,
        'payment_method_data[billing_details][address][line1]': billing.line1,
        'payment_method_data[billing_details][address][city]': billing.city,
        'payment_method_data[billing_details][address][state]': billing.state,
        'payment_method_data[billing_details][address][postal_code]': billing.postal,
        'setup_future_usage': 'off_session',
        'return_url': return_url,
        'mandate_data[customer_acceptance][type]': 'online',
        'mandate_data[customer_acceptance][online][infer_from_client]': 'true',
        '_stripe_version': eff_stripe_version,
        'client_attribution_metadata[client_session_id]': stripe_js_id,
        'client_attribution_metadata[elements_session_id]': elements_session_id,
        'client_attribution_metadata[merchant_integration_source]': 'elements',
        'client_attribution_metadata[merchant_integration_subtype]': 'payment_element',
        'client_attribution_metadata[payment_method_selection_flow]': 'merchant_specified',
    }
    if billing.phone:
        form['payment_method_data[billing_details][phone]'] = billing.phone
    if getattr(billing, 'tax_id', ''):
        form['payment_method_data[billing_details][tax_id]'] = billing.tax_id
    if elements_config_id:
        form['client_attribution_metadata[elements_session_config_id]'] = elements_config_id
    st, text, _ = client.request(
        'POST', 'https://api.stripe.com/v1/confirmation_tokens',
        headers=hdrs, form=form, proxy=proxy,
    )
    ct_data = svc._json_or_error(st, text, 'oaics-a confirmation_tokens')
    ctoken_id = svc._first_string(ct_data, ['id'])
    if not ctoken_id:
        raise RuntimeError(f'oaics-a confirmation_tokens missing id: {text[:200]}')
    return ctoken_id


def _oaics_confirm_checkout(
    client: http_client.UpiHttpClient,
    token: str,
    cs_id: str,
    processor_entity: str,
    ctoken_id: str,
    return_url: str,
    amount: int,
    referer: str,
    proxy: str,
    *,
    spec: Any,
    attestation: str = '',
    account_id: str = '',
    sessionshift_bridge: str = '',
) -> tuple[dict[str, Any], str]:
    hdrs = _oaics_headers(
        client, token, '/backend-api/payments/checkout/confirm', referer,
        attestation=attestation, account_id=account_id, sessionshift_bridge=sessionshift_bridge,
    )
    body = {
        'checkout_session_id': cs_id,
        'confirm_token': ctoken_id,
        'selected_payment_method_type': spec.payment_method_type,
    }
    st, text, _ = client.request(
        'POST', 'https://chatgpt.com/backend-api/payments/checkout/confirm',
        headers=hdrs, json_body=body, proxy=proxy,
    )
    return _svc()._json_or_error(st, text, 'oaics-a checkout/confirm'), text


def _oaics_confirm_stripe_intent(
    client: http_client.UpiHttpClient,
    intent_id: str,
    client_secret: str,
    ctoken_id: str,
    return_url: str,
    stripe_pk: str,
    stripe_js_id: str,
    stripe_version: str,
    proxy: str,
    *,
    spec: Any,
    intent_type: str = '',
    intent_out: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Confirm the deferred intent Stripe created during checkout/confirm."""
    try:
        from .poll_fallback import extract_intent_redirect
    except ImportError:
        from poll_fallback import extract_intent_redirect
    is_setup = str(intent_type).strip().lower() == 'setup_intent' or intent_id.startswith('seti_')
    kind = 'setup_intents' if is_setup else 'payment_intents'
    hdrs = http_client._stripe_headers(client)
    hdrs['accept'] = 'application/json'
    form = {
        'client_secret': client_secret,
        'confirmation_token': ctoken_id,
        'return_url': return_url,
        'key': stripe_pk,
        '_stripe_version': stripe_version,
        'client_attribution_metadata[client_session_id]': stripe_js_id,
        'client_attribution_metadata[merchant_integration_source]': 'l1',
    }
    st, text, _ = client.request(
        'POST', f'https://api.stripe.com/v1/{kind}/{intent_id}/confirm',
        headers=hdrs, form=form, proxy=proxy,
    )
    data = _svc()._json_or_error(st, text, 'oaics-a stripe intent confirm')
    if isinstance(intent_out, dict) and isinstance(data, dict):
        intent_out.update(data)
    return extract_intent_redirect(data) or '', intent_id


def _run_oaics_elements_path(
    client: http_client.UpiHttpClient,
    token: str,
    cs_id: str,
    processor_entity: str,
    stripe_pk: str,
    checkout_proxy: str,
    state: dict[str, Any],
    step: Any,
    steps: list[dict[str, str]],
    *,
    spec: Any,
    opts: dict[str, Any],
    attestation: str = '',
    account_id: str = '',
    stripe_version: str = '',
    job_id: str = '',
    sessionshift_bridge: str = '',
    checkout_amount: int | None = None,
    stripe_client: http_client.UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    svc = _svc()
    _, extract_redirect_candidate = _import_oaics_runtime()
    eff_stripe_version = str(stripe_version or '').strip() or svc._resolve_stripe_version(spec, opts)
    eff_bridge = str(sessionshift_bridge or '').strip() or svc._resolve_sessionshift_bridge(opts)
    stripe_client = stripe_client or client
    stripe_proxy = checkout_proxy if stripe_proxy is None else stripe_proxy
    customer_secret = svc._first_string(state, ['customer_session_client_secret'])
    pk = svc._first_string(state, ['publishable_key']) or stripe_pk
    if not customer_secret:
        raise RuntimeError('oaics-a state missing customer_session_client_secret')
    if not pk:
        raise RuntimeError('oaics-a state missing publishable_key')

    state_amount = _oaics_amount_minor(state)
    if state_amount is None:
        state_amount = checkout_amount
    if opts.get('expected_amount') is not None and str(opts.get('expected_amount')).strip() != '':
        amount = int(opts['expected_amount'])
    else:
        amount = state_amount if state_amount is not None else 0
    amount_max = spec.resolve_amount_max()
    if amount_max is not None and state_amount is not None and state_amount > amount_max:
        raise RuntimeError(f'{spec.rail_id} oaics-a amount policy failed: amount={state_amount}')

    referer = f'https://chatgpt.com/checkout/{processor_entity}/{cs_id}'
    email = _jwt_email(token)
    billing_overrides = opts.get('billing') if isinstance(opts.get('billing'), dict) else None
    billing = env_billing_identity(spec.country, env_prefix=spec.billing_env_prefix, overrides=billing_overrides, seed=job_id or None)

    taxes_data = _oaics_submit_taxes(
        client, token, cs_id, processor_entity, referer, checkout_proxy,
        spec=spec, billing=billing, email=email, attestation=attestation, account_id=account_id,
        sessionshift_bridge=eff_bridge,
    )
    tax_amount = _oaics_amount_minor(taxes_data)
    if tax_amount is not None:
        amount = tax_amount
        if amount_max is not None and amount > amount_max:
            raise RuntimeError(f'{spec.rail_id} oaics-a amount policy failed after taxes: amount={amount}')
    step('oaics-a taxes', 'ok', f'country={spec.country}; amount={amount}')

    stripe_js_id = str(uuid.uuid4())
    elements_session_id, elements_config_id = _oaics_elements_session(
        stripe_client, pk, customer_secret, amount, stripe_js_id, stripe_proxy,
        spec=spec, stripe_version=eff_stripe_version, options=opts,
    )
    step('oaics-a elements session', 'ok', f'sid={elements_session_id[:18]}; cfg={elements_config_id[:12]}')

    return_url_host = svc._resolve_return_url_host(spec, opts)
    base_return_url = svc._first_string(state, ['return_url', 'success_url']) or stripe_pages_flow._chatgpt_success_return_url(cs_id, processor_entity)
    return_url = (
        stripe_pages_flow._stripe_confirm_return_url(cs_id, processor_entity, base_return_url, rail_id=spec.rail_id, return_url_host=return_url_host)
        if base_return_url.startswith('https://checkout.stripe.com')
        else base_return_url
    )

    ctoken_id = _oaics_confirmation_token(
        stripe_client, pk, billing, email, return_url, stripe_js_id, elements_session_id, elements_config_id, stripe_proxy,
        spec=spec, stripe_version=eff_stripe_version, options=opts,
    )
    step('oaics-a confirmation token', 'ok', ctoken_id)

    confirmed, confirm_text = _oaics_confirm_checkout(
        client, token, cs_id, processor_entity, ctoken_id, return_url, amount, referer, checkout_proxy,
        spec=spec, attestation=attestation, account_id=account_id, sessionshift_bridge=eff_bridge,
    )
    confirm_due = _oaics_amount_minor(confirmed)
    if amount_max is not None and confirm_due is not None and confirm_due > amount_max:
        raise RuntimeError(f'{spec.rail_id} oaics-a amount policy failed after confirm: amount={confirm_due}')
    raw_redirect = (
        stripe_pages_flow._extract_redirect_url(confirmed, spec)
        or extract_redirect_candidate(confirmed, spec)
        or stripe_pages_flow._extract_rail_from_text(confirm_text, spec)
    )
    intent_payload: dict[str, Any] = {}
    if not raw_redirect:
        csecret = svc._first_string(confirmed, ['client_secret'])
        if csecret and '_secret_' in csecret:
            intent_id = csecret.split('_secret_', 1)[0]
            raw_redirect, _ = _oaics_confirm_stripe_intent(
                stripe_client, intent_id, csecret, ctoken_id,
                svc._first_string(confirmed, ['confirm_return_url']) or return_url,
                pk, stripe_js_id, eff_stripe_version, stripe_proxy,
                spec=spec, intent_type=str(confirmed.get('type') or ''),
                intent_out=intent_payload,
            )
            step('oaics-a stripe intent confirm', 'ok', f'{intent_id}; redirect={bool(raw_redirect)}')
    if not raw_redirect:
        raise RuntimeError(f'oaics-a checkout/confirm returned no redirect: {confirm_text[:240]}')
    long_url = stripe_pages_flow._resolve_external_redirect(stripe_client, raw_redirect, stripe_proxy, spec=spec) or raw_redirect
    step('provider redirect', 'ok', long_url)
    qr_fields: dict[str, Any] = {}
    try:
        try:
            from .qr_payload import enrich_qr_payload
        except ImportError:
            from qr_payload import enrich_qr_payload
        qr_fields = enrich_qr_payload(
            stripe_client, long_url, stripe_proxy,
            intent_payload=intent_payload or None,
            stripe_headers=http_client._stripe_headers(stripe_client),
            nav_headers=http_client._redirect_nav_headers(stripe_client, spec=spec),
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
        'confirmation_token': ctoken_id,
        'amount': confirm_due if confirm_due is not None else amount,
        'rail_id': spec.rail_id,
        'steps': steps,
        **qr_fields,
    }
    return apply_extract_aliases(result, spec.rail_id, spec=spec)


def _run_oaics_custom_method_path(
    client: http_client.UpiHttpClient,
    token: str,
    cs_id: str,
    processor_entity: str,
    checkout_proxy: str,
    state: dict[str, Any] | None,
    step: Any,
    steps: list[dict[str, str]],
    *,
    spec: Any,
    opts: dict[str, Any],
    attestation: str = '',
    account_id: str = '',
    sessionshift_bridge: str = '',
    checkout_amount: int | None = None,
    checkout_minor: int | None = None,
    stripe_client: http_client.UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    svc = _svc()
    _, extract_redirect_candidate = _import_oaics_runtime()
    eff_bridge = str(sessionshift_bridge or '').strip() or svc._resolve_sessionshift_bridge(opts)
    eff_stripe_client = stripe_client or client
    eff_stripe_proxy = checkout_proxy if stripe_proxy is None else stripe_proxy
    custom_method_id = _resolve_oaics_cpmt_id(spec, opts, state)
    if not custom_method_id:
        raise RuntimeError(f'{spec.rail_id} oaics-b missing custom_payment_method_type_id')
    state_minor = svc._extract_minor_units_amount(state)
    state_amt = _oaics_amount_minor(state)
    if state_amt is None:
        state_amt = checkout_amount
    authoritative_minor = state_minor if state_minor is not None else checkout_minor
    amount_max = spec.resolve_amount_max()
    policy_check_amt = authoritative_minor if authoritative_minor is not None else state_amt
    if amount_max is not None and policy_check_amt is not None and policy_check_amt > amount_max:
        raise RuntimeError(f'{spec.rail_id} oaics-b amount policy failed: amount={policy_check_amt}')
    if opts.get('expected_amount') is not None and str(opts.get('expected_amount')).strip() != '':
        expected_oaics_amount = int(opts['expected_amount'])
    elif authoritative_minor is not None:
        expected_oaics_amount = authoritative_minor
    elif spec.resolve_promo_campaign():
        expected_oaics_amount = 0
    else:
        expected_oaics_amount = state_amt if state_amt is not None else 0
    referer = f'https://chatgpt.com/checkout/{processor_entity}/{cs_id}'
    try:
        email = _jwt_email(token)
        billing_overrides = opts.get('billing') if isinstance(opts.get('billing'), dict) else None
        billing = env_billing_identity(spec.country, env_prefix=spec.billing_env_prefix, overrides=billing_overrides)
        _oaics_submit_taxes(
            client, token, cs_id, processor_entity, referer, checkout_proxy,
            spec=spec, billing=billing, email=email, attestation=attestation, account_id=account_id,
            sessionshift_bridge=eff_bridge,
        )
    except Exception:
        pass
    confirm_headers = _oaics_headers(
        client, token, '/backend-api/payments/checkout/confirm', referer,
        attestation=attestation, account_id=account_id, sessionshift_bridge=eff_bridge,
    )
    confirm_body: dict[str, Any] = {
        'checkout_session_id': cs_id,
        'selected_payment_method_type': custom_method_id,
    }
    # checkout amount == 0 (fully discounted promo) has no Stripe setup/payment
    # intents, so the processor rejects confirmations that lack a confirmation
    # token. Mint one when possible; otherwise confirm without it.
    if (authoritative_minor or 0) <= 0:
        zero_due_ctoken = _oaics_zero_due_confirmation_token(
            eff_stripe_client, token, state, cs_id, processor_entity, referer,
            proxy=eff_stripe_proxy, spec=spec, opts=opts,
        )
        if zero_due_ctoken:
            confirm_body['confirm_token'] = zero_due_ctoken
    cst, ctext, _ = client.request(
        'POST',
        'https://chatgpt.com/backend-api/payments/checkout/confirm',
        headers=confirm_headers,
        json_body=confirm_body,
        proxy=checkout_proxy,
    )
    confirmed = svc._json_or_error(cst, ctext, 'oaics-b checkout/confirm')
    cstatus = str(confirmed.get('status') or '').strip().lower()
    if cstatus == 'blocked':
        raise RuntimeError('oaics-b checkout/confirm blocked by risk control: result=blocked')
    if cstatus and cstatus != 'success':
        raise RuntimeError(f'oaics-b checkout/confirm failed: status={cstatus}; {ctext[:240]}')
    step('oaics-b confirm', 'ok', f'cpmt={custom_method_id}')
    start_body = {
        'checkout_session_id': cs_id,
        'custom_payment_method_type_id': custom_method_id,
    }
    start_headers = _oaics_headers(
        client, token, '/backend-api/payments/checkout/custom_payment_method/start', referer,
        attestation=attestation, account_id=account_id, with_sentinel=False, sessionshift_bridge=eff_bridge,
    )
    st, text, _ = client.request(
        'POST',
        'https://chatgpt.com/backend-api/payments/checkout/custom_payment_method/start',
        headers=start_headers,
        json_body=start_body,
        proxy=checkout_proxy,
    )
    started = svc._json_or_error(st, text, 'oaics-b custom_payment_method/start')
    oaics_due = _oaics_amount_minor(started)
    if amount_max is not None and oaics_due is not None and oaics_due > amount_max:
        raise RuntimeError(f'{spec.rail_id} oaics-b amount policy failed: amount={oaics_due}')
    raw_redirect = (
        stripe_pages_flow._extract_redirect_url(started, spec)
        or extract_redirect_candidate(started, spec)
        or svc._first_string(started.get('next_action') if isinstance(started.get('next_action'), dict) else {}, ['url'])
    )
    if not raw_redirect:
        raise RuntimeError(f'oaics-b custom_payment_method/start returned no redirect: {text[:240]}')
    long_url = stripe_pages_flow._resolve_external_redirect(eff_stripe_client, raw_redirect, eff_stripe_proxy, spec=spec) or raw_redirect
    step('provider redirect', 'ok', long_url)
    result = {
        'success': True,
        'ok': True,
        'long_url': long_url,
        'cs_id': cs_id,
        'billing_country': spec.country,
        'currency': spec.currency,
        'amount': oaics_due if oaics_due is not None else expected_oaics_amount,
        'rail_id': spec.rail_id,
        'steps': steps,
    }
    return apply_extract_aliases(result, spec.rail_id, spec=spec)


def _oaics_zero_due_confirmation_token(
    stripe_client: http_client.UpiHttpClient,
    token: str,
    state: dict[str, Any] | None,
    cs_id: str,
    processor_entity: str,
    referer: str,
    *,
    proxy: str,
    spec: Any,
    opts: dict[str, Any],
) -> str:
    """Mint a Stripe confirmation token for zero-amount (promo) checkouts.

    Returns '' when the customer session or publishable key is unavailable,
    in which case the caller proceeds without a token.
    """
    svc = _svc()
    if not isinstance(state, dict):
        return ''
    pk = str(
        state.get('publishable_key')
        or state.get('stripe_publishable_key')
        or ''
    ).strip()
    customer_secret = svc._first_string(state, ['customer_session_client_secret'])
    if not pk or not customer_secret:
        return ''
    stripe_js_id = str(uuid.uuid4())
    try:
        billing = env_billing_identity(spec.country, env_prefix=spec.billing_env_prefix)
        email = _jwt_email(token)
    except Exception:
        billing, email = {}, ''
    base_return_url = (
        svc._first_string(state, ['return_url', 'success_url'])
        or stripe_pages_flow._chatgpt_success_return_url(cs_id, processor_entity)
    )
    return_url_host = svc._resolve_return_url_host(spec, opts)
    return_url = (
        stripe_pages_flow._stripe_confirm_return_url(
            cs_id, processor_entity, base_return_url,
            rail_id=spec.rail_id, return_url_host=return_url_host,
        )
        if base_return_url.startswith('https://checkout.stripe.com')
        else base_return_url
    )
    try:
        elements_session_id, elements_config_id = _oaics_elements_session(
            stripe_client, pk, customer_secret, 0, stripe_js_id, proxy,
            spec=spec,
            stripe_version=str(opts.get('stripe_version') or ''),
            options=opts,
        )
        return _oaics_confirmation_token(
            stripe_client, pk, billing, email, return_url, stripe_js_id,
            elements_session_id, elements_config_id, proxy,
            spec=spec,
            stripe_version=str(opts.get('stripe_version') or ''),
            options=opts,
        )
    except Exception:
        return ''


def _run_oaics_flow(
    client: http_client.UpiHttpClient,
    token: str,
    cs_id: str,
    processor_entity: str,
    stripe_pk: str,
    checkout_proxy: str,
    step: Any,
    steps: list[dict[str, str]],
    *,
    spec: Any,
    opts: dict[str, Any],
    attestation: str = '',
    account_id: str = '',
    stripe_version: str = '',
    job_id: str = '',
    sessionshift_bridge: str = '',
    checkout_amount: int | None = None,
    checkout_minor: int | None = None,
    stripe_client: http_client.UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    svc = _svc()
    eff_bridge = str(sessionshift_bridge or '').strip() or svc._resolve_sessionshift_bridge(opts)
    state: dict[str, Any] | None = None
    state_err = ''
    try:
        state = _fetch_oaics_state(
            client, token, cs_id, processor_entity, checkout_proxy,
            attestation=attestation, account_id=account_id, sessionshift_bridge=eff_bridge,
        )
        step('oaics state', 'ok', f"keys={','.join(list(state.keys())[:8])}")
    except Exception as exc:
        state_err = str(exc)
        step('oaics state', 'warn', f'fallback to oaics-b: {state_err[:160]}')

    customer_secret = svc._first_string(state, ['customer_session_client_secret']) if isinstance(state, dict) else ''
    custom_methods = _usable_custom_methods(state)
    explicit_cpmt = _explicit_custom_method_override(spec, opts)
    matched_cpmt = _match_custom_method(custom_methods, spec.payment_method_type, explicit_cpmt)
    offered_pmts = {str(p).strip().lower() for p in (state.get('payment_method_types') or [])} if isinstance(state, dict) else set()
    prefers_custom_method = bool(matched_cpmt) or (
        bool(custom_methods)
        and str(spec.payment_method_type or '').strip().lower() not in offered_pmts
    )
    use_oaics_a = bool(customer_secret) and not prefers_custom_method

    if use_oaics_a:
        try:
            return _run_oaics_elements_path(
                client, token, cs_id, processor_entity, stripe_pk, checkout_proxy,
                state or {}, step, steps,
                spec=spec, opts=opts, attestation=attestation, account_id=account_id,
                stripe_version=stripe_version, job_id=job_id,
                sessionshift_bridge=eff_bridge, checkout_amount=checkout_amount,
                stripe_client=stripe_client, stripe_proxy=stripe_proxy,
            )
        except Exception as oaics_a_exc:
            step('oaics-a fallback', 'warn', f'oaics-a failed ({str(oaics_a_exc)[:160]}); retrying via oaics-b')
            try:
                return _run_oaics_custom_method_path(
                    client, token, cs_id, processor_entity, checkout_proxy,
                    state, step, steps,
                    spec=spec, opts=opts, attestation=attestation, account_id=account_id,
                    sessionshift_bridge=eff_bridge, checkout_amount=checkout_amount,
                    checkout_minor=checkout_minor,
                    stripe_client=stripe_client, stripe_proxy=stripe_proxy,
                )
            except Exception as oaics_b_exc:
                raise RuntimeError(
                    f'oaics failed on both paths: oaics-a ({oaics_a_exc}) | oaics-b ({oaics_b_exc})'
                ) from oaics_b_exc

    try:
        return _run_oaics_custom_method_path(
            client, token, cs_id, processor_entity, checkout_proxy,
            state, step, steps,
            spec=spec, opts=opts, attestation=attestation, account_id=account_id,
            sessionshift_bridge=eff_bridge, checkout_amount=checkout_amount,
            checkout_minor=checkout_minor,
            stripe_client=stripe_client, stripe_proxy=stripe_proxy,
        )
    except Exception as oaics_b_exc:
        if state_err:
            raise RuntimeError(
                f'oaics failed: oaics-state ({state_err}) | oaics-b ({oaics_b_exc})'
            ) from oaics_b_exc
        raise
