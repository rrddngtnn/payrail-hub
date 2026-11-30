"""Extraction job state, single-concurrency queue lock, stale recovery, and debug artifacts."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

try:  # package import
    from .proxy_routing import _project_root
except ImportError:  # flat import
    from proxy_routing import _project_root

try:
    import fcntl
except ImportError:
    fcntl = None

_JOB_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_JOB_TTL_SEC = 3600
UPI_JOB_STALE_SEC = 360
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
    payload = {
        'active_job_id': str(state.get('active_job_id') or '').strip(),
        'waiting': [str(x).strip() for x in state.get('waiting') or [] if str(x).strip()],
        'updated_at': time.time(),
    }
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


def get_upi_queue_snapshot(job_id: str = '') -> dict[str, Any]:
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
                return {
                    'queue_status': 'queued',
                    'queue_ahead': max(1, queue_size - 1) if queue_size > 0 else 1,
                    'queue_size': queue_size,
                }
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
                _persist_job_progress(
                    job_id,
                    steps=[{'name': 'queue wait', 'status': 'ok', 'detail': 'Extract slot acquired; starting'}],
                    status='processing',
                )
            return fd
        except BlockingIOError:
            if not queued:
                queued = True
                _persist_job_progress(
                    job_id,
                    steps=[{'name': 'queue wait', 'status': 'queued', 'detail': 'Another extraction is running; queued (1 concurrent account max)'}],
                    status='processing',
                )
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
        try:
            from .upi_link_admin_service import finalize_upi_link_record
        except ImportError:
            from upi_link_admin_service import finalize_upi_link_record
        finalize_upi_link_record(
            jid,
            status='failed',
            result_message=reason,
            result_message_raw=reason,
            steps_json=json.dumps(steps, ensure_ascii=False),
            fail_stage='stale_timeout',
        )
    except Exception:
        pass
    stale = dict(job)
    stale['status'] = 'failed'
    stale['error'] = reason
    stale['updated_at'] = time.time()
    _set_job(stale)
    return stale


def recover_stale_upi_records(max_age_sec: int | None = None) -> int:
    age = int(max_age_sec or UPI_JOB_STALE_SEC)
    reason = 'Job timed out. Please obtain a fresh Session and retry.'
    n = 0
    try:
        try:
            from .db import get_primary_db
            from .upi_link_admin_service import finalize_upi_link_record
        except ImportError:
            from db import get_primary_db
            from upi_link_admin_service import finalize_upi_link_record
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
            finalize_upi_link_record(
                jid,
                status='failed',
                result_message=reason,
                result_message_raw=reason,
                steps_json=json.dumps(steps, ensure_ascii=False),
                fail_stage='stale_timeout',
            )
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


def _debug_dir() -> str:
    path = os.path.join(_project_root(), 'run-output', 'upi-link-debug')
    os.makedirs(path, exist_ok=True)
    return path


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


def _persist_job_progress(
    job_id: str,
    *,
    steps: list[dict[str, str]],
    status: str = 'processing',
    error: str = '',
    debug: dict[str, Any] | None = None,
) -> None:
    jid = str(job_id or '').strip()
    if not jid:
        return
    try:
        from .portal_tools_service import sanitize_upi_extract_message
    except ImportError:
        from portal_tools_service import sanitize_upi_extract_message
    safe_error = sanitize_upi_extract_message(error)
    safe_steps = []
    for item in steps:
        safe = dict(item)
        safe['detail'] = sanitize_upi_extract_message(safe.get('detail'))
        safe_steps.append(safe)
    _patch_job(jid, status=status, error=safe_error, output={'steps': safe_steps})
    _write_debug_artifact(
        jid,
        {
            'job_id': jid,
            'status': status,
            'error': safe_error,
            'steps': safe_steps,
            'debug': debug or {},
            'updated_at': time.time(),
        },
    )
