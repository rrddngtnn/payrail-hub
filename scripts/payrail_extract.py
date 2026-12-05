from __future__ import annotations
import argparse
import asyncio
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'api_python'))
try:
    from api_python.precheck import precheck_account, resolve_default_coupon
except ImportError:
    from precheck import precheck_account, resolve_default_coupon
from proxy_routing import resolve_rail_proxy
from rail_specs import SPECS, build_custom_spec, get_spec
from upi_link_service import extract_upi_link, resolve_upi_access_token


def _mask_proxy_url(proxy: str) -> str:
    """Mask credentials in a proxy URL. Handles scheme and scheme-less forms."""
    import re as _re
    return _re.sub(r'(?i)(^[a-z][a-z0-9+.-]*://)?[^/@:]+:[^/@]+@', lambda m: (m.group(1) or '') + '***@', proxy)


def main() -> int:
    parser = argparse.ArgumentParser(description='Universal PayRail Hub payment link extract CLI (zero hardcoded locks)')
    parser.add_argument('--session-file', required=True, help='Path to session JSON, cookie export, or accessToken file')
    parser.add_argument('--rail', default='upi', help=f'Built-in rail ({", ".join(sorted(SPECS))}) or "custom"')
    parser.add_argument('--proxy', default='', help='Override rail egress proxy (supports $RAND, {country}, __cr.<cc>, region-<CC>)')
    parser.add_argument('--promo-proxy', default='', help='Override promotion handoff proxy')
    parser.add_argument('--country', default='', help='Override ISO-2 country (e.g. ID, IN, NL, BR, VN, PH, KR, PL, DE, US)')
    parser.add_argument('--currency', default='', help='Override ISO-4217 currency (e.g. IDR, INR, EUR, BRL, VND, PHP, KRW, PLN, USD)')
    parser.add_argument('--payment-method', default='', help='Override Stripe payment_method_type (e.g. gopay, upi, ideal, pix, momo, gcash, kakao_pay, blik, paypal)')
    parser.add_argument('--custom-method-id', default='', help='Override OAICS custom_payment_method_type_id')
    parser.add_argument('--plan', default='', help='Override plan slug (e.g. chatgptplusplan, chatgptgoplan, chatgptproplan)')
    parser.add_argument('--promo', default='', help='Override promo campaign ID (e.g. plus-1-month-free, go-1-month-free, or off)')
    parser.add_argument('--promo-code', default='', help='Partner promoCode (chatgptteamplan); overrides --promo')
    parser.add_argument('--workspace-name', default='', help='Team workspace name')
    parser.add_argument('--seat-quantity', type=int, default=None, help='Team seat quantity')
    parser.add_argument('--price-interval', default='', help='Team price interval (month/year)')
    parser.add_argument('--promo-region', default='', help='Override promo handoff region (e.g. VN, ID, or off)')
    parser.add_argument('--amount-max', default='', help='Override max allowed minor-unit amount (or off/none)')
    parser.add_argument('--ui-mode', default='', choices=('', 'custom', 'hosted'), help='Override checkout_ui_mode')
    parser.add_argument('--return-url-host', default='', help='Override Stripe return_url host (e.g. pay.openai.com or off)')
    parser.add_argument('--pool-keep', type=int, default=None, help='Concurrent approve POOL slots (0=off, 2-50)')
    parser.add_argument('--pool-max', type=int, default=None, help='Max approve POOL shots (0-2000)')
    parser.add_argument('--retry-count', type=int, default=None, help='Rebuild attempts (1 = no SID rotation)')
    parser.add_argument('--js-checksum', default='', help='Stripe.js js_checksum anti-bot override')
    parser.add_argument('--rv-timestamp', default='', help='Stripe.js rv_timestamp anti-bot override')
    parser.add_argument('--stripe-version', default='', help='Stripe API version + beta flags override')
    parser.add_argument('--stripe-proxy', default='', help='Separate egress route for api.stripe.com (direct/off/none = no proxy)')
    parser.add_argument('--direct-stripe', action='store_true', help='Route api.stripe.com without a proxy')
    parser.add_argument('--allow-direct', action='store_true', help='Allow extraction without any proxy (only when local egress country matches billing country)')
    parser.add_argument('--stripe-runtime-version', default='', help='Stripe.js runtime version hash override')
    parser.add_argument('--attestation', default='', help='webDeploymentAttestation header override')
    parser.add_argument('--billing-json', default='', help='JSON string or path to JSON file with billing overrides {name,line1,city,state,postal,country,phone}')
    parser.add_argument('--precheck', action='store_true', help='Pre-check account token, plan, and coupon eligibility without starting extraction')
    parser.add_argument('--coupon', default='', help='Coupon slug for --precheck (defaults to --promo, rail spec promo, or PAYRAIL_PROMO)')
    parser.add_argument('--verbose', action='store_true', help='Print live extraction steps')
    args = parser.parse_args()

    options: dict = {}
    for key, val in (
        ('proxy', args.proxy),
        ('promotion_proxy', args.promo_proxy),
        ('country', args.country),
        ('currency', args.currency),
        ('payment_method_type', args.payment_method),
        ('custom_method_id', args.custom_method_id),
        ('plan_name', args.plan),
        ('promo_campaign_id', args.promo),
        ('promotion_region', args.promo_region),
        ('amount_max', args.amount_max),
        ('checkout_ui_mode', args.ui_mode),
        ('return_url_host', args.return_url_host),
        ('stripe_js_checksum', args.js_checksum),
        ('stripe_rv_timestamp', args.rv_timestamp),
        ('stripe_version', args.stripe_version),
        ('stripe_proxy', args.stripe_proxy),
        ('stripe_runtime_version', args.stripe_runtime_version),
        ('attestation', args.attestation),
    ):
        if val != '':
            options[key] = val
    if args.direct_stripe:
        options['direct_stripe'] = True
    if args.allow_direct:
        options['allow_direct'] = True
    for key, val in (
        ('promo_code', args.promo_code),
        ('workspace_name', args.workspace_name),
        ('price_interval', args.price_interval),
    ):
        cleaned = str(val or '').strip()
        if cleaned:
            options[key] = cleaned
    if args.seat_quantity is not None:
        options['seat_quantity'] = int(args.seat_quantity)
    if args.pool_keep is not None:
        options['pool_keep'] = args.pool_keep
    if args.pool_max is not None:
        options['pool_max'] = args.pool_max
    if args.retry_count is not None:
        options['retry_count'] = args.retry_count
    if args.billing_json:
        raw_b = args.billing_json.strip()
        if os.path.isfile(raw_b):
            raw_b = open(raw_b, encoding='utf-8').read()
        options['billing'] = json.loads(raw_b)

    rail_key = args.rail.strip().lower()
    if args.precheck:
        raw = open(args.session_file, encoding='utf-8').read()
        spec = None
        if rail_key == 'custom':
            if args.country and args.currency and args.payment_method:
                spec = build_custom_spec(
                    country=args.country,
                    currency=args.currency,
                    payment_method_type=args.payment_method,
                    options=options,
                )
        elif rail_key in SPECS:
            spec = get_spec(rail_key).with_overrides(options)
        proxy = args.proxy.strip()
        if not proxy and spec is not None:
            proxy = resolve_rail_proxy(spec.rail_id, spec=spec).strip()
        explicit_coupon = args.coupon.strip() or args.promo.strip()
        if explicit_coupon:
            coupon = explicit_coupon
        elif spec is not None:
            coupon = str(spec.resolve_promo_campaign() or '').strip()
        else:
            coupon = resolve_default_coupon(rail=rail_key)
        pre = asyncio.run(precheck_account(raw, proxy=proxy, coupon=coupon, rail=rail_key, spec=spec))
        print(json.dumps(pre, ensure_ascii=False, separators=(',', ':')))
        return 0 if (pre.get('ok') and pre.get('eligible')) else 4

    if rail_key == 'custom':
        spec = build_custom_spec(
            country=args.country,
            currency=args.currency,
            payment_method_type=args.payment_method,
            options=options,
        )
    else:
        spec = get_spec(rail_key).with_overrides(options)

    raw = open(args.session_file, encoding='utf-8').read()
    proxy = (args.proxy or resolve_rail_proxy(spec.rail_id, spec=spec)).strip()
    token = resolve_upi_access_token(raw, proxy=proxy, region=spec.country)
    if not token:
        print('ERROR: no valid accessToken in session file', file=sys.stderr)
        return 1
    masked = _mask_proxy_url(proxy)
    print(
        f'rail={spec.rail_id} country={spec.country} currency={spec.currency} '
        f'pm={spec.payment_method_type} promo={spec.resolve_promo_campaign()} '
        f'promo_region={spec.resolve_promotion_region()} proxy={masked}'
    )
    print('extracting…')
    seen = [0]

    def on_step(steps: list[dict[str, str]]) -> None:
        if not args.verbose:
            return
        for item in steps[seen[0]:]:
            print(f"  [{item.get('status')}] {item.get('name')}: {item.get('detail')}", flush=True)
        seen[0] = len(steps)

    try:
        result = extract_upi_link(raw, proxy=proxy, on_step=on_step, spec=spec, options=options)
    except Exception as exc:
        print(f'FAILED: {exc}', file=sys.stderr)
        return 2
    out_json = {
        'success': result.get('success'),
        'rail_id': spec.rail_id,
        'country': result.get('billing_country') or spec.country,
        'currency': result.get('currency'),
        'long_url': result.get('long_url'),
        'cs_id': result.get('cs_id'),
        'amount': result.get('amount'),
        'steps_count': len(result.get('steps') or []),
    }
    for qr_key in ('qr_data', 'mobile_auth_url', 'qr_image_url', 'qr_image_url_svg', 'qr_expires_at'):
        if result.get(qr_key) not in (None, ''):
            out_json[qr_key] = result.get(qr_key)
    print(json.dumps(out_json, ensure_ascii=False, indent=2))
    return 0 if result.get('long_url') else 3


if __name__ == '__main__':
    raise SystemExit(main())
