"""Offline tests for the api_python.http_client module."""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import http_client, upi_link_service  # noqa: E402


MOVED_SYMBOLS = (
    "IN_CHROME_PROFILES",
    "COUNTRY_LOCALES",
    "HUMAN_DELAY_SHORT",
    "HUMAN_DELAY_MED",
    "HUMAN_DELAY_LONG",
    "REGION_HANDOFF_DELAY",
    "CHATGPT_CLIENT_VERSION",
    "CHATGPT_CLIENT_BUILD",
    "_country_locale_defaults",
    "_pick_india_chrome_profile",
    "UpiHttpClient",
    "_human_pause",
    "_merged_cookie_header",
    "_chatgpt_headers",
    "_target_headers",
    "_stripe_headers",
    "_redirect_nav_headers",
)


def test_http_client_owns_moved_symbols_without_aliases_on_upi_link_service():
    for name in MOVED_SYMBOLS:
        assert hasattr(http_client, name), f"missing {name} on http_client"
        assert not hasattr(upi_link_service, name), f"unexpected alias {name} on upi_link_service"


def test_country_locale_defaults_and_header_builders():
    assert http_client._country_locale_defaults("IN") == ("en-IN,en;q=0.9,hi;q=0.8", "en-IN")
    assert http_client._country_locale_defaults("ID") == ("en-ID,id;q=0.9,en;q=0.8", "en-ID")
    assert http_client._country_locale_defaults("SG") == ("en-SG,en;q=0.9", "en-SG")
    assert http_client._country_locale_defaults("") == ("en-US,en;q=0.9", "en-US")

    fake_client = SimpleNamespace(
        ua="Mozilla/5.0 Chrome/136.0.7103.100 Safari/537.36",
        accept_language="en-IN,en;q=0.9,hi;q=0.8",
        locale="en-IN",
        device_id="did-http-1",
        oai_session_id="sid-http-1",
        sec_ch_ua='"Chromium";v="136", "Google Chrome";v="136"',
        sec_ch_ua_platform='"Windows"',
        session=SimpleNamespace(cookies={"oai-sc": "sc_1"}),
    )

    cookie = http_client._merged_cookie_header(fake_client, "extra=val")
    assert "oai-did=did-http-1" in cookie
    assert "oai-sc=sc_1" in cookie
    assert "extra=val" in cookie

    chat_hdrs = http_client._chatgpt_headers(fake_client, "tok_abc", sessionshift_bridge="bridge_1")
    assert chat_hdrs["authorization"] == "Bearer tok_abc"
    assert chat_hdrs["oai-device-id"] == "did-http-1"
    assert chat_hdrs["oai-language"] == "en-IN"
    assert chat_hdrs["x-sessionshift-bridge"] == "bridge_1"

    tgt = http_client._target_headers(chat_hdrs, "/backend-api/test", "https://chatgpt.com/pay")
    assert tgt["referer"] == "https://chatgpt.com/pay"
    assert tgt["x-openai-target-path"] == "/backend-api/test"
    assert tgt["x-openai-target-route"] == "/backend-api/test"

    stripe_hdrs = http_client._stripe_headers(fake_client)
    assert stripe_hdrs["origin"] == "https://js.stripe.com"
    assert stripe_hdrs["user-agent"] == fake_client.ua

    nav_hdrs = http_client._redirect_nav_headers(fake_client, referer="https://pay.openai.com/")
    assert nav_hdrs["referer"] == "https://pay.openai.com/"
    assert nav_hdrs["sec-fetch-mode"] == "navigate"


def test_human_pause_uses_configured_span(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(http_client.time, "sleep", lambda s: slept.append(s))
    http_client._human_pause("short")
    assert len(slept) == 1
    low, high = http_client.HUMAN_DELAY_SHORT
    assert low <= slept[0] <= high
