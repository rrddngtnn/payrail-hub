"""Offline unit and integration tests for pluggable mailbox provider adapters."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api_python import account_factory  # noqa: E402
from api_python.account_factory import (  # noqa: E402
    MailConfig,
    RegistrationConfig,
    fetch_otp_api,
    provision_mailbox_if_needed,
    register_account,
    wait_for_otp,
)
from api_python.mail_providers import (  # noqa: E402
    CfWorkerAdapter,
    HttpResponse,
    LocalSinkAdapter,
    MailTmAdapter,
    MailboxAdapter,
    MailboxHandle,
    MoEmailAdapter,
    NormalizedMessage,
    OutlookGraphAdapter,
    TempMailLolAdapter,
    get_adapter,
    is_registered_adapter,
    list_adapters,
)


def _json_resp(status_code: int, payload) -> HttpResponse:
    return HttpResponse(status_code=status_code, text=json.dumps(payload))


# ---------------------------------------------------------------------------
# Registry & Protocol conformance
# ---------------------------------------------------------------------------


def test_registry_lists_all_builtin_adapters_and_aliases():
    names = list_adapters()
    for expected in ("cfworker", "local_sink", "mailhog", "mailpit", "mailtm", "moemail", "outlook_graph", "tempmail_lol"):
        assert expected in names
        adapter = get_adapter(expected)
        assert adapter is not None
        assert isinstance(adapter, MailboxAdapter)

    # Aliases resolve cleanly
    assert get_adapter("mail.tm") is get_adapter("mailtm")
    assert get_adapter("tempmail.lol") is get_adapter("tempmail_lol")
    assert get_adapter("cf_worker") is get_adapter("cfworker")
    assert get_adapter("outlook") is get_adapter("outlook_graph")
    assert get_adapter("ms_graph") is get_adapter("outlook_graph")
    assert get_adapter("moe-mail") is get_adapter("moemail")

    # Generic and legacy hook names remain unregistered so fetch_otp_api stays untouched
    assert is_registered_adapter("generic") is False
    assert is_registered_adapter("icloud_sidecar") is False
    assert is_registered_adapter("remail") is False
    assert get_adapter("") is None


# ---------------------------------------------------------------------------
# 1. mail.tm: domains -> create -> token -> messages -> detail
# ---------------------------------------------------------------------------


def test_mailtm_create_token_messages_and_detail():
    calls: list[tuple[str, str, dict]] = []

    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        calls.append((method, url, {"headers": dict(headers or {}), "json": json_body}))
        if method == "GET" and url == "https://mailtm.mock.test/domains":
            return _json_resp(200, {"hydra:member": [{"domain": "demo.tm", "isActive": True, "isPrivate": False}]})
        if method == "POST" and url == "https://mailtm.mock.test/accounts":
            return _json_resp(201, {"id": "acc_01", "address": json_body["address"]})
        if method == "POST" and url == "https://mailtm.mock.test/token":
            return _json_resp(200, {"id": "acc_01", "token": "jwt_mailtm_123"})
        if method == "GET" and url == "https://mailtm.mock.test/messages":
            assert headers["Authorization"] == "Bearer jwt_mailtm_123"
            return _json_resp(
                200,
                {
                    "hydra:member": [
                        {
                            "id": "msg_old",
                            "subject": "Old code 111111",
                            "createdAt": "2026-01-01T00:00:00+00:00",
                        },
                        {
                            "id": "msg_new",
                            "subject": "Your ChatGPT code",
                            "createdAt": "2026-11-30T12:00:00+00:00",
                        },
                    ]
                },
            )
        if method == "GET" and url == "https://mailtm.mock.test/messages/msg_new":
            assert headers["Authorization"] == "Bearer jwt_mailtm_123"
            return _json_resp(
                200,
                {
                    "id": "msg_new",
                    "from": {"address": "noreply@openai.com", "name": "OpenAI"},
                    "to": [{"address": "pruser@demo.tm", "name": ""}],
                    "subject": "Your ChatGPT code is 482910",
                    "text": "Enter verification code 482910 to verify.",
                    "html": ["<p>Code: <strong>482910</strong></p>"],
                    "createdAt": "2026-11-30T12:00:00+00:00",
                },
            )
        raise AssertionError(f"Unexpected call {method} {url}")

    adapter = MailTmAdapter(http_request=fake_http)
    handle = adapter.create_mailbox(options={"api_base": "https://mailtm.mock.test", "prefix": "pr"})
    assert handle.provider == "mailtm"
    assert handle.email.endswith("@demo.tm")
    assert handle.token == "jwt_mailtm_123"
    assert handle.account_id == "acc_01"

    since_ts = 1796000000.0  # 2026-11-29T22:13:20Z (filters out msg_old)
    msgs = adapter.fetch_messages(handle, since_ts=since_ts)
    assert len(msgs) == 1
    assert msgs[0].id == "msg_new"
    assert "noreply@openai.com" in msgs[0].sender
    assert "482910" in msgs[0].text
    assert "<strong>482910</strong>" in msgs[0].html
    # Detail endpoint was NOT called for filtered-out msg_old
    assert not any(url.endswith("/messages/msg_old") for _, url, _ in calls)
    assert any(url.endswith("/messages/msg_new") for _, url, _ in calls)


def test_mailtm_attach_existing_token_skips_remote_create():
    def fail_http(*args, **kwargs):
        raise AssertionError("HTTP should not be called when attaching with mailbox_token")

    adapter = MailTmAdapter(http_request=fail_http)
    handle = adapter.create_mailbox(
        email="existing@demo.tm",
        options={"mailbox_token": "jwt_existing", "api_base": "https://mailtm.mock.test"},
    )
    assert handle.email == "existing@demo.tm"
    assert handle.token == "jwt_existing"
    assert handle.metadata["attached"] is True


# ---------------------------------------------------------------------------
# 2. Cloudflare Worker Temp Email: create / list / detail + MIME parsing
# ---------------------------------------------------------------------------


def test_cfworker_create_list_and_detail_with_mime_and_basic_auth(monkeypatch):
    calls: list[tuple[str, str, dict]] = []
    raw_mime = (
        "From: OpenAI <noreply@openai.com>\r\n"
        "To: worker1@mail.example.dev\r\n"
        "Subject: ChatGPT Verification\r\n"
        "Message-ID: <cf-msg-99@openai.com>\r\n"
        "Date: Mon, 30 Nov 2026 12:05:00 +0000\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        "Your verification code is 731905.\r\n"
    )

    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        calls.append((method, url, {"headers": dict(headers or {}), "params": params, "json": json_body}))
        if method == "POST" and url == "https://worker.example.dev/admin/new_address":
            assert headers["x-admin-auth"] == "adm_secret_1"
            expected_basic = "Basic " + base64.b64encode(b"ops:pass123").decode()
            assert headers["Authorization"] == expected_basic
            assert json_body["domain"] == "mail.example.dev"
            assert json_body["name"] == "worker1"
            return _json_resp(200, {"address": "worker1@mail.example.dev", "jwt": "cf_jwt_99"})
        if method == "GET" and url == "https://worker.example.dev/api/mails":
            assert headers["Authorization"] == "Bearer cf_jwt_99"
            # Summary item omits body -> triggers /api/mail/{id} detail call
            return _json_resp(
                200,
                {
                    "results": [
                        {
                            "id": "42",
                            "source": "noreply@openai.com",
                            "address": "worker1@mail.example.dev",
                            "created_at": "2026-11-30T12:05:00Z",
                        }
                    ]
                },
            )
        if method == "GET" and url == "https://worker.example.dev/api/mail/42":
            assert headers["Authorization"] == "Bearer cf_jwt_99"
            return _json_resp(200, {"id": "42", "address": "worker1@mail.example.dev", "raw": raw_mime})
        raise AssertionError(f"Unexpected call {method} {url}")

    # Verify env fallback works too
    monkeypatch.setenv("PAYRAIL_CFWORKER_API_BASE", "https://worker.example.dev")
    monkeypatch.setenv("PAYRAIL_CFWORKER_ADMIN_TOKEN", "adm_secret_1")
    monkeypatch.setenv("PAYRAIL_CFWORKER_DOMAIN", "mail.example.dev")
    monkeypatch.setenv("PAYRAIL_CFWORKER_BASIC_AUTH", "ops:pass123")

    adapter = CfWorkerAdapter(http_request=fake_http)
    handle = adapter.create_mailbox(email="worker1@mail.example.dev")
    assert handle.email == "worker1@mail.example.dev"
    assert handle.token == "cf_jwt_99"

    msgs = adapter.fetch_messages(handle, since_ts=1796000000.0)
    assert len(msgs) == 1
    assert msgs[0].id == "cf-msg-99@openai.com"
    assert "noreply@openai.com" in msgs[0].sender
    assert "731905" in msgs[0].text
    assert any(url.endswith("/api/mail/42") for _, url, _ in calls)


def test_cfworker_requires_api_base(monkeypatch):
    monkeypatch.delenv("PAYRAIL_CFWORKER_API_BASE", raising=False)
    monkeypatch.delenv("CFWORKER_API_BASE", raising=False)
    adapter = CfWorkerAdapter()
    with pytest.raises(ValueError, match="api_base"):
        adapter.create_mailbox(email="a@b.dev")


# ---------------------------------------------------------------------------
# 3. Outlook / Hotmail: OAuth2 token exchange + Graph messages + IMAP fallback
# ---------------------------------------------------------------------------


def test_outlook_graph_token_exchange_and_graph_messages():
    calls: list[tuple[str, str, dict]] = []

    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        calls.append((method, url, {"headers": dict(headers or {}), "params": params, "data": data}))
        if method == "POST" and url.endswith("/oauth2/v2.0/token"):
            assert data["client_id"] == "cid_outlook_1"
            assert data["refresh_token"] == "rt_outlook_1"
            assert data["grant_type"] == "refresh_token"
            return _json_resp(200, {"access_token": "graph_at_1", "refresh_token": "rt_outlook_2"})
        if method == "GET" and url == "https://graph.mock.test/v1.0/me/messages":
            assert headers["Authorization"] == "Bearer graph_at_1"
            return _json_resp(
                200,
                {
                    "value": [
                        {
                            "id": "AAMk_msg_1",
                            "subject": "Your ChatGPT code is 902104",
                            "from": {"emailAddress": {"name": "OpenAI", "address": "noreply@openai.com"}},
                            "toRecipients": [{"emailAddress": {"address": "user@outlook.com"}}],
                            "receivedDateTime": "2026-11-30T13:00:00Z",
                            "bodyPreview": "Your code is 902104",
                            "body": {"contentType": "html", "content": "<p>Your verification code is <b>902104</b></p>"},
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected call {method} {url}")

    adapter = OutlookGraphAdapter(http_request=fake_http)
    handle = adapter.create_mailbox(
        email="user@outlook.com",
        options={
            "client_id": "cid_outlook_1",
            "refresh_token": "rt_outlook_1",
            "graph_base": "https://graph.mock.test/v1.0",
            "token_url": "https://login.mock.test/consumers/oauth2/v2.0/token",
        },
    )
    assert handle.token == "graph_at_1"
    assert handle.metadata["refresh_token"] == "rt_outlook_2"

    msgs = adapter.fetch_messages(handle, since_ts=1796000000.0)
    assert len(msgs) == 1
    assert msgs[0].id == "AAMk_msg_1"
    assert "noreply@openai.com" in msgs[0].sender
    assert "902104" in msgs[0].text
    assert "<b>902104</b>" in msgs[0].html


def test_outlook_graph_falls_back_to_imap_xoauth2_when_graph_fails():
    auth_payloads: list[bytes] = []
    raw_email = (
        b"From: OpenAI <noreply@openai.com>\r\n"
        b"To: fallback@hotmail.com\r\n"
        b"Subject: ChatGPT code 615243\r\n"
        b"Message-ID: <imap-fb-1@openai.com>\r\n"
        b"Date: Mon, 30 Nov 2026 14:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Verification code: 615243\r\n"
    )

    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        if method == "POST" and url.endswith("/token"):
            if "IMAP.AccessAsUser.All" in (data or {}).get("scope", ""):
                return _json_resp(200, {"access_token": "imap_xoauth_token_2"})
            return _json_resp(200, {"access_token": "graph_denied_token_1"})
        if method == "GET" and url.endswith("/me/messages"):
            return _json_resp(403, {"error": {"code": "ErrorAccessDenied"}})
        raise AssertionError(f"Unexpected call {method} {url}")

    class FakeImap:
        def __init__(self, host, port, timeout):
            self.host = host
            self.port = port
            self.logged_out = False

        def authenticate(self, mechanism, callback):
            assert mechanism == "XOAUTH2"
            auth_payloads.append(callback(b""))
            return ("OK", [b"Authenticated"])

        def select(self, mailbox):
            assert mailbox == "INBOX"
            return ("OK", [b"1"])

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return ("OK", [b"101"])
            if cmd == "FETCH":
                return ("OK", [(b"101 (BODY[])", raw_email)])
            return ("BAD", [])

        def logout(self):
            self.logged_out = True
            return ("BYE", [])

    adapter = OutlookGraphAdapter(http_request=fake_http, imap_factory=FakeImap)
    handle = adapter.create_mailbox(
        email="fallback@hotmail.com",
        options={
            "client_id": "cid_fb",
            "refresh_token": "rt_fb",
            "token_url": "https://login.mock.test/consumers/oauth2/v2.0/token",
            "graph_base": "https://graph.mock.test/v1.0",
        },
    )
    msgs = adapter.fetch_messages(handle, since_ts=1796000000.0)
    assert len(msgs) == 1
    assert msgs[0].id == "imap-fb-1@openai.com"
    assert "615243" in msgs[0].text
    assert auth_payloads == [b"user=fallback@hotmail.com\x01auth=Bearer imap_xoauth_token_2\x01\x01"]


# ---------------------------------------------------------------------------
# 4. Local sink: Mailpit list/detail + MailHog list/detail + auto fallback
# ---------------------------------------------------------------------------


def test_local_sink_mailpit_search_detail_and_basic_auth():
    calls: list[tuple[str, str]] = []

    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        calls.append((method, url))
        expected_auth = "Basic " + base64.b64encode(b"dev:sinkpw").decode()
        assert headers["Authorization"] == expected_auth
        if url == "http://127.0.0.1:8025/api/v1/search":
            assert params["query"] == "to:sinkuser@local.test"
            return _json_resp(
                200,
                {
                    "messages": [
                        {
                            "ID": "mp_msg_1",
                            "From": {"Address": "noreply@openai.com", "Name": "OpenAI"},
                            "To": [{"Address": "sinkuser@local.test"}],
                            "Subject": "ChatGPT code",
                            "Created": "2026-11-30T15:00:00Z",
                            "Snippet": "Your code is ...",
                        }
                    ]
                },
            )
        if url == "http://127.0.0.1:8025/api/v1/message/mp_msg_1":
            return _json_resp(
                200,
                {
                    "ID": "mp_msg_1",
                    "From": {"Address": "noreply@openai.com", "Name": "OpenAI"},
                    "To": [{"Address": "sinkuser@local.test"}],
                    "Subject": "ChatGPT code",
                    "Text": "Your verification code is 319842.",
                    "HTML": "<p>Your verification code is <b>319842</b>.</p>",
                    "Date": "Mon, 30 Nov 2026 15:00:00 +0000",
                },
            )
        raise AssertionError(f"Unexpected {method} {url}")

    adapter = LocalSinkAdapter(http_request=fake_http, sink_type="mailpit", name="mailpit")
    handle = adapter.create_mailbox(
        email="sinkuser@local.test",
        options={"api_base": "http://127.0.0.1:8025", "basic_auth": "dev:sinkpw"},
    )
    msgs = adapter.fetch_messages(handle, options={"basic_auth": "dev:sinkpw"}, since_ts=1796000000.0)
    assert len(msgs) == 1
    assert msgs[0].id == "mp_msg_1"
    assert "319842" in msgs[0].text
    assert ("GET", "http://127.0.0.1:8025/api/v1/message/mp_msg_1") in calls


def test_local_sink_mailhog_auto_fallback():
    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        if url.endswith("/api/v1/search"):
            return HttpResponse(status_code=404, text="not found")
        if url.endswith("/api/v2/search"):
            assert params["kind"] == "to"
            assert params["query"] == "hog@local.test"
            return _json_resp(
                200,
                {
                    "items": [
                        {
                            "ID": "hog_msg_7",
                            "From": {"Mailbox": "noreply", "Domain": "openai.com"},
                            "To": [{"Mailbox": "hog", "Domain": "local.test"}],
                            "Created": "2026-11-30T15:10:00Z",
                            "Content": {
                                "Headers": {
                                    "From": ["OpenAI <noreply@openai.com>"],
                                    "To": ["hog@local.test"],
                                    "Subject": ["Your OpenAI verification code"],
                                },
                                "Body": "fallback raw",
                            },
                            "MIME": {
                                "Parts": [
                                    {
                                        "Headers": {"Content-Type": ["text/plain; charset=utf-8"]},
                                        "Body": "Your code is 847261",
                                    },
                                    {
                                        "Headers": {"Content-Type": ["text/html; charset=utf-8"]},
                                        "Body": "<p>Your code is <strong>847261</strong></p>",
                                    },
                                ]
                            },
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected {method} {url}")

    adapter = LocalSinkAdapter(http_request=fake_http, sink_type="auto")
    handle = adapter.create_mailbox(email="hog@local.test", options={"api_base": "http://127.0.0.1:8025"})
    msgs = adapter.fetch_messages(handle, since_ts=1796000000.0)
    assert len(msgs) == 1
    assert msgs[0].id == "hog_msg_7"
    assert "noreply@openai.com" in msgs[0].sender
    assert "847261" in msgs[0].text
    assert "<strong>847261</strong>" in msgs[0].html


# ---------------------------------------------------------------------------
# 5. TempMail.lol: create + inbox polling (ms epoch timestamp + expired)
# ---------------------------------------------------------------------------


def test_tempmail_lol_create_and_fetch_messages():
    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        if method == "POST" and url == "https://tempmail.mock.test/v2/inbox/create":
            assert json_body.get("domain") == "custom.lol"
            assert json_body.get("prefix") == "alice"
            return _json_resp(200, {"address": "alice123@custom.lol", "token": "tml_tok_abc"})
        if method == "GET" and url == "https://tempmail.mock.test/v2/inbox":
            assert params == {"token": "tml_tok_abc"}
            return _json_resp(
                200,
                {
                    "expired": False,
                    "emails": [
                        {
                            "from": "noreply@openai.com",
                            "to": "alice123@custom.lol",
                            "subject": "Verification code",
                            "body": "Use code 519283 to sign up.",
                            "html": "<p>Use code <b>519283</b></p>",
                            "date": 1796050000000,  # epoch milliseconds
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected {method} {url}")

    adapter = TempMailLolAdapter(http_request=fake_http)
    handle = adapter.create_mailbox(
        email="alice@custom.lol",
        options={"api_base": "https://tempmail.mock.test/v2", "domain": "custom.lol"},
    )
    assert handle.email == "alice123@custom.lol"
    assert handle.token == "tml_tok_abc"

    msgs = adapter.fetch_messages(handle, since_ts=1796000000.0)
    assert len(msgs) == 1
    assert msgs[0].received_at == pytest.approx(1796050000.0)
    assert "519283" in msgs[0].text
    assert msgs[0].id  # synthetic deterministic ID populated


# ---------------------------------------------------------------------------
# 6. MoEmail: config domain lookup + generate + list + detail
# ---------------------------------------------------------------------------


def test_moemail_create_list_and_detail(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_http(method, url, *, headers=None, params=None, json_body=None, data=None, timeout=15.0, proxy=""):
        calls.append((method, url))
        assert headers["X-API-Key"] == "moe_secret_key"
        if method == "GET" and url == "https://moemail.mock.test/api/config":
            return _json_resp(200, {"emailDomains": "moe.example.org,alt.example.org"})
        if method == "POST" and url == "https://moemail.mock.test/api/emails/generate":
            assert json_body["domain"] == "moe.example.org"
            return _json_resp(200, {"id": "em_uuid_1", "email": f"{json_body['name']}@moe.example.org"})
        if method == "GET" and url == "https://moemail.mock.test/api/emails/em_uuid_1":
            return _json_resp(
                200,
                {
                    "messages": [
                        {
                            "id": "m_detail_1",
                            "from_address": "noreply@openai.com",
                            "subject": "Your ChatGPT code",
                            "received_at": "2026-11-30T16:00:00Z",
                        }
                    ]
                },
            )
        if method == "GET" and url == "https://moemail.mock.test/api/emails/em_uuid_1/m_detail_1":
            return _json_resp(
                200,
                {
                    "message": {
                        "id": "m_detail_1",
                        "from_address": "noreply@openai.com",
                        "to_address": "tester@moe.example.org",
                        "subject": "Your ChatGPT code",
                        "content": "Your OpenAI code is 204918.",
                        "html": "<p>204918</p>",
                        "received_at": "2026-11-30T16:00:00Z",
                    }
                },
            )
        raise AssertionError(f"Unexpected {method} {url}")

    monkeypatch.setenv("PAYRAIL_MOEMAIL_API_BASE", "https://moemail.mock.test")
    monkeypatch.setenv("PAYRAIL_MOEMAIL_API_KEY", "moe_secret_key")

    adapter = MoEmailAdapter(http_request=fake_http)
    handle = adapter.create_mailbox(options={"prefix": "tester"})
    assert handle.account_id == "em_uuid_1"
    assert handle.email.endswith("@moe.example.org")

    msgs = adapter.fetch_messages(handle, since_ts=1796000000.0)
    assert len(msgs) == 1
    assert msgs[0].id == "m_detail_1"
    assert "204918" in msgs[0].text
    assert ("GET", "https://moemail.mock.test/api/emails/em_uuid_1/m_detail_1") in calls


# ---------------------------------------------------------------------------
# 7. account_factory dispatch seam + backward compatibility
# ---------------------------------------------------------------------------


def test_account_factory_dispatch_seam_provisions_and_fetches_via_adapter(monkeypatch):
    class StubAdapter:
        name = "stub_mail"

        def __init__(self):
            self.created_with = None
            self.fetched_handles: list[MailboxHandle] = []

        def create_mailbox(self, *, email="", options=None):
            self.created_with = (email, dict(options or {}))
            return MailboxHandle(provider=self.name, email="auto@stub.test", token="stub_tok")

        def fetch_messages(self, handle, *, since_ts=0.0, options=None, timeout=15.0):
            self.fetched_handles.append(handle)
            return [
                NormalizedMessage(
                    id="seen-1",
                    sender="noreply@openai.com",
                    recipient="auto@stub.test",
                    subject="Old code 111111",
                    text="Your code is 111111",
                    received_at=since_ts + 5,
                ),
                NormalizedMessage(
                    id="fresh-2",
                    sender="noreply@openai.com",
                    recipient="auto@stub.test",
                    subject="Fresh code",
                    text="Your ChatGPT verification code is 774411.",
                    received_at=since_ts + 10,
                ),
            ]

    stub = StubAdapter()
    monkeypatch.setattr(account_factory, "get_adapter", lambda name: stub if name == "stub_mail" else None)

    cfg = MailConfig(
        mode="api",
        api_provider="stub_mail",
        seen_message_ids=("seen-1",),
        sender_contains="openai.com",
        provider_options={"domain": "stub.test"},
    )
    handle = provision_mailbox_if_needed(cfg, "")
    assert handle is not None
    assert handle.email == "auto@stub.test"
    assert stub.created_with == ("", {"domain": "stub.test", "imap_port": 993, "imap_mailbox": "INBOX"})

    code = wait_for_otp(cfg, handle.email, since_ts=1796000000.0, handle=handle)
    assert code == "774411"
    assert stub.fetched_handles == [handle]


def test_account_factory_preserves_generic_fetch_otp_api_when_unregistered(monkeypatch):
    seen: list[str] = []

    class FakeSession:
        def post(self, url, headers=None, data=None, timeout=15):
            seen.append(url)
            return SimpleNamespace(status_code=200, text=json.dumps({"code": "123789"}))

        def close(self):
            pass

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", lambda *a, **kw: FakeSession())

    cfg = MailConfig(mode="api", api_url="https://hook.example.com/otp", api_provider="generic")
    assert provision_mailbox_if_needed(cfg, "a@b.com") is None
    assert fetch_otp_api(cfg, "a@b.com") == "123789"
    assert seen == ["https://hook.example.com/otp"]


def test_register_account_provisions_email_from_registered_adapter(monkeypatch):
    expected_token = (
        base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).rstrip(b"=").decode()
        + "."
        + base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode()).rstrip(b"=").decode()
        + ".sig"
    )
    wait_calls: list[dict] = []

    class FakeResp:
        def __init__(self, status_code=200, *, json_data=None, text="", headers=None, url=""):
            self.status_code = status_code
            self._json = json_data
            self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
            self.headers = headers or {}
            self.url = url

        def json(self):
            return self._json if self._json is not None else json.loads(self.text or "{}")

    class FakeSession:
        def __init__(self, *a, **kw):
            self.headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0"}

        def get(self, url, headers=None, proxies=None, timeout=20, allow_redirects=True):
            if url.endswith("/api/auth/csrf"):
                return FakeResp(200, json_data={"csrfToken": "csrf_1"}, url=url)
            if "oauth/authorize" in url:
                return FakeResp(200, text="otp", url="https://auth.openai.com/create-account/check-email")
            if url.endswith("/api/auth/session"):
                return FakeResp(200, json_data={"accessToken": expected_token, "sessionToken": "st_1"}, url=url)
            return FakeResp(200, text="ok", url=url)

        def post(self, url, headers=None, json=None, data=None, proxies=None, timeout=25, allow_redirects=True):
            if url.endswith("/api/auth/signin/openai"):
                return FakeResp(200, json_data={"url": "https://auth.openai.com/oauth/authorize?state=s1"}, url=url)
            if url.endswith("/api/accounts/passwordless/send-otp"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/email-otp/validate"):
                return FakeResp(200, json_data={"ok": True}, url=url)
            if url.endswith("/api/accounts/create_account"):
                return FakeResp(
                    200,
                    json_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=cb1"},
                    url=url,
                )
            raise AssertionError(f"Unexpected POST {url}")

        def close(self):
            pass

    class ProvisionAdapter:
        name = "prov_test"

        def create_mailbox(self, *, email="", options=None):
            return MailboxHandle(provider="prov_test", email="provisioned@demo.tm", token="tok_prov")

        def fetch_messages(self, handle, *, since_ts=0.0, options=None, timeout=15.0):
            return [NormalizedMessage(id="m1", text="Your code is 654987", received_at=since_ts + 1)]

    import curl_cffi.requests as curl_requests

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    monkeypatch.setattr(account_factory, "get_adapter", lambda name: ProvisionAdapter() if name == "prov_test" else None)
    monkeypatch.setattr(account_factory, "_sentinel_context", lambda *a, **kw: {
        "token": "", "so_token": "", "oai_sc": "", "headers": {},
        "flow": kw.get("flow", ""), "page_url": kw.get("page_url", ""),
    })

    orig_wait = account_factory.wait_for_otp

    def spy_wait(mail_cfg, email, *, since_ts, step=None, handle=None):
        wait_calls.append({"email": email, "handle": handle})
        return orig_wait(mail_cfg, email, since_ts=since_ts, step=step, handle=handle)

    monkeypatch.setattr(account_factory, "wait_for_otp", spy_wait)

    res = register_account(
        RegistrationConfig(
            email="",
            proxy="http://proxy.local:8080",
            mail=MailConfig(mode="api", api_provider="prov_test"),
        )
    )
    assert res["success"] is True
    assert res["email"] == "provisioned@demo.tm"
    assert len(wait_calls) == 1
    assert wait_calls[0]["handle"].token == "tok_prov"


# ---------------------------------------------------------------------------
# 8. CLI scripts/create_account.py & FastAPI AccountCreateBody wiring
# ---------------------------------------------------------------------------


def test_cli_create_account_wires_provider_options_and_flags(monkeypatch, capsys):
    script_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "scripts", "create_account.py")
    )
    spec = importlib.util.spec_from_file_location("create_account_cli_mod", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    captured: dict = {}

    def fake_register(cfg, *, step=None):
        captured["cfg"] = cfg
        return {
            "success": True,
            "email": cfg.email or "provisioned@mail.example.dev",
            "password": "pw",
            "access_token": "tok_cli_123",
            "session_token": "sess_1",
        }

    monkeypatch.setattr(mod, "register_account", fake_register)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "create_account.py",
            "--proxy", "http://proxy.local:8080",
            "--otp-mode", "api",
            "--otp-provider", "cfworker",
            "--provider-options-json", '{"prefix":"bot","custom_auth":"ca_1"}',
            "--mail-api-base", "https://worker.example.dev",
            "--mail-domain", "mail.example.dev",
            "--mail-admin-token", "adm_1",
            "--mail-refresh-token", "rt_1",
            "--mail-client-id", "cid_1",
            "--mail-basic-auth", "u:p",
            "--mail-mailbox-token", "mb_tok_1",
        ],
    )
    rc = mod.main()
    assert rc == 0
    opts = captured["cfg"].mail.provider_options
    assert opts["prefix"] == "bot"
    assert opts["custom_auth"] == "ca_1"
    assert opts["api_base"] == "https://worker.example.dev"
    assert opts["domain"] == "mail.example.dev"
    assert opts["admin_token"] == "adm_1"
    assert opts["refresh_token"] == "rt_1"
    assert opts["client_id"] == "cid_1"
    assert opts["basic_auth"] == "u:p"
    assert opts["mailbox_token"] == "mb_tok_1"
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is True


def test_fastapi_account_create_body_accepts_provider_options_and_fields():
    from api_python.main import AccountCreateBody

    body = AccountCreateBody(
        email="",
        otp_mode="api",
        otp_provider="outlook_graph",
        provider_options={"tenant": "consumers"},
        mail_api_base="https://graph.microsoft.com/v1.0",
        mail_domain="outlook.com",
        mail_admin_token="adm_x",
        mail_refresh_token="rt_x",
        mail_client_id="cid_x",
        mail_basic_auth="user:pass",
        mail_mailbox_token="tok_x",
    )
    assert body.provider_options == {"tenant": "consumers"}
    assert body.mail_api_base == "https://graph.microsoft.com/v1.0"
    assert body.mail_domain == "outlook.com"
    assert body.mail_admin_token == "adm_x"
    assert body.mail_refresh_token == "rt_x"
    assert body.mail_client_id == "cid_x"
    assert body.mail_basic_auth == "user:pass"
    assert body.mail_mailbox_token == "tok_x"
