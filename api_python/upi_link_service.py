from __future__ import annotations
import base64
import json
import os
import random
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse
from curl_cffi import requests as curl_requests
try:  # package import (api_python.upi_link_service)
    from .identity import BillingIdentity, env_billing_identity, generate_billing_identity  # noqa: F401 — re-exported for consumers
    from .response_alias import apply_extract_aliases
except ImportError:  # flat import (scripts/ adds api_python/ to sys.path)
    from identity import BillingIdentity, env_billing_identity, generate_billing_identity  # noqa: F401
    from response_alias import apply_extract_aliases
try:
    import fcntl
except ImportError:
    fcntl = None
MAX_APPROVE_ATTEMPTS = 6
MAX_REBUILD_ATTEMPTS = 2
AMOUNT_POLICY_MAX = 50000
IN_CHROME_PROFILES = ({'impersonate': 'chrome136', 'major': 136, 'build': 7103, 'patch_range': (48, 175), 'sec_ch_ua': '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"'}, {'impersonate': 'chrome131', 'major': 131, 'build': 6778, 'patch_range': (69, 205), 'sec_ch_ua': '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'})
COUNTRY_LOCALES = {
    'IN': ('en-IN,en;q=0.9,hi;q=0.8', 'en-IN'),
    'VN': ('vi-VN,vi;q=0.9,en;q=0.8', 'vi-VN'),
    'NL': ('en-NL,nl;q=0.9,en;q=0.8', 'en-NL'),
    'BR': ('pt-BR,pt;q=0.9,en;q=0.8', 'pt-BR'),
    'ID': ('en-ID,id;q=0.9,en;q=0.8', 'en-ID'),
    'PH': ('en-PH,en;q=0.9', 'en-PH'),
    'TH': ('th-TH,th;q=0.9,en;q=0.8', 'th-TH'),
}
HUMAN_DELAY_SHORT = (0.8, 1.8)
HUMAN_DELAY_MED = (1.5, 3.2)
HUMAN_DELAY_LONG = (2.5, 5.0)
REGION_HANDOFF_DELAY = (3.5, 6.5)
CHATGPT_CLIENT_VERSION = os.environ.get('PAYRAIL_CHATGPT_CLIENT_VERSION') or 'prod-db390ebea64862bf1899c420a4c736e0cf639747'
CHATGPT_CLIENT_BUILD = os.environ.get('PAYRAIL_CHATGPT_CLIENT_BUILD') or '7904904'
DEFAULT_LOCAL_PROXY = ""
_DISABLED_OPTION_VALUES = frozenset({'none', 'off', '0', 'false', 'unlimited'})


def _is_disabled_option(raw: Any) -> bool:
    return str(raw or '').strip().lower() in _DISABLED_OPTION_VALUES


def _country_locale_defaults(region: str) -> tuple[str, str]:
    cc = str(region or '').strip().upper()
    if cc in COUNTRY_LOCALES:
        return COUNTRY_LOCALES[cc]
    if cc:
        return (f'en-{cc},en;q=0.9', f'en-{cc}')
    return ('en-US,en;q=0.9', 'en-US')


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
    )
    for src, dst in alias_pairs:
        if src in opts and opts[src] is not None:
            existing = opts.get(dst)
            if existing is None or (isinstance(existing, str) and not existing.strip()):
                opts[dst] = opts[src]
    return opts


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
    opts = _normalize_options(options)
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
    opts = _normalize_options(options)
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
    opts = _normalize_options(options)
    if 'promo_campaign_id' in opts and opts['promo_campaign_id'] is not None:
        raw = str(opts['promo_campaign_id']).strip()
        return '' if (not raw or _is_disabled_option(raw)) else raw
    if spec is not None and hasattr(spec, 'resolve_promo_campaign'):
        return str(spec.resolve_promo_campaign() or '').strip()
    rid = str(getattr(spec, 'rail_id', '') or '').strip().upper()
    keys = [f'PAYRAIL_PROMO_{rid}', 'PAYRAIL_PROMO'] if rid else ['PAYRAIL_PROMO']
    keys.append('PAYRAIL_UPI_PROMO_COUPON')
    for key in keys:
        val = str(os.environ.get(key) or '').strip()
        if val:
            return '' if _is_disabled_option(val) else val
    return ''


def _resolve_return_url_host(spec: Any, opts: dict[str, Any]) -> str:
    if 'return_url_host' in opts and opts['return_url_host'] is not None:
        raw = str(opts['return_url_host']).strip()
        if not raw or _is_disabled_option(raw):
            return ''
        return raw
    if spec is not None and hasattr(spec, 'resolve_return_url_host'):
        return str(spec.resolve_return_url_host('') or '').strip()
    return ''
UPI_SCHEME_RE = re.compile('upi://pay[^\\s\\"\'<>]*', re.I)
STRIPE_HOSTED_RE = re.compile('https://hooks\\.stripe\\.com/redirect/[^\\s\\"\'<>]+', re.I)
STRIPE_PM_REDIRECT_RE = re.compile('https://pm-redirects\\.stripe\\.com/authorize/[^\\s\\"\'<>]+', re.I)
STRIPE_INTERMEDIATE_HOP_RE = re.compile('^https://(?:hooks\\.stripe\\.com/redirect/|pm-redirects\\.stripe\\.com/authorize/)', re.I)
STRIPE_UPI_INSTRUCTIONS_RE = re.compile('https://payments\\.stripe\\.com/upi/instructions/[^\\s\\"\'<>]+', re.I)
HTML_META_REFRESH_RE = re.compile(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url=([^"\'\s>]+)', re.I)
JS_LOCATION_REDIRECT_RE = re.compile(r'(?:window\.location(?:\.href)?|location\.replace)\s*(?:=|\()\s*["\'](https?://[^"\'\s<>]+)["\']', re.I)
SESSION_COOKIE_NAMES = ('__Secure-next-auth.session-token', 'next-auth.session-token')
_JOB_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_JOB_TTL_SEC = 3600
UPI_JOB_STALE_SEC = 360
MAX_REDIRECT_POLL_ATTEMPTS = 15
APPROVED_REDIRECT_POLL_ATTEMPTS = 20
UPI_EXTRACT_CONCURRENCY = 1
UPI_EXTRACT_QUEUE_WAIT_SEC = 600

def _extract_lock_path() -> str:
    return os.path.join(_jobs_dir(), '.global-extract.lock')

def _queue_state_path() -> str:
    return os.path.join(_jobs_dir(), '.queue-state.json')

def _read_queue_state() -> dict[str, Any]:
    path = _queue_state_path()
    if not os.path.isfile(path):
        return {'active_job_id': '', 'waiting': []}
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {'active_job_id': '', 'waiting': []}
        waiting = [str(x).strip() for x in data.get('waiting') or [] if str(x).strip()]
        return {'active_job_id': str(data.get('active_job_id') or '').strip(), 'waiting': waiting}
    except Exception:
        return {'active_job_id': '', 'waiting': []}

def _write_queue_state(state: dict[str, Any]) -> None:
    path = _queue_state_path()
    tmp = f'{path}.tmp'
    payload = {'active_job_id': str(state.get('active_job_id') or '').strip(), 'waiting': [str(x).strip() for x in state.get('waiting') or [] if str(x).strip()], 'updated_at': time.time()}
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, ensure_ascii=False)
    os.replace(tmp, path)

def _queue_register_waiting(job_id: str) -> None:
    jid = str(job_id or '').strip()
    if not jid:
        return
    with _JOB_LOCK:
        state = _read_queue_state()
        waiting = [x for x in state.get('waiting') or [] if x != jid]
        waiting.append(jid)
        state['waiting'] = waiting
        _write_queue_state(state)

def _queue_set_active(job_id: str) -> None:
    jid = str(job_id or '').strip()
    if not jid:
        return
    with _JOB_LOCK:
        state = _read_queue_state()
        state['waiting'] = [x for x in state.get('waiting') or [] if x != jid]
        state['active_job_id'] = jid
        _write_queue_state(state)

def _queue_unregister(job_id: str) -> None:
    jid = str(job_id or '').strip()
    if not jid:
        return
    with _JOB_LOCK:
        state = _read_queue_state()
        state['waiting'] = [x for x in state.get('waiting') or [] if x != jid]
        if str(state.get('active_job_id') or '') == jid:
            state['active_job_id'] = ''
        _write_queue_state(state)

def get_upi_queue_snapshot(job_id: str='') -> dict[str, Any]:
    jid = str(job_id or '').strip()
    state = _read_queue_state()
    active = str(state.get('active_job_id') or '').strip()
    waiting = list(state.get('waiting') or [])
    running_count = 1 if active else 0
    queue_size = running_count + len(waiting)
    if jid and jid == active:
        return {'queue_status': 'running', 'queue_ahead': 0, 'queue_size': queue_size}
    if jid and jid in waiting:
        idx = waiting.index(jid)
        ahead = idx + (1 if active else 0)
        return {'queue_status': 'queued', 'queue_ahead': ahead, 'queue_size': queue_size}
    if jid:
        job = _get_job(jid) or {}
        out = job.get('output') if isinstance(job.get('output'), dict) else {}
        steps = out.get('steps') if isinstance(out.get('steps'), list) else []
        for step in reversed(steps):
            if not isinstance(step, dict):
                continue
            if str(step.get('name') or '') == 'queue wait' and str(step.get('status') or '') == 'queued':
                return {'queue_status': 'queued', 'queue_ahead': max(1, queue_size - 1) if queue_size > 0 else 1, 'queue_size': queue_size}
            if str(step.get('name') or '') == 'queue wait' and str(step.get('status') or '') == 'ok':
                break
    return {'queue_status': 'running' if active and (not jid) else '', 'queue_ahead': 0, 'queue_size': queue_size}

def _acquire_extract_slot(job_id: str) -> int:
    if fcntl is None:
        return -1
    if UPI_EXTRACT_CONCURRENCY != 1:
        return -1
    path = _extract_lock_path()
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 420)
    deadline = time.time() + UPI_EXTRACT_QUEUE_WAIT_SEC
    queued = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if queued:
                _persist_job_progress(job_id, steps=[{'name': 'queue wait', 'status': 'ok', 'detail': 'Extract slot acquired; starting'}], status='processing')
            return fd
        except BlockingIOError:
            if not queued:
                queued = True
                _persist_job_progress(job_id, steps=[{'name': 'queue wait', 'status': 'queued', 'detail': 'Another extraction is running; queued (1 concurrent account max)'}], status='processing')
            job = _get_job(job_id)
            if job and str(job.get('status') or '') != 'processing':
                os.close(fd)
                raise RuntimeError(str(job.get('error') or 'Job is no longer active while waiting in queue'))
            if time.time() >= deadline:
                os.close(fd)
                raise RuntimeError('extract queue timeout: another extraction is still running; retry later')
            time.sleep(2.0)

def _release_extract_slot(fd: int) -> None:
    if fd < 0 or fcntl is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

def _recover_stale_job(job: dict[str, Any]) -> dict[str, Any]:
    if str(job.get('status') or '') != 'processing':
        return job
    updated = float(job.get('updated_at') or job.get('created_at') or 0)
    if not updated or time.time() - updated < UPI_JOB_STALE_SEC:
        return job
    jid = str(job.get('job_id') or '').strip()
    reason = 'Job timed out. Please obtain a fresh Session and retry.'
    steps: list[dict[str, str]] = []
    out = job.get('output')
    if isinstance(out, dict) and isinstance(out.get('steps'), list):
        steps = out.get('steps') or []
    try:
        from .upi_link_admin_service import finalize_upi_link_record
        finalize_upi_link_record(jid, status='failed', result_message=reason, result_message_raw=reason, steps_json=json.dumps(steps, ensure_ascii=False), fail_stage='stale_timeout')
    except Exception:
        pass
    stale = dict(job)
    stale['status'] = 'failed'
    stale['error'] = reason
    stale['updated_at'] = time.time()
    _set_job(stale)
    return stale

def recover_stale_upi_records(max_age_sec: int | None=None) -> int:
    age = int(max_age_sec or UPI_JOB_STALE_SEC)
    reason = 'Job timed out. Please obtain a fresh Session and retry.'
    n = 0
    try:
        from .db import get_primary_db
        from .upi_link_admin_service import finalize_upi_link_record
        with get_primary_db() as c:
            rows = c.execute(
                "SELECT job_id FROM upi_link_extractions "
                "WHERE status = ? AND updated_at < datetime('now', ?)",
                ('processing', f'-{age} seconds'),
            ).fetchall()
        for row in rows:
            jid = str(row['job_id'] or '').strip()
            if not jid:
                continue
            job = _get_job(jid) or {}
            updated = float(job.get('updated_at') or job.get('created_at') or 0)
            if updated and time.time() - updated < age:
                continue
            steps: list[dict[str, str]] = []
            out = job.get('output')
            if isinstance(out, dict) and isinstance(out.get('steps'), list):
                steps = out.get('steps') or []
            finalize_upi_link_record(jid, status='failed', result_message=reason, result_message_raw=reason, steps_json=json.dumps(steps, ensure_ascii=False), fail_stage='stale_timeout')
            _patch_job(jid, status='failed', error=reason)
            _queue_unregister(jid)
            n += 1
    except Exception:
        pass
    return n

def _jobs_dir() -> str:
    path = os.path.join(_project_root(), 'run-output', 'upi-link-jobs')
    os.makedirs(path, exist_ok=True)
    return path

def _job_file(job_id: str) -> str:
    safe = re.sub('[^a-f0-9]', '', str(job_id or '').lower())
    if not safe:
        safe = 'invalid'
    return os.path.join(_jobs_dir(), f'{safe}.json')

def _read_job_file(job_id: str) -> dict[str, Any] | None:
    path = _job_file(job_id)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None

def _write_job_file(job: dict[str, Any]) -> None:
    job_id = str(job.get('job_id') or '').strip()
    if not job_id:
        return
    path = _job_file(job_id)
    tmp = f'{path}.tmp'
    payload = json.dumps(job, ensure_ascii=False)
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write(payload)
    os.replace(tmp, path)

def _get_job(job_id: str) -> dict[str, Any] | None:
    with _JOB_LOCK:
        job = _JOBS.get(job_id) or _read_job_file(job_id)
        if job:
            _JOBS[job_id] = job
        return job

def _set_job(job: dict[str, Any]) -> None:
    job_id = str(job.get('job_id') or '').strip()
    if not job_id:
        return
    with _JOB_LOCK:
        _JOBS[job_id] = job
        _write_job_file(job)

def _patch_job(job_id: str, **fields: Any) -> dict[str, Any]:
    with _JOB_LOCK:
        job = dict(_JOBS.get(job_id) or _read_job_file(job_id) or {'job_id': job_id})
        job.update(fields)
        job['updated_at'] = time.time()
        _JOBS[job_id] = job
        _write_job_file(job)
        return job

def _project_root() -> str:
    return str(os.environ.get('VERIFY_APP_ROOT') or os.environ.get('APP_ROOT') or '').strip() or os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

def _debug_dir() -> str:
    path = os.path.join(_project_root(), 'run-output', 'upi-link-debug')
    os.makedirs(path, exist_ok=True)
    return path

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
    # ProxyRise / Dennak long-session form: res-{cc}-Lsid-{numeric}-TTL-{sec}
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

def _infer_fail_stage(steps: list[dict[str, str]], error: str) -> str:
    err = str(error or '').lower()
    if steps:
        last = str(steps[-1].get('name') or '')
        if last:
            return last
    if '401' in err or 'token_revoked' in err or 'oauth token' in err:
        return 'checkout_auth'
    if 'approve' in err:
        return 'approve'
    if 'redirect' in err or 'poll' in err:
        return 'stripe_redirect_poll'
    if 'amount policy' in err or 'promo' in err:
        return 'promotion_amount'
    if 'stale' in err or 'timeout' in err:
        return 'stale_timeout'
    if 'checkout' in err:
        return 'checkout'
    return 'unknown'

def _write_debug_artifact(job_id: str, payload: dict[str, Any]) -> None:
    jid = re.sub('[^a-f0-9]', '', str(job_id or '').lower())
    if not jid:
        return
    path = os.path.join(_debug_dir(), f'{jid}.json')
    tmp = f'{path}.tmp'
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(body)
        os.replace(tmp, path)
    except Exception:
        pass

def _persist_job_progress(job_id: str, *, steps: list[dict[str, str]], status: str='processing', error: str='', debug: dict[str, Any] | None=None) -> None:
    jid = str(job_id or '').strip()
    if not jid:
        return
    from .portal_tools_service import sanitize_upi_extract_message
    safe_error = sanitize_upi_extract_message(error)
    safe_steps = []
    for item in steps:
        safe = dict(item)
        safe['detail'] = sanitize_upi_extract_message(safe.get('detail'))
        safe_steps.append(safe)
    _patch_job(jid, status=status, error=safe_error, output={'steps': safe_steps})
    _write_debug_artifact(jid, {'job_id': jid, 'status': status, 'error': safe_error, 'steps': safe_steps, 'debug': debug or {}, 'updated_at': time.time()})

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

def _resolve_stripe_proxy(default_proxy: str, *, spec: Any=None, options: dict[str, Any] | None=None) -> str:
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

def resolve_upi_promotion_proxy(base_proxy: str='', *, promotion_region: str='', override_proxy: str='', rail_id: str='', spec: Any=None) -> str:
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
    # ProxyRise / Dennak long-session form: res-{cc}-Lsid-{numeric}-TTL-{sec}
    if re.search(r'(?i)\bres-(?:any|[a-z]{2})-Lsid-\d+-TTL-\d+', proxy):
        cc = region.lower()
        rewritten_lsid = re.sub(
            r'(?i)\bres-(?:any|[a-z]{2})(-Lsid-\d+-TTL-\d+)',
            lambda m: f'res-{cc}{m.group(1)}',
            proxy,
        )
        return _proxy_with_fresh_sid(rewritten_lsid)
    # DataImpulse-style gateway: __cr.<cc> or cr.<cc> country selector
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

def _looks_like_jwt(val: str) -> bool:
    s = str(val or '').strip()
    return len(s) >= 30 and s.count('.') >= 2 and not any(c in s for c in ' \t\r\n;=')

def normalize_access_token(raw: str) -> str:
    text = str(raw or '').strip()
    if text.lower().startswith('bearer '):
        text = text[7:].strip()
    if not text:
        return ''
    if text.startswith('"') and text.endswith('"'):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return ''
        if isinstance(parsed, str):
            return normalize_access_token(parsed)
    if text.startswith('{') or text.startswith('['):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return ''
        return _find_token(data) or ''
    if re.search(r'(?:^|[;\s])(?:__Secure-)?next-auth\.session-token(?:\.\d+)?=', text):
        return ''
    return text

def _reassemble_chunked_session_cookies(items: list[tuple[str, str]]) -> str:
    by_base: dict[str, dict[int, str]] = {}
    for raw_name, raw_val in items:
        name = str(raw_name or '').strip()
        val = str(raw_val or '').strip()
        if not name or not val:
            continue
        for base in SESSION_COOKIE_NAMES:
            if name == base:
                return val
            prefix = f'{base}.'
            if name.startswith(prefix):
                suffix = name[len(prefix):]
                if suffix.isdigit():
                    by_base.setdefault(base, {})[int(suffix)] = val
    for base in SESSION_COOKIE_NAMES:
        chunks = by_base.get(base)
        if chunks:
            return ''.join(chunks[idx] for idx in sorted(chunks))
    return ''

def _find_session_token_in_obj(value: Any) -> str:
    if isinstance(value, dict):
        name = str(value.get('name') or '').strip()
        if name in SESSION_COOKIE_NAMES:
            val = str(value.get('value') or '').strip()
            if val:
                return val
        for key in ('sessionToken', 'session_token', '__Secure-next-auth.session-token', 'next-auth.session-token'):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        chunk_pairs: list[tuple[str, str]] = []
        for k, v in value.items():
            if isinstance(v, str) and v.strip():
                chunk_pairs.append((str(k), v))
        assembled = _reassemble_chunked_session_cookies(chunk_pairs)
        if assembled:
            return assembled
        for item in value.values():
            found = _find_session_token_in_obj(item)
            if found:
                return found
    elif isinstance(value, list):
        cookie_pairs: list[tuple[str, str]] = []
        for item in value:
            if isinstance(item, dict) and 'name' in item and 'value' in item:
                cookie_pairs.append((str(item.get('name') or ''), str(item.get('value') or '')))
        assembled = _reassemble_chunked_session_cookies(cookie_pairs)
        if assembled:
            return assembled
        for item in value:
            found = _find_session_token_in_obj(item)
            if found:
                return found
    return ''

def _extract_session_token_from_raw(raw: str) -> str:
    text = str(raw or '').strip()
    if not text:
        return ''
    if text.startswith('{') or text.startswith('['):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return ''
        return _find_session_token_in_obj(data)
    pairs = re.findall(r'(?:^|[;\s])((?:__Secure-)?next-auth\.session-token(?:\.\d+)?)=([^;\s]+)', text)
    if pairs:
        assembled = _reassemble_chunked_session_cookies(pairs)
        if assembled:
            return assembled
    m = re.search(r'(?:^|[;\s])(?:__Secure-)?next-auth\.session-token=([^;\s]+)', text)
    return m.group(1).strip() if m else ''

def _refresh_session_metadata(session_token: str, proxy: str, device_id: str) -> dict[str, Any]:
    from curl_cffi import requests as cr
    token = str(session_token or '').strip()
    if not token:
        return {}
    proxy_url = str(proxy or '').strip()
    session = cr.Session(impersonate='chrome131')
    session.trust_env = False
    for name in SESSION_COOKIE_NAMES:
        try:
            session.cookies.set(name, token, domain='chatgpt.com', path='/')
        except Exception:
            pass
    try:
        r = session.get('https://chatgpt.com/api/auth/session?refresh=true', headers={'Accept': 'application/json', 'Referer': 'https://chatgpt.com/', 'Origin': 'https://chatgpt.com', 'oai-device-id': device_id}, proxies={'http': proxy_url, 'https': proxy_url} if proxy_url else None, timeout=30)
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
        new_session_token = _reassemble_chunked_session_cookies(rotated_pairs) or token
        user_obj = data.get('user') if isinstance(data.get('user'), dict) else {}
        account_obj = data.get('account') if isinstance(data.get('account'), dict) else {}
        return {
            'session': data,
            'accessToken': access_token,
            'sessionToken': new_session_token,
            'planType': str(account_obj.get('planType') or data.get('planType') or '').strip(),
            'email': str(user_obj.get('email') or '').strip(),
            'account_id': str(account_obj.get('id') or (_jwt_account_id(access_token) if access_token else '') or '').strip(),
            'session_rotated': bool(new_session_token and new_session_token != token),
        }
    except Exception:
        return {}
    finally:
        session.close()

def _refresh_access_token_from_session(session_token: str, proxy: str, device_id: str) -> str:
    meta = _refresh_session_metadata(session_token, proxy, device_id)
    return str(meta.get('accessToken') or '').strip()

def resolve_upi_access_token(raw: str, proxy: str='', *, region: str='', spec: Any=None) -> str:
    token = normalize_access_token(raw)
    session_token = _extract_session_token_from_raw(raw)
    if not token and not session_token:
        return ''
    eff_region = str(region or (getattr(spec, 'country', '') if spec is not None else '') or '').strip().upper()
    if proxy:
        proxy_url = str(proxy).strip()
    elif spec is not None:
        proxy_url = str(resolve_rail_proxy(spec.rail_id, spec=spec) or '').strip()
    else:
        proxy_url = str(resolve_upi_proxy() or '').strip()
    if not proxy_url:
        return token
    accept_lang = getattr(spec, 'accept_language', '') if spec is not None else ''
    browser_loc = getattr(spec, 'browser_locale', '') if spec is not None else ''
    client = UpiHttpClient(proxy_url, region=eff_region, accept_language=accept_lang, locale=browser_loc)
    try:
        if token:
            st, _, _ = client.request('GET', 'https://chatgpt.com/backend-api/me', headers=_chatgpt_headers(client, token), proxy=proxy_url)
            if st == 200:
                return token
        if not session_token:
            return token
        fresh = _refresh_access_token_from_session(session_token, proxy_url, client.device_id)
        if not fresh:
            return token
        st2, _, _ = client.request('GET', 'https://chatgpt.com/backend-api/me', headers=_chatgpt_headers(client, fresh), proxy=proxy_url)
        return fresh if st2 == 200 else token
    finally:
        client.close()

def _find_token(value: Any) -> str | None:
    if isinstance(value, str):
        s = value.strip()
        if s.lower().startswith('bearer '):
            s = s[7:].strip()
        return s if _looks_like_jwt(s) else None
    if isinstance(value, list):
        for item in value:
            found = _find_token(item)
            if found:
                return found
        return None
    if isinstance(value, dict):
        for key in ('accessToken', 'access_token', 'token'):
            val = value.get(key)
            if isinstance(val, str):
                s = val.strip()
                if s.lower().startswith('bearer '):
                    s = s[7:].strip()
                if s:
                    return s
        for key, item in value.items():
            if key in ('sessionToken', 'session_token', '__Secure-next-auth.session-token', 'next-auth.session-token'):
                continue
            found = _find_token(item)
            if found:
                return found
    return None

def _jwt_payload(token: str) -> dict[str, Any]:
    try:
        payload = token.split('.')[1]
        pad = '=' * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + pad))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _jwt_account_id(token: str) -> str:
    auth = _jwt_payload(token).get('https://api.openai.com/auth') or {}
    if isinstance(auth, dict):
        return str(auth.get('chatgpt_account_id') or '').strip()
    return ''

def _jwt_email(token: str) -> str:
    data = _jwt_payload(token)
    if not data:
        return 'buyer@example.com'
    profile = data.get('https://api.openai.com/profile') or {}
    if isinstance(profile, dict):
        email = str(profile.get('email') or profile.get('email_address') or '').strip()
        if '@' in email:
            return email
    email = str(data.get('email') or data.get('preferred_username') or '').strip()
    return email if '@' in email else 'buyer@example.com'

def _fetch_promo_coupon_state(token: str, proxy: str, *, coupon: str='', promo_region: str='', spec: Any=None, override_proxy: str='') -> str:
    eff_coupon = str(coupon or _resolve_promo_coupon(spec) or '').strip()
    eff_region = str(promo_region or (spec.resolve_promotion_region() if spec is not None and hasattr(spec, 'resolve_promotion_region') else '') or '').strip()
    if not eff_coupon:
        return 'unknown'
    client = _spawn_region_client(proxy, eff_region, promotion=True, override_proxy=override_proxy, spec=spec)
    try:
        headers = _chatgpt_headers(client, token, promotion=True)
        account_id = _jwt_account_id(token)
        if account_id:
            headers['ChatGPT-Account-Id'] = account_id
        promo_proxy = client.base_proxy or resolve_upi_promotion_proxy(proxy, promotion_region=eff_region, override_proxy=override_proxy, spec=spec)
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

def _pick_india_chrome_profile() -> dict[str, Any]:
    order = list(IN_CHROME_PROFILES)
    random.shuffle(order)
    last_err: Exception | None = None
    for profile in order:
        name = str(profile['impersonate'])
        try:
            curl_requests.Session(impersonate=name)
            return profile
        except Exception as exc:
            last_err = exc
            continue
    fallback = {'impersonate': 'chrome124', 'major': 124, 'build': 6367, 'patch_range': (60, 207), 'sec_ch_ua': '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"'}
    try:
        curl_requests.Session(impersonate='chrome124')
        return fallback
    except Exception as exc:
        raise RuntimeError(f'curl_cffi has no usable Chrome impersonate profile: {last_err or exc}') from exc

class UpiHttpClient:

    def __init__(self, proxy: str, *, region: str='', accept_language: str='', locale: str=''):
        self.base_proxy = str(proxy or '').strip()
        self.proxy = self.base_proxy
        self.region = str(region or '').strip().upper()
        profile = _pick_india_chrome_profile()
        major = int(profile['major'])
        build = int(profile['build'])
        patch = random.randint(*profile['patch_range'])
        self.chrome_full = f'{major}.0.{build}.{patch}'
        self.impersonate = str(profile['impersonate'])
        self.ua = f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{self.chrome_full} Safari/537.36'
        self.sec_ch_ua = str(profile['sec_ch_ua'])
        self.sec_ch_ua_platform = '"Windows"'
        default_accept, default_locale = _country_locale_defaults(self.region)
        self.accept_language = accept_language or default_accept
        self.locale = locale or default_locale
        self.device_id = str(uuid.uuid4())
        self.oai_session_id = str(uuid.uuid4())
        self.session = curl_requests.Session(impersonate=self.impersonate)
        self.session.trust_env = False
        self.session.headers.update(self._browser_headers())
        self.session.cookies.set('oai-did', self.device_id, domain='chatgpt.com')
        self.session.cookies.set('oai-did', self.device_id, domain='.chatgpt.com')
        self._apply_proxy(self.base_proxy)

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    def _browser_headers(self) -> dict[str, str]:
        return {'User-Agent': self.ua, 'Accept-Language': self.accept_language, 'sec-ch-ua': self.sec_ch_ua, 'sec-ch-ua-mobile': '?0', 'sec-ch-ua-platform': self.sec_ch_ua_platform, 'sec-ch-ua-full-version': f'"{self.chrome_full}"'}

    def _apply_proxy(self, proxy: str | None) -> str:
        effective = str(self.base_proxy if proxy is None else proxy).strip()
        self.proxy = effective
        if effective:
            self.session.proxies.update({'http': effective, 'https': effective})
        else:
            self.session.proxies.clear()
        return effective

    def request(self, method: str, url: str, *, headers: dict[str, str] | None=None, json_body: dict | None=None, form: dict[str, str] | None=None, timeout: float=45.0, allow_redirects: bool=False, proxy: str | None=None) -> tuple[int, str, dict[str, str]]:
        self._apply_proxy(proxy)
        hdrs = dict(headers or {})
        try:
            resp = self.session.request(method.upper(), url, headers=hdrs, json=json_body, data=form, timeout=timeout, allow_redirects=allow_redirects, impersonate=self.impersonate)
            return (resp.status_code, resp.text or '', {k.lower(): v for k, v in resp.headers.items()})
        except Exception as exc:
            raise RuntimeError(f'Network request failed ({self.impersonate}): {exc}') from exc

def _human_pause(kind: str='med') -> None:
    spans = {'short': HUMAN_DELAY_SHORT, 'med': HUMAN_DELAY_MED, 'long': HUMAN_DELAY_LONG, 'handoff': REGION_HANDOFF_DELAY}
    low, high = spans.get(kind, HUMAN_DELAY_MED)
    time.sleep(random.uniform(low, high))

def _merged_cookie_header(client: Any, extra_cookie: str='') -> str:
    cookies_map: dict[str, str] = {}
    jar_container = getattr(getattr(client, 'session', None), 'cookies', None)
    if jar_container is not None:
        raw_jar = getattr(jar_container, 'jar', None)
        if raw_jar is not None:
            for c in raw_jar:
                domain = str(getattr(c, 'domain', '') or '').strip().lower().lstrip('.')
                if domain and domain != 'chatgpt.com':
                    continue
                if callable(getattr(c, 'is_expired', None)):
                    try:
                        if c.is_expired():
                            continue
                    except Exception:
                        pass
                name = str(getattr(c, 'name', '') or '').strip()
                val = getattr(c, 'value', None)
                if name and val is not None:
                    cookies_map[name] = str(val)
        elif isinstance(jar_container, dict):
            for k, v in jar_container.items():
                name = str(k or '').strip()
                if name and v is not None:
                    cookies_map[name] = str(v)
        else:
            try:
                for k, v in jar_container.items():
                    name = str(k or '').strip()
                    if name and v is not None:
                        cookies_map[name] = str(v)
            except Exception:
                pass
    device_id = str(getattr(client, 'device_id', '') or '').strip()
    if device_id and 'oai-did' not in cookies_map:
        cookies_map['oai-did'] = device_id
    if extra_cookie:
        for part in str(extra_cookie).split(';'):
            item = part.strip()
            if '=' not in item:
                continue
            k, v = item.split('=', 1)
            k = k.strip()
            if k:
                cookies_map[k] = v.strip()
    return '; '.join(f'{k}={v}' for k, v in cookies_map.items())

def _chatgpt_headers(client: UpiHttpClient, token: str, *, promotion: bool=False, session_id: str='', cookie_header: str='', sessionshift_bridge: str='') -> dict[str, str]:
    accept_language = client.accept_language
    browser_locale = client.locale
    oai_sid = str(session_id or getattr(client, 'oai_session_id', '') or str(uuid.uuid4()))
    hdrs = {'user-agent': client.ua, 'accept': '*/*', 'accept-language': accept_language, 'authorization': f'Bearer {token}', 'origin': 'https://chatgpt.com', 'referer': 'https://chatgpt.com/', 'content-type': 'application/json', 'oai-device-id': client.device_id, 'oai-language': browser_locale, 'oai-session-id': oai_sid, 'oai-client-version': CHATGPT_CLIENT_VERSION, 'oai-client-build-number': CHATGPT_CLIENT_BUILD, 'sec-ch-ua': client.sec_ch_ua, 'sec-ch-ua-mobile': '?0', 'sec-ch-ua-platform': client.sec_ch_ua_platform, 'sec-fetch-dest': 'empty', 'sec-fetch-mode': 'cors', 'sec-fetch-site': 'same-origin', 'cookie': _merged_cookie_header(client, cookie_header)}
    bridge = str(sessionshift_bridge or '').strip()
    if bridge:
        hdrs['x-sessionshift-bridge'] = bridge
    return hdrs

def _spawn_region_client(base_proxy: str, region: str, *, fresh_sid: bool=False, promotion: bool=False, accept_language: str='', locale: str='', override_proxy: str='', spec: Any=None) -> UpiHttpClient:
    eff_region = str(region or (getattr(spec, 'country', '') if spec is not None else '') or '').strip().upper()
    if promotion:
        proxy = resolve_upi_promotion_proxy(base_proxy, promotion_region=eff_region, override_proxy=override_proxy, spec=spec)
    else:
        source_proxy = str(override_proxy or base_proxy or '').strip()
        proxy = (proxy_for_region(source_proxy, eff_region) or source_proxy) if eff_region else source_proxy
        if fresh_sid:
            proxy = _proxy_with_fresh_sid(proxy)
    return UpiHttpClient(proxy, region=eff_region, accept_language=accept_language, locale=locale)

def _warmup_india_client(client: UpiHttpClient, token: str, proxy: str) -> None:
    headers = _chatgpt_headers(client, token)
    try:
        client.request('POST', 'https://chatgpt.com/backend-api/sentinel/ping', headers=_target_headers(headers, '/backend-api/sentinel/ping', 'https://chatgpt.com/'), json_body={}, proxy=proxy, timeout=20.0)
    except Exception:
        pass

def _target_headers(base: dict[str, str], path: str, referer: str) -> dict[str, str]:
    hdrs = dict(base)
    hdrs['referer'] = referer
    hdrs['x-openai-target-path'] = path
    hdrs['x-openai-target-route'] = path
    return hdrs

def _stripe_headers(client: UpiHttpClient) -> dict[str, str]:
    return {'user-agent': client.ua, 'accept-language': client.accept_language, 'origin': 'https://js.stripe.com', 'referer': 'https://js.stripe.com/', 'sec-ch-ua': client.sec_ch_ua, 'sec-ch-ua-mobile': '?0', 'sec-ch-ua-platform': client.sec_ch_ua_platform}

def _redirect_nav_headers(client: UpiHttpClient, *, spec: Any=None, referer: str='') -> dict[str, str]:
    eff_referer = str(referer or '').strip()
    if not eff_referer and spec is not None and hasattr(spec, 'resolve_return_url_host'):
        host = str(spec.resolve_return_url_host('') or '').strip()
        if host:
            eff_referer = f'https://{host}/'
    if not eff_referer:
        eff_referer = 'https://checkout.stripe.com/'
    return {'user-agent': client.ua, 'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8', 'accept-language': client.accept_language, 'referer': eff_referer, 'sec-ch-ua': client.sec_ch_ua, 'sec-ch-ua-mobile': '?0', 'sec-ch-ua-platform': client.sec_ch_ua_platform, 'sec-fetch-dest': 'document', 'sec-fetch-mode': 'navigate', 'sec-fetch-site': 'cross-site', 'upgrade-insecure-requests': '1'}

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

def _sentinel_checkout_headers(client: UpiHttpClient, *, page_url: str = '') -> dict[str, str]:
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
    except Exception:
        pass
    return out

def _attach_approve_sentinel(client: UpiHttpClient, headers: dict[str, str]) -> dict[str, str]:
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

def _spec_regexes(spec: Any) -> tuple:
    if spec is None:
        try:
            from .rail_specs import _GENERIC_PAYMENT_PATTERNS
        except ImportError:
            from rail_specs import _GENERIC_PAYMENT_PATTERNS
        return tuple(re.compile(pat, re.I) for pat in _GENERIC_PAYMENT_PATTERNS)
    return tuple(re.compile(pat, re.I) for pat in spec.url_patterns)

def _is_rail_url(url: str, spec: Any=None) -> bool:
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

def _extract_rail_from_text(text: str, spec: Any=None) -> str:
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

def _is_terminal_rail_url(url: str, spec: Any=None) -> bool:
    u = str(url or '').strip()
    if not u or _is_stripe_intermediate_hop(u):
        return False
    return _is_rail_url(u, spec)

def _extract_terminal_rail_from_text(text: str, spec: Any=None) -> str:
    for regex in _spec_regexes(spec):
        for m in regex.finditer(text or ''):
            cand = m.group(0)
            if not _is_stripe_intermediate_hop(cand):
                return cand
    return ''

def _find_upi_action_url(value: Any, spec: Any=None) -> str:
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

def _extract_redirect_url(payload: Any, spec: Any=None) -> str:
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

def _stripe_poll_form(stripe_pk: str, *, elements_session_id: str='', stripe_js_id: str='', locale: str='en', stripe_version: str='') -> dict[str, str]:
    eff_stripe_version = str(stripe_version or '').strip() or _resolve_stripe_version()
    return {'elements_session_client[client_betas][0]': 'custom_checkout_server_updates_1', 'elements_session_client[client_betas][1]': 'custom_checkout_manual_approval_1', 'elements_session_client[elements_init_source]': 'custom_checkout', 'elements_session_client[referrer_host]': 'chatgpt.com', 'elements_session_client[session_id]': elements_session_id or f'elements_session_{uuid.uuid4().hex[:11]}', 'elements_session_client[stripe_js_id]': stripe_js_id or str(uuid.uuid4()), 'elements_session_client[locale]': locale or 'en', 'elements_session_client[is_aggregation_expected]': 'false', 'elements_options_client[saved_payment_method][enable_save]': 'never', 'elements_options_client[saved_payment_method][enable_redisplay]': 'never', 'key': stripe_pk, '_stripe_version': eff_stripe_version}

def _stripe_init_form(stripe_pk: str, spec: Any=None, *, stripe_version: str='') -> dict[str, str]:
    eff_stripe_version = str(stripe_version or '').strip() or _resolve_stripe_version(spec)
    form = _stripe_poll_form(stripe_pk, stripe_version=eff_stripe_version)
    form['browser_locale'] = spec.browser_locale if spec is not None else 'en'
    form['browser_timezone'] = spec.timezone if spec is not None else 'UTC'
    return form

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
    opts = _normalize_options(options)
    spec = (spec or UPI_SPEC).with_overrides(opts)
    proxy_url = str(proxy or opts.get('proxy') or resolve_rail_proxy(spec.rail_id, spec=spec) or '').strip()
    if not proxy_url:
        raise RuntimeError(f'proxy is required for {spec.rail_id} extraction')
    raw_session = str(access_token or '').strip()
    orig_token = normalize_access_token(raw_session)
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
        active_proxy = _proxy_with_fresh_sid(proxy_url) if attempt > 1 else proxy_url
        if attempt > 1:
            step('rebuild checkout', 'info', f'attempt {attempt}/{max_attempts}; fresh SID')
        client = UpiHttpClient(active_proxy, region=spec.country, accept_language=spec.accept_language, locale=spec.browser_locale)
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
            _human_pause('long')
        finally:
            try:
                client.close()
            except Exception:
                pass
    raise last_error or RuntimeError('extract failed after rebuild retries')

def _pool_approve_attempt(
    base_headers: dict, approve_body: dict, base_proxy: str, spec: Any,
) -> tuple[str, str, bool]:
    """One approve shot with its own client/SID. Returns (result, detail, has_sentinel)."""
    proxy = _proxy_with_fresh_sid(base_proxy) if base_proxy else base_proxy
    client = UpiHttpClient(proxy, region=spec.country, accept_language=spec.accept_language, locale=spec.browser_locale)
    try:
        try:
            client.request('POST', 'https://chatgpt.com/backend-api/sentinel/ping', headers=_target_headers(base_headers, '/backend-api/sentinel/ping', 'https://chatgpt.com/'), json_body={}, proxy=proxy, timeout=20.0)
        except Exception:
            pass
        ah = _attach_approve_sentinel(client, dict(base_headers))
        ah.pop('_upi_sentinel_flow', None)
        ah.pop('_upi_sentinel_error', None)
        has_sentinel = bool(ah.get('OpenAI-Sentinel-Token') or ah.get('openai-sentinel-token'))
        try:
            st, text, _ = client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout/approve', headers=ah, json_body=approve_body, proxy=proxy, timeout=45.0)
            payload = _json_or_error(st, text, 'chatgpt approve pool')
            result = _first_string(payload, ['result', 'status', 'state'])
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
    base_headers = _target_headers(headers, '/backend-api/payments/checkout/approve', f'https://chatgpt.com/checkout/{approve_body.get("processor_entity", "")}/{approve_body.get("checkout_session_id", "")}')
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


def _import_oaics_runtime():
    try:
        from .gopay_runtime import expected_amount_minor, extract_redirect_candidate
    except ImportError:
        from gopay_runtime import expected_amount_minor, extract_redirect_candidate
    return expected_amount_minor, extract_redirect_candidate


def _oaics_headers(
    client: UpiHttpClient,
    token: str,
    path: str,
    referer: str,
    *,
    attestation: str = '',
    account_id: str = '',
    with_sentinel: bool = True,
    sessionshift_bridge: str = '',
) -> dict[str, str]:
    hdrs = _target_headers(_chatgpt_headers(client, token, sessionshift_bridge=sessionshift_bridge), path, referer)
    if with_sentinel:
        hdrs.update(_sentinel_checkout_headers(client, page_url=referer))
    if attestation:
        hdrs['oai-web-deployment-attestation'] = attestation
    if account_id:
        hdrs['ChatGPT-Account-Id'] = account_id
    return hdrs


def _oaics_amount_minor(payload: dict[str, Any] | None) -> int | None:
    if not isinstance(payload, dict):
        return None
    minor = _extract_minor_units_amount(payload)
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
    client: UpiHttpClient,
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
    return _json_or_error(st, text, 'oaics state')


def _oaics_submit_taxes(
    client: UpiHttpClient,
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
    return _json_or_error(st, text, 'oaics-a taxes')


def _oaics_elements_session(
    client: UpiHttpClient,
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
    eff_stripe_version = str(stripe_version or '').strip() or _resolve_stripe_version(spec, options)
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
        headers=_stripe_headers(client), proxy=proxy,
    )
    es_data = _json_or_error(st, text, 'oaics-a elements/sessions')
    sid = _first_string(es_data, ['session_id']) or f'elements_session_{uuid.uuid4().hex[:11]}'
    cfg = _first_string(es_data, ['config_id'])
    return sid, cfg


def _oaics_confirmation_token(
    client: UpiHttpClient,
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
    sid = uuid.uuid4().hex
    hdrs = _stripe_headers(client)
    hdrs['authorization'] = f'Bearer {pk}'
    hdrs['accept'] = 'application/json'
    eff_stripe_version = str(stripe_version or '').strip() or _resolve_stripe_version(spec, options)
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
    ct_data = _json_or_error(st, text, 'oaics-a confirmation_tokens')
    ctoken_id = _first_string(ct_data, ['id'])
    if not ctoken_id:
        raise RuntimeError(f'oaics-a confirmation_tokens missing id: {text[:200]}')
    return ctoken_id


def _oaics_confirm_checkout(
    client: UpiHttpClient,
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
    return _json_or_error(st, text, 'oaics-a checkout/confirm'), text


def _oaics_confirm_stripe_intent(
    client: UpiHttpClient,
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
    hdrs = _stripe_headers(client)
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
    data = _json_or_error(st, text, 'oaics-a stripe intent confirm')
    if isinstance(intent_out, dict) and isinstance(data, dict):
        intent_out.update(data)
    return extract_intent_redirect(data) or '', intent_id


def _run_oaics_elements_path(
    client: UpiHttpClient,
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
    stripe_client: UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    _, extract_redirect_candidate = _import_oaics_runtime()
    eff_stripe_version = str(stripe_version or '').strip() or _resolve_stripe_version(spec, opts)
    eff_bridge = str(sessionshift_bridge or '').strip() or _resolve_sessionshift_bridge(opts)
    stripe_client = stripe_client or client
    stripe_proxy = checkout_proxy if stripe_proxy is None else stripe_proxy
    customer_secret = _first_string(state, ['customer_session_client_secret'])
    pk = _first_string(state, ['publishable_key']) or stripe_pk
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

    return_url_host = _resolve_return_url_host(spec, opts)
    base_return_url = _first_string(state, ['return_url', 'success_url']) or _chatgpt_success_return_url(cs_id, processor_entity)
    return_url = (
        _stripe_confirm_return_url(cs_id, processor_entity, base_return_url, rail_id=spec.rail_id, return_url_host=return_url_host)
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
    raw_redirect = _extract_redirect_url(confirmed, spec) or extract_redirect_candidate(confirmed, spec) or _extract_rail_from_text(confirm_text, spec)
    intent_payload: dict[str, Any] = {}
    if not raw_redirect:
        csecret = _first_string(confirmed, ['client_secret'])
        if csecret and '_secret_' in csecret:
            intent_id = csecret.split('_secret_', 1)[0]
            raw_redirect, _ = _oaics_confirm_stripe_intent(
                stripe_client, intent_id, csecret, ctoken_id,
                _first_string(confirmed, ['confirm_return_url']) or return_url,
                pk, stripe_js_id, eff_stripe_version, stripe_proxy,
                spec=spec, intent_type=str(confirmed.get('type') or ''),
                intent_out=intent_payload,
            )
            step('oaics-a stripe intent confirm', 'ok', f'{intent_id}; redirect={bool(raw_redirect)}')
    if not raw_redirect:
        raise RuntimeError(f'oaics-a checkout/confirm returned no redirect: {confirm_text[:240]}')
    long_url = _resolve_external_redirect(stripe_client, raw_redirect, stripe_proxy, spec=spec) or raw_redirect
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
            stripe_headers=_stripe_headers(stripe_client),
            nav_headers=_redirect_nav_headers(stripe_client, spec=spec),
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
    client: UpiHttpClient,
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
    stripe_client: UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    _, extract_redirect_candidate = _import_oaics_runtime()
    eff_bridge = str(sessionshift_bridge or '').strip() or _resolve_sessionshift_bridge(opts)
    eff_stripe_client = stripe_client or client
    eff_stripe_proxy = checkout_proxy if stripe_proxy is None else stripe_proxy
    custom_method_id = _resolve_oaics_cpmt_id(spec, opts, state)
    if not custom_method_id:
        raise RuntimeError(f'{spec.rail_id} oaics-b missing custom_payment_method_type_id')
    state_minor = _extract_minor_units_amount(state)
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
    confirm_body = {
        'checkout_session_id': cs_id,
        'selected_payment_method_type': custom_method_id,
    }
    cst, ctext, _ = client.request(
        'POST',
        'https://chatgpt.com/backend-api/payments/checkout/confirm',
        headers=confirm_headers,
        json_body=confirm_body,
        proxy=checkout_proxy,
    )
    confirmed = _json_or_error(cst, ctext, 'oaics-b checkout/confirm')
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
    started = _json_or_error(st, text, 'oaics-b custom_payment_method/start')
    oaics_due = _oaics_amount_minor(started)
    if amount_max is not None and oaics_due is not None and oaics_due > amount_max:
        raise RuntimeError(f'{spec.rail_id} oaics-b amount policy failed: amount={oaics_due}')
    raw_redirect = _extract_redirect_url(started, spec) or extract_redirect_candidate(started, spec) or _first_string(started.get('next_action') if isinstance(started.get('next_action'), dict) else {}, ['url'])
    if not raw_redirect:
        raise RuntimeError(f'oaics-b custom_payment_method/start returned no redirect: {text[:240]}')
    long_url = _resolve_external_redirect(eff_stripe_client, raw_redirect, eff_stripe_proxy, spec=spec) or raw_redirect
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


def _run_oaics_flow(
    client: UpiHttpClient,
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
    stripe_client: UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    eff_bridge = str(sessionshift_bridge or '').strip() or _resolve_sessionshift_bridge(opts)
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

    customer_secret = _first_string(state, ['customer_session_client_secret']) if isinstance(state, dict) else ''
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


def _run_upi_attempt(
    client: UpiHttpClient,
    token: str,
    step: Any,
    steps: list[dict[str, str]],
    *,
    spec: Any,
    options: dict[str, Any] | None = None,
    job_id: str = '',
) -> dict[str, Any]:
    opts = _normalize_options(options)
    stripe_version = _resolve_stripe_version(spec, opts)
    sessionshift_bridge = _resolve_sessionshift_bridge(opts)
    india_base = client.base_proxy
    checkout_proxy = proxy_for_region(india_base, spec.country) or india_base
    stripe_proxy = _resolve_stripe_proxy(checkout_proxy, spec=spec, options=opts)
    headers = _chatgpt_headers(client, token, sessionshift_bridge=sessionshift_bridge)
    step('browser fingerprint', 'ok', f'{spec.country} chrome TLS={client.impersonate}; ua=Chrome/{client.chrome_full}; locale={client.locale}; did={client.device_id[:8]}')
    _human_pause('short')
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
        account_id = _jwt_account_id(token)
        if account_id:
            ch['ChatGPT-Account-Id'] = account_id
    headers['cookie'] = _merged_cookie_header(client)
    ch['cookie'] = headers['cookie']
    _warmup_india_client(client, token, checkout_proxy)
    try:
        client.request(
            'GET',
            f'https://chatgpt.com/backend-api/checkout_pricing_config/configs/{spec.country}',
            headers=_target_headers(headers, f'/backend-api/checkout_pricing_config/configs/{spec.country}', 'https://chatgpt.com/'),
            proxy=checkout_proxy,
            timeout=20.0,
        )
    except Exception:
        pass
    headers['cookie'] = _merged_cookie_header(client)
    ch['cookie'] = headers['cookie']
    ch.update(_sentinel_checkout_headers(client, page_url='https://chatgpt.com/'))
    status, text, _ = client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout', headers=ch, json_body=checkout_body, proxy=checkout_proxy)
    headers['cookie'] = _merged_cookie_header(client)
    checkout = _json_or_error(status, text, 'checkout create')
    checkout_minor = _extract_minor_units_amount(checkout)
    checkout_amount = _oaics_amount_minor(checkout)
    cs_id = _first_string(checkout, ['checkout_session_id', 'session_id', 'id'])
    if not cs_id or not (cs_id.startswith('cs_') or cs_id.startswith('oaics_')):
        raise RuntimeError(f'checkout missing cs_id: {text[:200]}')
    processor_entity = _first_string(checkout, ['processor_entity', 'processorEntity']) or 'openai_ie'
    stripe_pk = _first_string(checkout, ['publishable_key']) or ''
    step('checkout', 'ok', f'{spec.country} bootstrap cs={cs_id}')

    stripe_client: UpiHttpClient | None = None
    if stripe_proxy != checkout_proxy:
        stripe_client = UpiHttpClient(
            stripe_proxy, region=spec.country,
            accept_language=spec.accept_language, locale=spec.browser_locale,
        )
        step('stripe route', 'ok', 'direct' if not stripe_proxy else 'separate egress')
    try:
        if cs_id.startswith('oaics_'):
            return _run_oaics_flow(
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

        _human_pause('med')

        def stripe_init(active: UpiHttpClient, proxy: str) -> dict:
            form = _stripe_init_form(stripe_pk, spec, stripe_version=stripe_version)
            st, body, _ = active.request('POST', f'https://api.stripe.com/v1/payment_pages/{cs_id}/init', headers=_stripe_headers(active), form=form, proxy=proxy)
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
        _human_pause('med')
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
            promotion_proxy = vn_client.base_proxy or resolve_upi_promotion_proxy(india_base, promotion_region=promo_region, override_proxy=promo_override, spec=spec)
            promo_headers = _chatgpt_headers(vn_client, token, promotion=True, sessionshift_bridge=sessionshift_bridge)
            step(f'{promo_region} promo fingerprint', 'ok', f'{promo_region} chrome TLS={vn_client.impersonate}; locale={vn_client.locale}; did={vn_client.device_id[:8]}; proxy={_mask_proxy_summary(promotion_proxy)}')
            _human_pause('short')
            referer = f'https://chatgpt.com/checkout/{processor_entity}/{cs_id}'
            promo_body = {'checkout_session_id': cs_id, 'processor_entity': processor_entity, 'plan_name': checkout_body['plan_name'], 'price_interval': 'month', 'seat_quantity': 1, 'promo_campaign': {'promo_campaign_id': promo_campaign, 'is_coupon_from_query_param': False}}
            try:
                update_headers = _target_headers(promo_headers, '/backend-api/payments/checkout/update', referer)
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
            _human_pause('handoff')
            client.close()
            india = _spawn_region_client(india_base, spec.country, fresh_sid=True, accept_language=spec.accept_language, locale=spec.browser_locale, spec=spec)
            try:
                return _run_upi_india_phase(india, token=token, step=step, steps=steps, cs_id=cs_id, processor_entity=processor_entity, stripe_pk=stripe_pk, stripe_init=stripe_init, referer=referer, india_base=india_base, spec=spec, options=opts, attestation=attestation, account_id=account_id, stripe_version=stripe_version, job_id=job_id, stripe_client=stripe_client, stripe_proxy=stripe_proxy if stripe_proxy != checkout_proxy else None)
            finally:
                india.close()
        referer = f'https://chatgpt.com/checkout/{processor_entity}/{cs_id}'
        return _run_upi_india_phase(client, token=token, step=step, steps=steps, cs_id=cs_id, processor_entity=processor_entity, stripe_pk=stripe_pk, stripe_init=stripe_init, referer=referer, india_base=india_base, spec=spec, options=opts, attestation=attestation, account_id=account_id, stripe_version=stripe_version, job_id=job_id, stripe_client=stripe_client, stripe_proxy=stripe_proxy if stripe_proxy != checkout_proxy else None)
    finally:
        if stripe_client is not None:
            stripe_client.close()

def _run_upi_india_phase(
    client: UpiHttpClient,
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
    stripe_client: UpiHttpClient | None = None,
    stripe_proxy: str | None = None,
) -> dict[str, Any]:
    opts = _normalize_options(options)
    eff_stripe_version = str(stripe_version or '').strip() or _resolve_stripe_version(spec, opts)
    sessionshift_bridge = _resolve_sessionshift_bridge(opts)
    provider_proxy = client.base_proxy or proxy_for_region(india_base, spec.country) or india_base
    approve_proxy = proxy_for_region(india_base, spec.country) or provider_proxy
    eff_stripe_client = stripe_client or client
    eff_stripe_proxy = provider_proxy if stripe_proxy is None else stripe_proxy
    headers = _chatgpt_headers(client, token, sessionshift_bridge=sessionshift_bridge)
    if attestation:
        headers['oai-web-deployment-attestation'] = attestation
    if account_id:
        headers['ChatGPT-Account-Id'] = account_id
    step(f'{spec.country} reentry fingerprint', 'ok', f'{spec.country} chrome TLS={client.impersonate}; locale={client.locale}; did={client.device_id[:8]}; proxy={_mask_proxy_summary(provider_proxy)}')
    _warmup_india_client(client, token, provider_proxy)
    headers['cookie'] = _merged_cookie_header(client)
    step(f'{spec.country} reentry warmup', 'ok', f'sentinel/ping on new {spec.country} IP')
    _human_pause('med')
    init = stripe_init(eff_stripe_client, eff_stripe_proxy)
    amount = _expected_amount(init)
    amount_max = spec.resolve_amount_max()
    _ensure_payment_method_offered(init, spec, f'{spec.country} reentry')
    if amount_max is not None and amount > amount_max:
        raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after promotion: amount={amount}')
    step(f'{spec.country} reentry Stripe init', 'ok', f'amount={amount}')
    _human_pause('med')
    email = _jwt_email(token)
    billing_overrides = opts.get('billing') if isinstance(opts.get('billing'), dict) else None
    billing = env_billing_identity(spec.country, env_prefix=spec.billing_env_prefix, overrides=billing_overrides, seed=job_id or None)
    taxes_body = {'checkout_session_id': cs_id, 'checkout_email': email, 'billing_country': spec.country, 'billing_name': billing.name, 'currency': spec.currency, 'tax_id': None, 'processor_entity': processor_entity, 'billing_address': {'line1': billing.line1, 'city': billing.city, 'state': billing.state, 'country': spec.country, 'postal_code': billing.postal}}
    _tx_st, _tx_text, _ = client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout/taxes', headers=_target_headers(headers, '/backend-api/payments/checkout/taxes', referer), json_body=taxes_body, proxy=provider_proxy)
    tax_minor: int | None = None
    if _tx_st < 400 and _tx_text:
        try:
            _tx_json = json.loads(_tx_text)
            tax_minor = _extract_minor_units_amount(_tx_json)
        except Exception:
            tax_minor = None
    if amount_max is not None and tax_minor is not None and tax_minor > amount_max:
        raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after taxes: amount={tax_minor}')
    step(f'{spec.rail_id} ChatGPT taxes', 'ok', f'country={spec.country}')
    _human_pause('short')
    tax_form = {'eid': 'NA', 'tax_region[country]': spec.country, 'tax_region[postal_code]': billing.postal, 'tax_region[line1]': billing.line1, 'tax_region[city]': billing.city, 'tax_region[state]': billing.state, 'key': stripe_pk}
    _tr_st, _tr_text, _ = eff_stripe_client.request('POST', f'https://api.stripe.com/v1/payment_pages/{cs_id}', headers=_stripe_headers(eff_stripe_client), form=tax_form, proxy=eff_stripe_proxy)
    tax_region_config_id = ''
    try:
        _tr_json = json.loads(_tr_text or '{}') if _tr_st == 200 else {}
        if isinstance(_tr_json, dict):
            tax_region_config_id = _first_string(_tr_json, ['config_id'])
    except Exception:
        tax_region_config_id = ''
    # checkout/snapshot — billing snapshot; skipping causes approve→poll `checkout_not_active_session`
    try:
        snap_payload = {'snapshot': {'billing_address': {'name': billing.name, 'address': {'line1': billing.line1, 'line2': '', 'city': billing.city, 'country': spec.country, 'postal_code': billing.postal, 'state': billing.state}}}}
        snap_headers = _target_headers(headers, '/backend-api/payments/checkout/snapshot', referer)
        client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout/snapshot', headers=snap_headers, json_body=snap_payload, proxy=provider_proxy)
        step(f'{spec.rail_id} checkout snapshot', 'ok', 'billing snapshot submitted')
    except Exception as _snap_exc:
        step(f'{spec.rail_id} checkout snapshot', 'warn', str(_snap_exc)[:120])
    step(f'{spec.rail_id} Stripe tax region', 'ok', f'country={spec.country}')
    _human_pause('short')
    init = stripe_init(eff_stripe_client, eff_stripe_proxy)
    init_minor = _extract_minor_units_amount(init)
    if init_minor is not None:
        amount = init_minor
    elif tax_minor is not None:
        amount = tax_minor
    else:
        amount = _expected_amount(init)
    _ensure_payment_method_offered(init, spec, 'tax refresh')
    if amount_max is not None and amount > amount_max:
        raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after tax sync: amount={amount}')
    step(f'{spec.rail_id} tax Stripe init', 'ok', f'amount={amount}')

    # Stripe Elements Session — captures real elements_session_id + config_id before confirm
    stripe_js_id = str(uuid.uuid4())
    elements_session_id = f'elements_session_{uuid.uuid4().hex[:11]}'
    elements_config_id = tax_region_config_id or _first_string(init, ['config_id'])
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
        es_st, es_text, _ = eff_stripe_client.request('GET', f'https://api.stripe.com/v1/elements/sessions?{es_qs}', headers=_stripe_headers(eff_stripe_client), proxy=eff_stripe_proxy)
        if es_st == 200:
            es_data = json.loads(es_text or '{}')
            if isinstance(es_data, dict):
                elements_session_id = _first_string(es_data, ['session_id']) or elements_session_id
                elements_config_id = _first_string(es_data, ['config_id']) or elements_config_id
                step('elements session', 'ok', f'sid={elements_session_id[:18]}; cfg={elements_config_id[:12]}')
    except Exception:
        pass

    _human_pause('med')
    pm_form = {'billing_details[name]': billing.name, 'billing_details[email]': email, 'billing_details[address][country]': spec.country, 'billing_details[address][line1]': billing.line1, 'billing_details[address][city]': billing.city, 'billing_details[address][state]': billing.state, 'billing_details[address][postal_code]': billing.postal, 'type': spec.payment_method_type, 'client_attribution_metadata[checkout_session_id]': cs_id, 'key': stripe_pk}
    st, text, _ = eff_stripe_client.request('POST', 'https://api.stripe.com/v1/payment_methods', headers=_stripe_headers(eff_stripe_client), form=pm_form, proxy=eff_stripe_proxy)
    pm = _json_or_error(st, text, 'stripe payment_methods')
    pm_id = _first_string(pm, ['id'])
    if not pm_id.startswith('pm_'):
        raise RuntimeError('stripe payment_methods bad response')
    step('payment method', 'ok', pm_id)
    _human_pause('long')
    sid = uuid.uuid4().hex
    checkout_config_id = tax_region_config_id or _first_string(init, ['config_id'])
    return_url_host = _resolve_return_url_host(spec, opts)
    confirm_form = {'eid': 'NA', 'payment_method': pm_id, 'expected_amount': str(amount), 'expected_payment_method_type': spec.payment_method_type, 'return_url': _stripe_confirm_return_url(cs_id, processor_entity, init.get('_stripe_hosted_url', ''), rail_id=spec.rail_id, return_url_host=return_url_host), 'guid': sid, 'muid': sid, 'sid': sid, 'key': stripe_pk, 'init_checksum': _first_string(init, ['init_checksum']), 'elements_session_client[session_id]': elements_session_id, 'elements_session_client[stripe_js_id]': stripe_js_id, 'elements_session_client[locale]': (spec.browser_locale or 'en').split('-')[0], 'elements_session_client[referrer_host]': 'chatgpt.com', 'elements_session_client[is_aggregation_expected]': 'false', 'client_attribution_metadata[client_session_id]': stripe_js_id, 'client_attribution_metadata[checkout_session_id]': cs_id, 'client_attribution_metadata[elements_session_id]': elements_session_id, 'client_attribution_metadata[elements_session_config_id]': elements_config_id, 'client_attribution_metadata[merchant_integration_source]': 'checkout', 'client_attribution_metadata[merchant_integration_version]': 'custom_checkout', 'client_attribution_metadata[payment_method_selection_flow]': 'automatic', 'client_attribution_metadata[checkout_config_id]': checkout_config_id, 'link_brand': 'link'}
    try:
        try:
            from .gopay_runtime import apply_runtime_fingerprint
        except ImportError:
            from gopay_runtime import apply_runtime_fingerprint
        apply_runtime_fingerprint(confirm_form, rail_id=spec.rail_id, overrides=opts)
    except ImportError:
        confirm_form['_stripe_version'] = eff_stripe_version
        confirm_form['version'] = _resolve_stripe_runtime_version(spec, opts)
    st, text, _ = eff_stripe_client.request('POST', f'https://api.stripe.com/v1/payment_pages/{cs_id}/confirm', headers=_stripe_headers(eff_stripe_client), form=confirm_form, proxy=eff_stripe_proxy)
    if st == 400 and 'terms of service' in (text or '').lower() and 'consent[terms_of_service]' not in confirm_form:
        step('stripe confirm tos', 'info', 'retrying confirm with consent[terms_of_service]=accepted')
        confirm_form['consent[terms_of_service]'] = 'accepted'
        st, text, _ = eff_stripe_client.request('POST', f'https://api.stripe.com/v1/payment_pages/{cs_id}/confirm', headers=_stripe_headers(eff_stripe_client), form=confirm_form, proxy=eff_stripe_proxy)
    confirm = _json_or_error(st, text, 'stripe confirm')
    confirm_minor = _extract_minor_units_amount(confirm)
    if confirm_minor is not None:
        if amount_max is not None and confirm_minor > amount_max:
            raise RuntimeError(f'{spec.rail_id} promo not eligible: amount policy failed after confirm: amount={confirm_minor}')
        amount = confirm_minor
    step('stripe confirm', 'ok', 'completed')
    _human_pause('long')
    stripe_redirect = _extract_redirect_url(confirm, spec) or _extract_rail_from_text(text, spec)
    if not stripe_redirect and _confirm_requires_approval(confirm):
        approve_body = {'checkout_session_id': cs_id, 'processor_entity': processor_entity}
        approve_headers = _target_headers(headers, '/backend-api/payments/checkout/approve', referer)
        approved = False
        last_approve_detail = ''

        pool_hit, pool_detail = _approve_pool(headers, approve_body, approve_proxy, spec, step, options=opts)
        last_approve_detail = pool_detail
        poll_ctx = {'elements_session_id': elements_session_id, 'stripe_js_id': stripe_js_id, 'locale': (spec.browser_locale or 'en').split('-')[0], 'stripe_version': eff_stripe_version}
        if pool_hit:
            polled = _poll_upi_redirect_after_approve(eff_stripe_client, cs_id, stripe_pk, steps, eff_stripe_proxy, step, spec=spec, **poll_ctx)
            if polled:
                stripe_redirect = polled
                approved = True
                step('approve pool redirect', 'ok', f'{spec.rail_id} redirect materialized')
            else:
                step('approve pool redirect', 'warn', 'approved but redirect not ready; falling back to sequential retry')

        max_approve = _resolve_positive_int(opts.get('setup_retry'), MAX_APPROVE_ATTEMPTS, minimum=1, maximum=20)
        if not approved:
            for i in range(1, max_approve + 1):
                current_approve_proxy = approve_proxy if i == 1 else _proxy_with_fresh_sid(approve_proxy)
                _human_pause('short' if i == 1 else 'med')
                client.request('POST', 'https://chatgpt.com/backend-api/sentinel/ping', headers=_target_headers(headers, '/backend-api/sentinel/ping', 'https://chatgpt.com/'), json_body={}, proxy=current_approve_proxy)
                _human_pause('short')
                current_approve_headers = _attach_approve_sentinel(client, approve_headers)
                sentinel_flow = str(current_approve_headers.pop('_upi_sentinel_flow', '') or '')
                sentinel_err = str(current_approve_headers.pop('_upi_sentinel_error', '') or '')
                has_sentinel = bool(current_approve_headers.get('OpenAI-Sentinel-Token') or current_approve_headers.get('openai-sentinel-token'))
                step('approve sentinel', 'ok' if has_sentinel else 'warn', f"attached flow={sentinel_flow}; len={len((current_approve_headers.get('OpenAI-Sentinel-Token') or current_approve_headers.get('openai-sentinel-token') or ''))}" if has_sentinel else f"missing sentinel; err={sentinel_err or 'empty token'}")
                if i > 1:
                    step('approve retry', 'info', f'attempt {i}/{max_approve}; fresh sid + sentinel')
                st, text, _ = client.request('POST', 'https://chatgpt.com/backend-api/payments/checkout/approve', headers=current_approve_headers, json_body=approve_body, proxy=current_approve_proxy)
                payload = _json_or_error(st, text, 'chatgpt approve')
                result = _first_string(payload, ['result', 'status', 'state'])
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
                quick_url = _poll_stripe_redirect(eff_stripe_client, cs_id, stripe_pk, steps, eff_stripe_proxy, max_attempts=2, sleep_sec=0.8, quiet=True, spec=spec, **poll_ctx)
                if quick_url:
                    stripe_redirect = quick_url
                    approved = True
                    step('approve poll shortcut', 'ok', 'redirect ready before approve succeeded')
                    break
                time.sleep(1.0)
            if not approved:
                raise RuntimeError(f'chatgpt approve failed after retries: {last_approve_detail}')
    if not stripe_redirect:
        stripe_redirect = _poll_stripe_redirect(eff_stripe_client, cs_id, stripe_pk, steps, eff_stripe_proxy, spec=spec, elements_session_id=elements_session_id, stripe_js_id=stripe_js_id, locale=(spec.browser_locale or 'en').split('-')[0], stripe_version=eff_stripe_version)
    long_url = _resolve_external_redirect(eff_stripe_client, stripe_redirect, eff_stripe_proxy, spec=spec) or stripe_redirect
    step('provider redirect', 'ok', long_url)
    qr_fields: dict[str, Any] = {}
    try:
        try:
            from .qr_payload import enrich_qr_payload
        except ImportError:
            from qr_payload import enrich_qr_payload
        qr_fields = enrich_qr_payload(
            eff_stripe_client, long_url, eff_stripe_proxy,
            stripe_headers=_stripe_headers(eff_stripe_client),
            nav_headers=_redirect_nav_headers(eff_stripe_client, spec=spec),
        )
    except Exception:
        qr_fields = {}
    result = {'success': True, 'ok': True, 'long_url': long_url, 'cs_id': cs_id, 'billing_country': spec.country, 'currency': spec.currency, 'payment_method_id': pm_id, 'amount': amount, 'rail_id': spec.rail_id, **qr_fields}
    return apply_extract_aliases(result, spec.rail_id, spec=spec)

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

def _poll_upi_redirect_after_approve(client: UpiHttpClient, cs_id: str, stripe_pk: str, steps: list[dict[str, str]], provider_proxy: str, step: Any, spec: Any=None, *, elements_session_id: str='', stripe_js_id: str='', locale: str='en', stripe_version: str='') -> str:
    url = _poll_stripe_redirect(client, cs_id, stripe_pk, steps, provider_proxy, max_attempts=APPROVED_REDIRECT_POLL_ATTEMPTS, sleep_sec=1.0, spec=spec, elements_session_id=elements_session_id, stripe_js_id=stripe_js_id, locale=locale, stripe_version=stripe_version)
    if url:
        return url
    step('stripe redirect wait', 'info', f'phase1={APPROVED_REDIRECT_POLL_ATTEMPTS} done; polling up to {MAX_REDIRECT_POLL_ATTEMPTS} more on same cs')
    return _poll_stripe_redirect(client, cs_id, stripe_pk, steps, provider_proxy, max_attempts=MAX_REDIRECT_POLL_ATTEMPTS, sleep_sec=1.2, spec=spec, elements_session_id=elements_session_id, stripe_js_id=stripe_js_id, locale=locale, stripe_version=stripe_version)

def _poll_stripe_redirect(client: UpiHttpClient, cs_id: str, stripe_pk: str, steps: list[dict[str, str]], provider_proxy: str, *, max_attempts: int | None=None, sleep_sec: float=1.2, quiet: bool=False, spec: Any=None, elements_session_id: str='', stripe_js_id: str='', locale: str='en', stripe_version: str='') -> str:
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

    eff_stripe_version = str(stripe_version or '').strip() or _resolve_stripe_version(spec)
    form = _stripe_poll_form(stripe_pk, elements_session_id=elements_session_id, stripe_js_id=stripe_js_id, locale=locale, stripe_version=eff_stripe_version)
    last_summary = ''
    attempts = int(max_attempts or MAX_REDIRECT_POLL_ATTEMPTS)
    for attempt in range(1, attempts + 1):
        st, text, _ = client.request('GET', f'https://api.stripe.com/v1/payment_pages/{cs_id}', headers=_stripe_headers(client), form=form, proxy=provider_proxy)
        payload = _json_or_error(st, text, 'stripe payment_pages poll')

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
                    headers=_stripe_headers(client),
                    proxy=provider_proxy,
                )
                if intent_st == 200:
                    intent_payload = _json_or_error(intent_st, intent_text, f'{kind} lookup')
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

def _resolve_external_redirect(client: UpiHttpClient, redirect_url: str, provider_proxy: str, *, spec: Any=None) -> str:
    current = str(redirect_url or '').strip()
    for _ in range(6):
        if not current:
            break
        if _is_terminal_rail_url(current, spec):
            return current
        st, text, hdrs = client.request('GET', current, headers=_redirect_nav_headers(client, spec=spec), allow_redirects=False, proxy=provider_proxy)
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
    opts = _normalize_options(options)
    spec = (spec or UPI_SPEC).with_overrides(opts)
    promo_region = spec.resolve_promotion_region()
    promo_override = str(opts.get('promotion_proxy') or '').strip()
    promo_proxy = resolve_upi_promotion_proxy(proxy, promotion_region=promo_region, override_proxy=promo_override, spec=spec) if promo_region else ''
    debug_ctx = {
        'rail_id': spec.rail_id,
        'checkout_region': spec.country,
        'promotion_region': promo_region or '',
        'provider_region': spec.country,
        'proxy': _mask_proxy_summary(proxy_for_region(proxy, spec.country)),
        'promotion_proxy': _mask_proxy_summary(promo_proxy),
        'tls_impersonate': f'chrome-{spec.country.lower()}',
        'human_delay': True,
    }
    steps_snapshot: list[dict[str, str]] = []

    def step_hook(steps: list[dict[str, str]]) -> None:
        nonlocal steps_snapshot
        steps_snapshot = steps
        _persist_job_progress(job_id, steps=steps, debug=debug_ctx)
    lock_fd = -1
    _queue_register_waiting(job_id)
    try:
        lock_fd = _acquire_extract_slot(job_id)
        existing = _get_job(job_id)
        if existing and str(existing.get('status') or '') != 'processing':
            return
        _queue_set_active(job_id)
        output = extract_upi_link(access_token, proxy=proxy, job_id=job_id, on_step=step_hook, spec=spec, options=opts)
        steps = output.get('steps') or steps_snapshot
        finalize_upi_link_record(job_id, status='completed', rail_id=spec.rail_id, long_url=str(output.get('long_url') or '').strip(), currency=str(output.get('currency') or spec.currency), result_message='', steps_json=json.dumps(steps, ensure_ascii=False), debug_json=json.dumps({**debug_ctx, 'amount': output.get('amount')}, ensure_ascii=False), amount=output.get('amount'))
        _write_debug_artifact(job_id, {'job_id': job_id, 'rail_id': spec.rail_id, 'status': 'completed', 'steps': steps, 'debug': debug_ctx, 'output': output, 'updated_at': time.time()})
        _patch_job(job_id, status='completed', output=output, error='')
    except Exception as exc:
        job = _get_job(job_id) or {}
        steps = steps_snapshot or ((job.get('output') or {}).get('steps') if isinstance(job.get('output'), dict) else []) or []
        raw = sanitize_upi_extract_message(exc)
        fail_stage = _infer_fail_stage(steps, raw)
        finalize_upi_link_record(job_id, status='failed', rail_id=spec.rail_id, currency=spec.currency, result_message=raw, result_message_raw=raw, steps_json=json.dumps(steps, ensure_ascii=False), debug_json=json.dumps(debug_ctx, ensure_ascii=False), fail_stage=fail_stage)
        _write_debug_artifact(job_id, {'job_id': job_id, 'rail_id': spec.rail_id, 'status': 'failed', 'error': raw, 'fail_stage': fail_stage, 'steps': steps, 'debug': debug_ctx, 'updated_at': time.time()})
        _patch_job(job_id, status='failed', error=raw, output={'steps': steps})
    finally:
        _release_extract_slot(lock_fd)
        _queue_unregister(job_id)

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
    opts = _normalize_options(options)
    base_spec = spec if spec is not None else get_spec(rail_id)
    effective_spec = base_spec.with_overrides(opts)
    raw_session = str(access_token or '').strip()
    resolved_proxy = str(proxy or opts.get('proxy') or resolve_rail_proxy(effective_spec.rail_id, spec=effective_spec) or '').strip()
    if not resolved_proxy:
        return {'success': False, 'error': f'proxy is required for {effective_spec.rail_id} extraction ({effective_spec.proxy_env_var or "PAYRAIL_PROXY"})'}
    token = resolve_upi_access_token(raw_session, resolved_proxy, region=effective_spec.country, spec=effective_spec)
    if not token:
        return {'success': False, 'error': 'Please paste a valid accessToken or session JSON'}
    email = _jwt_email(token)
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
    promo_proxy_masked = _mask_proxy_summary(resolve_upi_promotion_proxy(resolved_proxy, promotion_region=promo_region, override_proxy=promo_override, spec=effective_spec)) if promo_region else ''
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
            'proxy': _mask_proxy_summary(proxy_for_region(resolved_proxy, effective_spec.country)),
            'promotion_proxy': promo_proxy_masked,
        }, ensure_ascii=False),
    )
    _set_job({'job_id': job_id, 'rail_id': effective_spec.rail_id, 'status': 'processing', 'user_id': str(user_id or ''), 'error': '', 'output': None, 'created_at': now, 'updated_at': now})
    threading.Thread(target=_run_job, args=(job_id, raw_session, resolved_proxy, user_id), kwargs={'spec': effective_spec, 'options': opts}, daemon=True, name=f'payrail-{effective_spec.rail_id}-{job_id[:8]}').start()
    return {'success': True, 'job_id': job_id, 'rail_id': effective_spec.rail_id, 'status': 'processing', **get_upi_queue_snapshot(job_id)}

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
    job = _get_job(jid)
    if not job:
        return {'success': False, 'error': 'Job not found or expired'}
    job = _recover_stale_job(job)
    created = float(job.get('created_at') or 0)
    if created and time.time() - created > _JOB_TTL_SEC:
        return {'success': False, 'error': 'Job not found or expired'}
    owner = str(job.get('user_id') or '')
    if owner and user_id and (owner != str(user_id)):
        return {'success': False, 'error': 'Job not found or expired'}
    status = str(job.get('status') or 'processing')
    from .portal_tools_service import sanitize_upi_extract_message
    rail_id = str(job.get('rail_id') or '').strip()
    payload: dict[str, Any] = {'success': True, 'job_id': jid, 'rail_id': rail_id, 'status': status, 'error': sanitize_upi_extract_message(job.get('error'))}
    if status == 'processing':
        payload.update(get_upi_queue_snapshot(jid))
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
