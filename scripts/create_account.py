from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "api_python"))

from account_factory import MailConfig, RegistrationConfig, register_account  # noqa: E402
from proxy_routing import resolve_rail_proxy  # noqa: E402


def _parse_json_object(raw: str, flag_name: str) -> dict[str, str]:
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must be a JSON object")
    out: dict[str, str] = {}
    for key, val in parsed.items():
        if val is None:
            continue
        if isinstance(val, bool):
            out[str(key)] = "true" if val else "false"
        else:
            out[str(key)] = str(val)
    return out


def _parse_provider_options_by_provider(raw: str, flag_name: str) -> dict[str, dict[str, Any]]:
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must be a JSON object keyed by provider")
    out: dict[str, dict[str, Any]] = {}
    for provider_key, opts in parsed.items():
        norm_provider = str(provider_key or "").strip().lower()
        if not norm_provider:
            raise ValueError(f"{flag_name} contains an empty provider key")
        if not isinstance(opts, dict):
            raise ValueError(f"{flag_name}[{provider_key!r}] must be a JSON object")
        out[norm_provider] = {
            str(k).strip(): v
            for k, v in opts.items()
            if str(k).strip() and v is not None
        }
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a ChatGPT account and capture its accessToken")
    parser.add_argument("--email", default="", help="required unless mailbox adapter provisions one")
    parser.add_argument("--password", default="", help="empty = generated")
    parser.add_argument("--proxy", default="")
    parser.add_argument("--region", default="ID")
    parser.add_argument("--otp-mode", default="manual", choices=("manual", "api", "imap"))
    parser.add_argument("--otp", default="", help="6-digit code for manual mode")
    parser.add_argument("--otp-api-url", default="")
    parser.add_argument("--otp-api-method", default="POST")
    parser.add_argument("--otp-api-key", default="")
    parser.add_argument("--otp-provider", default="generic")
    parser.add_argument("--otp-query-json", default="", help='JSON object of extra query params, e.g. {"after":"..."}')
    parser.add_argument("--otp-keyword", default="")
    parser.add_argument("--otp-wait-ms", type=int, default=0)
    parser.add_argument("--provider-options-json", default="", help="JSON object of mailbox provider options")
    parser.add_argument("--mail-providers", action="append", default=[], help="Ordered mailbox provider fallback list (repeat or comma-separate)")
    parser.add_argument("--mail-provider-options-json", default="", help="JSON object of per-provider mailbox options keyed by provider")
    parser.add_argument("--otp-resend-path", default="", help="Opt-in OTP resend endpoint path (disabled by default)")
    parser.add_argument("--otp-resend-method", default="POST", help="HTTP method for opt-in OTP resend endpoint")
    parser.add_argument("--otp-resend-body-json", default="", help="Optional JSON object or string body template for opt-in OTP resend")
    parser.add_argument("--mail-api-base", "--api-base", dest="mail_api_base", default="", help="Base URL for mailbox provider adapter")
    parser.add_argument("--mail-domain", "--domain", dest="mail_domain", default="", help="Mailbox domain for provider provisioning")
    parser.add_argument("--mail-admin-token", "--admin-token", dest="mail_admin_token", default="", help="Admin auth token for self-hosted mailbox adapters")
    parser.add_argument("--mail-refresh-token", "--refresh-token", dest="mail_refresh_token", default="", help="OAuth2 refresh token (e.g. outlook_graph)")
    parser.add_argument("--mail-client-id", "--client-id", dest="mail_client_id", default="", help="OAuth2 client_id (e.g. outlook_graph)")
    parser.add_argument("--mail-basic-auth", "--basic-auth", dest="mail_basic_auth", default="", help="Basic auth credentials user:pass (e.g. local_sink)")
    parser.add_argument("--mail-mailbox-token", "--mailbox-token", dest="mail_mailbox_token", default="", help="Pre-issued mailbox JWT/bearer/inbox token")
    parser.add_argument("--exclude-otp", action="append", default=[])
    parser.add_argument("--seen-message-id", action="append", default=[])
    parser.add_argument("--baseline-code", default="")
    parser.add_argument("--sender-contains", default="")
    parser.add_argument("--recipient-contains", default="")
    parser.add_argument("--otp-validate-flow", default="authorize_continue")
    parser.add_argument("--document-navigation-id", default="")
    parser.add_argument("--cookie-stable-id", default="")
    parser.add_argument("--cookie-obi", default="")
    parser.add_argument("--cookie-rg-context", default="")
    parser.add_argument("--cookie-iss-context", default="")
    parser.add_argument("--cf-clearance", default="")
    parser.add_argument("--cf-bm", default="")
    parser.add_argument("--cfuvid", default="")
    parser.add_argument("--cflb", default="")
    parser.add_argument("--imap-host", default="")
    parser.add_argument("--imap-port", type=int, default=993)
    parser.add_argument("--imap-user", default="")
    parser.add_argument("--imap-password", default="")
    parser.add_argument("--imap-mailbox", default="INBOX")
    parser.add_argument("--otp-timeout", type=float, default=90.0)
    parser.add_argument("--name", default="")
    parser.add_argument("--birthdate", default="1994-05-20")
    parser.add_argument("--promo-check", action="store_true", help="check promos after creation")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    proxy = args.proxy.strip() or resolve_rail_proxy("gopay")
    if not proxy:
        print("ERROR: proxy is required (--proxy or PAYRAIL_PROXY)", file=sys.stderr)
        return 1

    query_params: dict[str, str] = {}
    if args.otp_query_json.strip():
        try:
            query_params = _parse_json_object(args.otp_query_json, "--otp-query-json")
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"ERROR: invalid --otp-query-json: {exc}", file=sys.stderr)
            return 1
    provider_options: dict[str, str] = {}
    if args.provider_options_json.strip():
        try:
            provider_options = _parse_json_object(args.provider_options_json, "--provider-options-json")
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"ERROR: invalid --provider-options-json: {exc}", file=sys.stderr)
            return 1
    for opt_key, raw_val in (
        ("api_base", args.mail_api_base),
        ("domain", args.mail_domain),
        ("admin_token", args.mail_admin_token),
        ("refresh_token", args.mail_refresh_token),
        ("client_id", args.mail_client_id),
        ("basic_auth", args.mail_basic_auth),
        ("mailbox_token", args.mail_mailbox_token),
    ):
        val = str(raw_val or "").strip()
        if val:
            provider_options[opt_key] = val
    provider_options_by_provider: dict[str, dict[str, Any]] = {}
    if args.mail_provider_options_json.strip():
        try:
            provider_options_by_provider = _parse_provider_options_by_provider(
                args.mail_provider_options_json,
                "--mail-provider-options-json",
            )
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"ERROR: invalid --mail-provider-options-json: {exc}", file=sys.stderr)
            return 1
    mail_providers = tuple(
        item.strip().lower()
        for raw_entry in (args.mail_providers or [])
        for item in str(raw_entry or "").split(",")
        if item.strip()
    )
    resend_body_template: dict[str, Any] | str | None = None
    if args.otp_resend_body_json.strip():
        raw_resend_body = args.otp_resend_body_json.strip()
        try:
            parsed_resend = json.loads(raw_resend_body)
            resend_body_template = parsed_resend if isinstance(parsed_resend, dict) else raw_resend_body
        except json.JSONDecodeError:
            resend_body_template = raw_resend_body
    if int(args.otp_wait_ms or 0) < 0:
        print("ERROR: --otp-wait-ms must be non-negative", file=sys.stderr)
        return 1

    mail = MailConfig(
        mode=args.otp_mode,
        otp=args.otp,
        api_url=args.otp_api_url,
        api_method=args.otp_api_method,
        api_key=args.otp_api_key,
        api_provider=args.otp_provider,
        api_query_params=query_params,
        api_keyword=args.otp_keyword,
        api_wait_ms=int(args.otp_wait_ms or 0),
        excluded_otps=tuple(x for x in args.exclude_otp if x),
        seen_message_ids=tuple(x for x in args.seen_message_id if x),
        baseline_code=args.baseline_code,
        sender_contains=args.sender_contains,
        recipient_contains=args.recipient_contains,
        imap_host=args.imap_host,
        imap_port=args.imap_port,
        imap_user=args.imap_user,
        imap_password=args.imap_password,
        imap_mailbox=args.imap_mailbox,
        timeout=args.otp_timeout,
        provider_options=provider_options,
        providers=mail_providers,
        provider_options_by_provider=provider_options_by_provider,
        resend_path=args.otp_resend_path.strip(),
        resend_method=args.otp_resend_method.strip().upper() or "POST",
        resend_body_template=resend_body_template,
    )
    cfg = RegistrationConfig(
        email=args.email.strip(),
        password=args.password,
        proxy=proxy,
        region=args.region,
        mail=mail,
        name=args.name,
        birthdate=args.birthdate,
        otp_validate_flow=args.otp_validate_flow,
        document_navigation_id=args.document_navigation_id,
        cookie_stable_id=args.cookie_stable_id,
        cookie_obi=args.cookie_obi,
        cookie_rg_context=args.cookie_rg_context,
        cookie_iss_context=args.cookie_iss_context,
        cf_clearance=args.cf_clearance,
        cf_bm=args.cf_bm,
        cfuvid=args.cfuvid,
        cflb=args.cflb,
    )

    def on_step(name: str, status: str, detail: str) -> None:
        if args.verbose:
            print(f"  [{status}] {name}: {detail}", flush=True)

    try:
        result = register_account(cfg, step=on_step)
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 2

    out = {
        "success": result["success"],
        "email": result["email"],
        "password": result["password"],
        "access_token": result["access_token"],
        "session_token_present": bool(result.get("session_token")),
    }
    if args.promo_check:
        from precheck import check_promos_sync

        out["promos"] = check_promos_sync(result["access_token"], [], proxy).get("promos", [])
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
