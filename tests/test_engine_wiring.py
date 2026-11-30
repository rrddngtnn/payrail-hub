"""Integration wiring checks: poll fail-fast helper is used by the live engine."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import oaics_flow, poll_fallback, stripe_pages_flow, upi_link_service  # noqa: E402


def test_engine_imports_poll_fallback_module():
    assert hasattr(poll_fallback, "inspect_poll_payload")
    assert hasattr(poll_fallback, "extract_intent_id")
    assert hasattr(poll_fallback, "build_intent_url")
    assert hasattr(poll_fallback, "extract_intent_redirect")
    src = open(stripe_pages_flow.__file__, encoding="utf-8").read()
    assert "from .poll_fallback import" in src or "from poll_fallback import" in src
    assert upi_link_service.stripe_pages_flow is stripe_pages_flow


def test_engine_oaics_runtime_does_not_use_legacy_redirect_extractor():
    svc_src = open(upi_link_service.__file__, encoding="utf-8").read()
    oaics_src = open(oaics_flow.__file__, encoding="utf-8").read()
    assert "extract_gopay_redirect" not in svc_src
    assert "extract_gopay_redirect" not in oaics_src
    assert "extract_redirect_candidate" in oaics_src
    assert upi_link_service.oaics_flow is oaics_flow


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
