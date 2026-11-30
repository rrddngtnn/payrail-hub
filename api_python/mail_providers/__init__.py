"""Pluggable mailbox provider registry and leaf adapters."""
from __future__ import annotations

from .base import (
    HttpRequestFn,
    HttpResponse,
    MailboxAdapter,
    MailboxHandle,
    NormalizedMessage,
    default_http_request,
    get_adapter,
    is_registered_adapter,
    list_adapters,
    register_adapter,
)
from .cfworker import CfWorkerAdapter
from .local_sink import LocalSinkAdapter
from .mailtm import MailTmAdapter
from .moemail import MoEmailAdapter
from .outlook_graph import OutlookGraphAdapter
from .tempmail_lol import TempMailLolAdapter


def _register_builtin_adapters() -> None:
    register_adapter(MailTmAdapter(), aliases=("mail.tm", "mailgw", "mail.gw"))
    register_adapter(TempMailLolAdapter(), aliases=("tempmail.lol", "tempmail-lol"))
    register_adapter(CfWorkerAdapter(), aliases=("cf_worker", "cf-worker", "cloudflare_worker"))
    register_adapter(OutlookGraphAdapter(), aliases=("outlook", "hotmail", "ms_graph", "graph"))
    register_adapter(LocalSinkAdapter(sink_type="auto", name="local_sink"), aliases=("local-sink", "smtp_sink"))
    register_adapter(LocalSinkAdapter(sink_type="mailpit", name="mailpit"))
    register_adapter(LocalSinkAdapter(sink_type="mailhog", name="mailhog"))
    register_adapter(MoEmailAdapter(), aliases=("moe_mail", "moe-mail"))


_register_builtin_adapters()

__all__ = [
    "CfWorkerAdapter",
    "HttpRequestFn",
    "HttpResponse",
    "LocalSinkAdapter",
    "MailTmAdapter",
    "MailboxAdapter",
    "MailboxHandle",
    "MoEmailAdapter",
    "NormalizedMessage",
    "OutlookGraphAdapter",
    "TempMailLolAdapter",
    "default_http_request",
    "get_adapter",
    "is_registered_adapter",
    "list_adapters",
    "register_adapter",
]
