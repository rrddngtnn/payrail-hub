"""Proxy resolution and region rewriting helpers shared by PayRail Hub.

Pure configuration helpers: no payment protocol, HTTP client, database, or job
queue state. Kept separate so non-payment callers can resolve a proxy without
importing the extraction engine.
"""
from __future__ import annotations

import os
import random
import re
import ssl
import uuid
from typing import Any
from urllib.parse import quote

DEFAULT_LOCAL_PROXY = ""
_DISABLED_OPTION_VALUES = frozenset({'none', 'off', '0', 'false', 'unlimited'})

_RETRYABLE_PROXY_CLASS_NAMES = frozenset({
    'Timeout',
    'ConnectTimeout',
    'ReadTimeout',
    'TimeoutError',
    'SSLError',
    'SSLCertVerificationError',
    'CertificateVerifyError',
})
_RETRYABLE_CURL_CODES = frozenset({
    28,  # CURLE_OPERATION_TIMEDOUT
    35,  # CURLE_SSL_CONNECT_ERROR
    51,  # CURLE_PEER_FAILED_VERIFICATION (legacy)
    56,  # CURLE_RECV_ERROR (proxy CONNECT 502 / recv failure)
    58,  # CURLE_SSL_CERTPROBLEM
    60,  # CURLE_PEER_FAILED_VERIFICATION (SSL certificate problem)
    77,  # CURLE_SSL_CACERT_BADFILE
})
_CONNECT_502_RE = re.compile(
    r'\b(?:connect|tunnel)\b[^.\n]*\b502\b|\b502\b[^.\n]*\b(?:connect|tunnel)\b',
    re.I,
)
_CURL_56_RE = re.compile(r'\bcurl(?:\s+error)?\s*[:(]?\s*\(?\s*56\b', re.I)
_CURL_SSL_OR_TIMEOUT_RE = re.compile(
    r'\bcurl(?:\s+error)?\s*[:(]?\s*\(?\s*(?:28|35|51|58|60|77)\b',
    re.I,
)
_APP_HTTP_400_401_RE = re.compile(
    r'\b(?:http\s+(?:400|401)|status(?:_code)?\s*[=:]\s*(?:400|401)|token-401)\b',
    re.I,
)
_SSL_CERT_MARKERS = (
    'ssl certificate',
    'certificate verify failed',
    'certificate_verify_failed',
    'cert verify failed',
    'self-signed certificate',
    'self signed certificate',
    'unable to get local issuer certificate',
    'unable to verify the first certificate',
    'ssl: certificate',
    'ssl_error',
    'ssl connect error',
    'curle_peer_failed_verification',
    'curle_ssl_certproblem',
    'curle_ssl_cacert',
    'x509: certificate',
)
_TIMEOUT_MARKERS = (
    'timed out',
    'timeout',
    'curle_operation_timedout',
)


def is_retryable_proxy_error(exc: BaseException) -> bool:
    """Return True only for proxy/network failures eligible for SID rotation retry.

    Triggers on CONNECT 502, curl 56, SSL certificate failures, and timeouts.
    Excludes HTTP 400/401 application errors.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        msg = str(cur or '')
        low = msg.lower()
        if isinstance(cur, (TimeoutError, ssl.SSLError)):
            return True
        if type(cur).__name__ in _RETRYABLE_PROXY_CLASS_NAMES:
            return True
        code = getattr(cur, 'code', None)
        if isinstance(code, int) and code in _RETRYABLE_CURL_CODES:
            return True
        if _CONNECT_502_RE.search(msg):
            return True
        if _CURL_56_RE.search(msg) or 'curle_recv_error' in low:
            return True
        if _CURL_SSL_OR_TIMEOUT_RE.search(msg):
            return True
        if any(marker in low for marker in _SSL_CERT_MARKERS):
            return True
        if not _APP_HTTP_400_401_RE.search(msg) and any(marker in low for marker in _TIMEOUT_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _is_disabled_option(raw: Any) -> bool:
    return str(raw or '').strip().lower() in _DISABLED_OPTION_VALUES


def _normalize_options(options: dict[str, Any] | None) -> dict[str, Any]:
    opts = dict(options or {})
    alias_pairs = (
        ('poolKeep', 'pool_keep'),
        ('poolMax', 'pool_max'),
        ('promoId', 'promo_campaign_id'),
        ('retryCount', 'retry_count'),
        ('setupRetry', 'setup_retry'),
        ('stripeProxy', 'stripe_proxy'),
        ('directStripe', 'direct_stripe'),
        ('allowDirect', 'allow_direct'),
    )
    for src, dst in alias_pairs:
        if src in opts and opts[src] is not None:
            existing = opts.get(dst)
            if existing is None or (isinstance(existing, str) and not existing.strip()):
                opts[dst] = opts[src]
    return opts


def direct_egress_allowed(options: dict[str, Any] | None = None) -> bool:
    """True when the operator explicitly opts into direct (no-proxy) egress.

    Only safe when the local egress country matches the billing country
    (e.g. account-targeted promo campaigns billed locally). Opt in via
    options['allow_direct'] / allowDirect, or env PAYRAIL_ALLOW_DIRECT=1.
    """
    opts = _normalize_options(options)
    val = opts.get('allow_direct')
    if val is not None and not _is_disabled_option(val):
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ('1', 'true', 'yes', 'on')
    env = str(os.environ.get('PAYRAIL_ALLOW_DIRECT') or '').strip().lower()
    return env in ('1', 'true', 'yes', 'on')


def _project_root() -> str:
    return str(os.environ.get('VERIFY_APP_ROOT') or os.environ.get('APP_ROOT') or '').strip() or os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


def _mask_proxy_summary(proxy: str) -> str:
    text = str(proxy or '').strip()
    if not text:
        return ''
    if '@' in text:
        scheme, rest = text.split('://', 1) if '://' in text else ('', text)
        creds, host = rest.rsplit('@', 1)
        user = creds.split(':', 1)[0]
        masked_user = user[:4] + '***' if len(user) > 4 else '***'
        return f'{scheme}://{masked_user}:***@{host}' if scheme else f'{masked_user}:***@{host}'
    return text[:24] + '...' if len(text) > 24 else text


def _proxy_with_fresh_sid(proxy: str) -> str:
    proxy = str(proxy or '').strip()
    if not proxy:
        return proxy
    token = uuid.uuid4().hex[:8]
    if '$RAND' in proxy or '{rand}' in proxy or '{sid}' in proxy:
        return proxy.replace('$RAND', token).replace('{rand}', token).replace('{sid}', token)
    if re.search(r'(?i)Lsid-\d+-TTL-\d+', proxy):
        fresh = str(random.randint(100000000, 999999999))
        return re.sub(r'(?i)(Lsid-)\d+(-TTL-\d+)', rf'\g<1>{fresh}\g<2>', proxy)
    if re.search('sid-[^-:@]*-t-', proxy):
        return re.sub('sid-[^-:@]*-t-', f'sid-{token}-t-', proxy)
    if re.search('sid-[A-Za-z0-9_-]+', proxy):
        return re.sub('sid-[A-Za-z0-9_-]+', f'sid-{token}', proxy)
    if re.search('sess(?:ion|id)[-_][A-Za-z0-9]+', proxy, re.I):
        return re.sub(r'(sess(?:ion|id)[-_])[A-Za-z0-9]+', rf'\g<1>{token}', proxy, flags=re.I)
    return proxy


def _load_env_file() -> None:
    prefixes = ('PAYRAIL_', 'UPI_LINK_', 'IDEAL_LINK_', 'PIX_LINK_', 'GOPAY_LINK_', 'MOMO_LINK_', 'GCASH_LINK_', 'PAYPAL_LINK_', 'KAKAOPAY_LINK_', 'NAVERPAY_LINK_')
    for fname in ('.env', 'env_payrail.txt', 'env_upi_link.txt'):
        path = os.path.join(_project_root(), fname)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding='utf-8') as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line or line.startswith('#') or '=' not in line:
                        continue
                    key, value = line.split('=', 1)
                    key = key.strip()
                    if not key.startswith(prefixes):
                        continue
                    val = value.strip().strip('"').strip("'")
                    if val and (not str(os.environ.get(key) or '').strip()):
                        os.environ[key] = val
        except Exception:
            pass


def resolve_upi_proxy() -> str:
    _load_env_file()
    for key in ('PAYRAIL_PROXY_UPI', 'UPI_LINK_PROXY', 'PAYRAIL_PROXY', 'OPENAI_PAY_DEFAULT_PROXY'):
        val = str(os.environ.get(key) or '').strip()
        if val:
            return val
    return DEFAULT_LOCAL_PROXY


def resolve_rail_proxy(rail_id: str, *, spec: Any = None) -> str:
    _load_env_file()
    if spec is None:
        try:
            from .rail_specs import SPECS, get_spec
        except ImportError:
            from rail_specs import SPECS, get_spec
        rid_lower = str(rail_id or '').strip().lower()
        spec = SPECS.get(rid_lower) or (get_spec(rail_id) if rid_lower in SPECS else None)
    rid = (spec.rail_id if spec is not None else str(rail_id or 'custom')).upper()
    country = spec.country if spec is not None else ''
    candidates = [f'PAYRAIL_PROXY_{rid}']
    if spec is not None and spec.proxy_env_var:
        candidates.append(spec.proxy_env_var)
    else:
        candidates.append(f'{rid}_LINK_PROXY')
    candidates.extend(['PAYRAIL_PROXY', 'UPI_LINK_PROXY', 'OPENAI_PAY_DEFAULT_PROXY'])
    for val in (str(os.environ.get(key) or '').strip() for key in candidates):
        if not val:
            continue
        rewritten = proxy_for_region(val, country) if country else val
        return rewritten or val
    return DEFAULT_LOCAL_PROXY


def _resolve_stripe_proxy(default_proxy: str, *, spec: Any = None, options: dict[str, Any] | None = None) -> str:
    """Resolve the egress route for api.stripe.com independently of chatgpt.com."""
    _load_env_file()
    opts = _normalize_options(options)
    rid = (getattr(spec, 'rail_id', '') or 'rail').upper()
    raw = opts.get('stripe_proxy')
    if raw is not None and str(raw).strip():
        val = str(raw).strip()
        if val.lower() in ('direct', 'none', 'off', '0', 'false'):
            return ''
        return val
    direct = opts.get('direct_stripe')
    if direct is not None and not _is_disabled_option(direct):
        if str(direct).strip().lower() in ('1', 'true', 'yes', 'on'):
            return ''
    for key in (f'PAYRAIL_STRIPE_PROXY_{rid}', 'PAYRAIL_STRIPE_PROXY'):
        val = str(os.environ.get(key) or '').strip()
        if val:
            if val.lower() in ('direct', 'none', 'off', '0', 'false'):
                return ''
            return val
    for key in (f'PAYRAIL_DIRECT_STRIPE_{rid}', 'PAYRAIL_DIRECT_STRIPE'):
        val = str(os.environ.get(key) or '').strip()
        if val and not _is_disabled_option(val):
            return ''
    return str(default_proxy or '').strip()


def _load_chatgpt_rt_env_file() -> None:
    path = os.path.join(_project_root(), 'env_chatgpt_rt.txt')
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding='utf-8') as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                key = key.strip()
                if not key.startswith('CHATGPT_RT_'):
                    continue
                val = value.strip().strip('"').strip("'")
                if val and (not str(os.environ.get(key) or '').strip()):
                    os.environ[key] = val
    except Exception:
        pass


def _parse_rt_proxy_line(raw_line: str) -> str:
    text = str(raw_line or '').strip()
    if not text:
        return ''
    if '://' in text:
        return text
    parts = text.split(':')
    if len(parts) >= 4:
        host, port, user = (parts[0], parts[1], parts[2])
        password = ':'.join(parts[3:])
        user_q = quote(user, safe='')
        pass_q = quote(password, safe='')
        return f'http://{user_q}:{pass_q}@{host}:{port}'
    if len(parts) == 2:
        return f'http://{parts[0]}:{parts[1]}'
    return ''


def _rt_proxy_from_env() -> str:
    _load_chatgpt_rt_env_file()
    direct = str(os.environ.get('CHATGPT_RT_PROXY') or '').strip()
    if direct:
        return direct
    line = str(os.environ.get('CHATGPT_RT_PROXY_LINE') or '').strip()
    if line:
        return _parse_rt_proxy_line(line)
    return ''


def resolve_upi_promotion_proxy(base_proxy: str = '', *, promotion_region: str = '', override_proxy: str = '', rail_id: str = '', spec: Any = None) -> str:
    _load_env_file()
    eff_region = str(promotion_region or '').strip()
    if not eff_region and spec is not None and hasattr(spec, 'resolve_promotion_region'):
        eff_region = str(spec.resolve_promotion_region() or '').strip()
    explicit = str(override_proxy or '').strip()
    if explicit:
        return proxy_for_region(explicit, eff_region) if eff_region else explicit
    dedicated = str(os.environ.get('PAYRAIL_PROMOTION_PROXY') or os.environ.get('UPI_LINK_PROMOTION_PROXY') or '').strip()
    if dedicated:
        return (proxy_for_region(dedicated, eff_region) or dedicated) if eff_region else dedicated
    base = str(base_proxy or '').strip()
    if not base:
        if spec is not None or rail_id:
            base = str(resolve_rail_proxy(rail_id or getattr(spec, 'rail_id', ''), spec=spec) or '').strip()
        else:
            base = str(resolve_upi_proxy() or '').strip()
    if not base:
        return ''
    return proxy_for_region(base, eff_region) if eff_region else base


def _uses_lowercase_proxy_region(proxy: str) -> bool:
    text = str(proxy or '').strip().lower()
    return 'iproyal' in text or ('://' not in text and text.count(':') >= 4)


def proxy_for_region(proxy: str, region: str) -> str:
    proxy = str(proxy or '').strip()
    region = str(region or '').strip()
    if not proxy or not region:
        return proxy
    if '$COUNTRY' in proxy or '{country}' in proxy or '{cc}' in proxy:
        return proxy.replace('$COUNTRY', region.upper()).replace('{country}', region.lower()).replace('{cc}', region.lower())
    if re.search(r'(?i)\bres-(?:any|[a-z]{2})-Lsid-\d+-TTL-\d+', proxy):
        cc = region.lower()
        rewritten_lsid = re.sub(
            r'(?i)\bres-(?:any|[a-z]{2})(-Lsid-\d+-TTL-\d+)',
            lambda m: f'res-{cc}{m.group(1)}',
            proxy,
        )
        return _proxy_with_fresh_sid(rewritten_lsid)
    if re.search(r'(?:__cr\.|(?:^|;)cr\.)[A-Za-z]{2}', proxy):
        return re.sub(r'(__cr\.|(?:^|;)cr\.)[A-Za-z]{2}', rf'\g<1>{region.lower()}', proxy)
    region_val = region.lower() if _uses_lowercase_proxy_region(proxy) else region.upper()
    rewritten = re.sub('region-[A-Za-z]{2}', f'region-{region_val}', proxy)
    if rewritten == proxy and re.search(r'(?i)(?:^|[-_;:])country[-_][A-Za-z]{2}(?=$|[-_;:@/])', proxy):
        rewritten = re.sub(r'(?i)((?:^|[-_;:])country[-_])[A-Za-z]{2}(?=$|[-_;:@/])', rf'\g<1>{region_val}', proxy)
    keep_state_regions = {
        r.strip().upper()
        for r in str(os.environ.get('PAYRAIL_PROXY_KEEP_STATE_REGIONS') or '').split(',')
        if r.strip()
    }
    keep_state_all = str(os.environ.get('PAYRAIL_PROXY_KEEP_STATE') or '').strip().lower() in ('1', 'true', 'yes', 'on')
    if not keep_state_all and region.upper() not in keep_state_regions:
        rewritten = re.sub('-st-[^-:@]+-sid-', '-sid-', rewritten)
    return rewritten
