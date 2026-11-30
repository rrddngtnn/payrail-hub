"""Offline tests for the api_python.stripe_pages_flow module."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import stripe_pages_flow, upi_link_service  # noqa: E402
from api_python.rail_specs import UPI_SPEC  # noqa: E402


MOVED_SYMBOLS = (
    "MAX_APPROVE_ATTEMPTS",
    "MAX_REDIRECT_POLL_ATTEMPTS",
    "APPROVED_REDIRECT_POLL_ATTEMPTS",
    "UPI_SCHEME_RE",
    "STRIPE_HOSTED_RE",
    "STRIPE_PM_REDIRECT_RE",
    "STRIPE_INTERMEDIATE_HOP_RE",
    "STRIPE_UPI_INSTRUCTIONS_RE",
    "HTML_META_REFRESH_RE",
    "JS_LOCATION_REDIRECT_RE",
    "_spec_regexes",
    "_is_rail_url",
    "_is_upi_url",
    "_extract_rail_from_text",
    "_extract_upi_from_text",
    "_payment_page_poll_summary",
    "_is_stripe_intermediate_hop",
    "_is_terminal_rail_url",
    "_extract_terminal_rail_from_text",
    "_find_upi_action_url",
    "_extract_redirect_url",
    "_confirm_requires_approval",
    "_chatgpt_success_return_url",
    "_stripe_confirm_return_url",
    "_stripe_poll_form",
    "_stripe_init_form",
    "_pool_approve_attempt",
    "_resolve_pool_config",
    "_approve_pool",
    "_poll_upi_redirect_after_approve",
    "_poll_stripe_redirect",
    "_resolve_external_redirect",
    "_run_upi_india_phase",
)


def test_stripe_pages_flow_owns_symbols_without_aliases_on_upi_link_service():
    for name in MOVED_SYMBOLS:
        assert hasattr(stripe_pages_flow, name), f"missing {name} on stripe_pages_flow"
        assert not hasattr(upi_link_service, name), f"unexpected alias {name} on upi_link_service"
    assert upi_link_service.stripe_pages_flow is stripe_pages_flow


def test_stripe_init_form_and_redirect_helpers():
    form = stripe_pages_flow._stripe_init_form("pk_live_123", UPI_SPEC, stripe_version="2025-03-31.basil")
    assert form["key"] == "pk_live_123"
    assert form["_stripe_version"] == "2025-03-31.basil"
    assert form["browser_locale"] == UPI_SPEC.browser_locale
    assert form["browser_timezone"] == UPI_SPEC.timezone

    assert stripe_pages_flow._confirm_requires_approval({"submission_attempt": {"state": "requires_approval"}}) is True
    assert stripe_pages_flow._confirm_requires_approval({"submission_attempt": {"state": "succeeded"}}) is False
    assert stripe_pages_flow._is_upi_url("upi://pay?pa=test@upi") is True
    assert stripe_pages_flow._is_stripe_intermediate_hop("https://hooks.stripe.com/redirect/authenticate/src_1") is True
    assert stripe_pages_flow._is_terminal_rail_url("https://hooks.stripe.com/redirect/authenticate/src_1", UPI_SPEC) is False
    assert stripe_pages_flow._is_terminal_rail_url("upi://pay?pa=test@upi", UPI_SPEC) is True
