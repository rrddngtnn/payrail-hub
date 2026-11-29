from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "api_python"))

from account_factory import MailConfig, RegistrationConfig, register_account  # noqa: E402
from upi_link_service import resolve_rail_proxy  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a ChatGPT account and capture its accessToken")
    parser.add_argument("--email", required=True)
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
            parsed = json.loads(args.otp_query_json)
        except json.JSONDecodeError as exc:
            print(f"ERROR: invalid --otp-query-json: {exc}", file=sys.stderr)
            return 1
        if not isinstance(parsed, dict):
            print("ERROR: --otp-query-json must be a JSON object", file=sys.stderr)
            return 1
        for key, val in parsed.items():
            if val is None:
                continue
            if isinstance(val, bool):
                query_params[str(key)] = "true" if val else "false"
            else:
                query_params[str(key)] = str(val)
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
