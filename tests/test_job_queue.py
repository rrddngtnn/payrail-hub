"""Offline tests for the api_python.job_queue module."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import job_queue, upi_link_service  # noqa: E402


MOVED_SYMBOLS = (
    "_JOB_LOCK",
    "_JOBS",
    "_JOB_TTL_SEC",
    "UPI_JOB_STALE_SEC",
    "UPI_EXTRACT_CONCURRENCY",
    "UPI_EXTRACT_QUEUE_WAIT_SEC",
    "_extract_lock_path",
    "_queue_state_path",
    "_read_queue_state",
    "_write_queue_state",
    "_queue_register_waiting",
    "_queue_set_active",
    "_queue_unregister",
    "get_upi_queue_snapshot",
    "_acquire_extract_slot",
    "_release_extract_slot",
    "_recover_stale_job",
    "recover_stale_upi_records",
    "_jobs_dir",
    "_job_file",
    "_read_job_file",
    "_write_job_file",
    "_get_job",
    "_set_job",
    "_patch_job",
    "_debug_dir",
    "_write_debug_artifact",
    "_persist_job_progress",
    "_infer_fail_stage",
)


def test_job_queue_owns_moved_symbols_without_aliases_on_upi_link_service():
    for name in MOVED_SYMBOLS:
        assert hasattr(job_queue, name), f"missing {name} on job_queue"
        assert not hasattr(upi_link_service, name), f"unexpected alias {name} on upi_link_service"
    assert upi_link_service.job_queue is job_queue
    assert upi_link_service.job_queue._JOBS is job_queue._JOBS
    assert upi_link_service.job_queue._JOB_LOCK is job_queue._JOB_LOCK


def test_shared_job_state_queue_snapshot_and_status_integration(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("VERIFY_APP_ROOT", tmp)
        jid1 = "a1b2c3d4" * 4
        jid2 = "e5f60718" * 4
        now = time.time()
        try:
            job_queue._set_job({
                "job_id": jid1,
                "rail_id": "upi",
                "status": "processing",
                "user_id": "u1",
                "error": "",
                "output": {"steps": []},
                "created_at": now,
                "updated_at": now,
            })
            assert job_queue._get_job(jid1)["job_id"] == jid1

            job_queue._queue_register_waiting(jid1)
            job_queue._queue_register_waiting(jid2)
            job_queue._queue_set_active(jid1)
            assert job_queue.get_upi_queue_snapshot(jid1) == {
                "queue_status": "running",
                "queue_ahead": 0,
                "queue_size": 2,
            }
            assert job_queue.get_upi_queue_snapshot(jid2) == {
                "queue_status": "queued",
                "queue_ahead": 1,
                "queue_size": 2,
            }

            status = upi_link_service.get_upi_link_status(jid1, user_id="u1")
            assert status["success"] is True
            assert status["status"] == "processing"
            assert status["queue_status"] == "running"

            job_queue._persist_job_progress(
                jid1,
                steps=[{"name": "checkout", "status": "ok", "detail": "created"}],
                status="processing",
            )
            debug_path = os.path.join(job_queue._debug_dir(), f"{jid1}.json")
            assert os.path.isfile(debug_path)
            debug_data = json.loads(open(debug_path, encoding="utf-8").read())
            assert debug_data["steps"][0]["name"] == "checkout"

            fd = job_queue._acquire_extract_slot(jid1)
            job_queue._release_extract_slot(fd)

            job_queue._queue_unregister(jid1)
            job_queue._queue_unregister(jid2)
            assert job_queue.get_upi_queue_snapshot()["queue_size"] == 0
        finally:
            job_queue._JOBS.pop(jid1, None)
            job_queue._JOBS.pop(jid2, None)


def test_infer_fail_stage_and_recover_stale_job(monkeypatch):
    assert job_queue._infer_fail_stage([{"name": "stripe_confirm"}], "err") == "stripe_confirm"
    assert job_queue._infer_fail_stage([], "HTTP 401 token_revoked") == "checkout_auth"
    assert job_queue._infer_fail_stage([], "approve failed") == "approve"
    assert job_queue._infer_fail_stage([], "redirect poll exhausted") == "stripe_redirect_poll"
    assert job_queue._infer_fail_stage([], "amount policy exceeded") == "promotion_amount"
    assert job_queue._infer_fail_stage([], "stale timeout") == "stale_timeout"
    assert job_queue._infer_fail_stage([], "checkout failed") == "checkout"
    assert job_queue._infer_fail_stage([], "other") == "unknown"

    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("VERIFY_APP_ROOT", tmp)
        jid = "11223344" * 4
        stale_ts = time.time() - (job_queue.UPI_JOB_STALE_SEC + 60)
        try:
            recovered = job_queue._recover_stale_job({
                "job_id": jid,
                "status": "processing",
                "created_at": stale_ts,
                "updated_at": stale_ts,
                "output": {"steps": []},
            })
            assert recovered["status"] == "failed"
            assert "timed out" in recovered["error"].lower()
            assert job_queue._get_job(jid)["status"] == "failed"
        finally:
            job_queue._JOBS.pop(jid, None)
