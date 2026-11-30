"""Tests for the proxy_routing leaf module and compatibility re-exports."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import proxy_routing, upi_link_service  # noqa: E402


def test_proxy_routing_is_pure_configuration_leaf():
    src = open(proxy_routing.__file__, encoding="utf-8").read()
    assert "curl_cffi" not in src
    assert "start_rail_extract" not in src
    assert "proxy_for_region" in src


def test_proxy_routing_owns_symbols_without_aliases_on_upi_link_service():
    moved = (
        "DEFAULT_LOCAL_PROXY",
        "_DISABLED_OPTION_VALUES",
        "_is_disabled_option",
        "_normalize_options",
        "_project_root",
        "_mask_proxy_summary",
        "_proxy_with_fresh_sid",
        "_load_env_file",
        "resolve_upi_proxy",
        "resolve_rail_proxy",
        "_resolve_stripe_proxy",
        "_load_chatgpt_rt_env_file",
        "_parse_rt_proxy_line",
        "_rt_proxy_from_env",
        "resolve_upi_promotion_proxy",
        "_uses_lowercase_proxy_region",
        "proxy_for_region",
    )
    for name in moved:
        assert hasattr(proxy_routing, name), name
        assert not hasattr(upi_link_service, name), f"unexpected alias {name} on upi_link_service"
    assert upi_link_service.proxy_routing is proxy_routing


def test_create_account_cli_imports_proxy_leaf_not_engine():
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "create_account.py")
    src = open(path, encoding="utf-8").read()
    assert "from proxy_routing import resolve_rail_proxy" in src
    assert "from upi_link_service import resolve_rail_proxy" not in src


def test_proxy_behavior_preserved():
    assert proxy_routing.proxy_for_region(
        "http://u__cr.in:p@gw.example.com:10000", "BR"
    ) == "http://u__cr.br:p@gw.example.com:10000"
    base = "http://res-any-Lsid-123456789-TTL-3600:pw@proxy.invalid:443"
    rotated = proxy_routing.proxy_for_region(base, "ID")
    assert "res-id-Lsid-" in rotated
    assert proxy_routing._proxy_with_fresh_sid(rotated) != rotated
