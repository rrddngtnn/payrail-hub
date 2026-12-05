from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import config as app_config
from .db import cleanup_database, get_primary_db, init_database
from .precheck import (
    DEFAULT_COUPON as PRECHECK_DEFAULT_COUPON,
    check_promos_sync,
    precheck_account_sync,
    resolve_default_coupon,
)
from .account_factory import MailConfig, RegistrationConfig, register_account
from .rail_specs import SPECS, build_custom_spec, get_spec
from .rails import RAILS, bootstrap_default_rails, get_rail
from .portal_tools_service import sanitize_upi_extract_message
from .security import (
    clear_login_attempts,
    configured_password_hash,
    current_user,
    issue_csrf,
    login_allowed,
    require_csrf,
    require_user,
    verify_password,
)
from .upi_link_admin_service import (
    _mask_proxy,
    get_upi_link_submit_override,
    list_upi_link_records,
    set_upi_link_submit_override,
)
from .job_queue import recover_stale_upi_records
from .proxy_routing import (
    resolve_rail_proxy,
    resolve_upi_promotion_proxy,
    resolve_upi_proxy,
)
from .upi_link_service import (
    get_upi_link_status,
    start_rail_extract,
)


ROOT = Path(os.environ.get("VERIFY_APP_ROOT") or Path(__file__).resolve().parents[1])
BASE_PATH = app_config.base_path()
RETENTION_DAYS = app_config.retention_days()
HOURLY_LIMIT = app_config.hourly_limit()
SECRET_KEY = app_config.secret_key()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class LoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=512)


def _default_rail_id() -> str:
    return str(os.environ.get("PAYRAIL_DEFAULT_RAIL", "") or "").strip().lower()


class ExtractBody(BaseModel):
    access_token: str = Field(min_length=20, max_length=200_000)
    rail: str | None = Field(default=None, min_length=1, max_length=32)
    proxy: str | None = Field(default=None, max_length=512)
    promotion_proxy: str | None = Field(default=None, max_length=512)
    country: str | None = Field(default=None, max_length=8)
    currency: str | None = Field(default=None, max_length=8)
    payment_method_type: str | None = Field(default=None, max_length=64)
    custom_method_id: str | None = Field(default=None, max_length=128)
    plan_name: str | None = Field(default=None, max_length=64)
    promo_campaign_id: str | None = Field(default=None, max_length=128)
    promotion_region: str | None = Field(default=None, max_length=16)
    amount_max: int | str | None = None
    checkout_ui_mode: str | None = Field(default=None, max_length=16)
    return_url_host: str | None = Field(default=None, max_length=128)
    pool_keep: int | None = Field(default=None, ge=0, le=50)
    pool_max: int | None = Field(default=None, ge=0, le=2000)
    stripe_js_checksum: str | None = Field(default=None, max_length=2048)
    stripe_rv_timestamp: str | None = Field(default=None, max_length=2048)
    stripe_version: str | None = Field(default=None, max_length=256)
    stripe_proxy: str | None = Field(default=None, max_length=512)
    direct_stripe: bool | None = None
    allow_direct: bool | None = None
    promo_code: str | None = Field(default=None, max_length=256)
    workspace_name: str | None = Field(default=None, max_length=256)
    seat_quantity: int | None = Field(default=None, ge=1, le=1000)
    price_interval: str | None = Field(default=None, max_length=32)
    stripe_runtime_version: str | None = Field(default=None, max_length=64)
    attestation: str | None = Field(default=None, max_length=4096)
    billing: dict[str, str] | None = None
    url_patterns: list[str] | None = None

    def to_options(self) -> dict:
        data = self.model_dump(exclude={"access_token", "rail"}, exclude_none=True)
        return {k: v for k, v in data.items() if v != ""}


class ModeBody(BaseModel):
    mode: str


class PrecheckBody(BaseModel):
    access_token: str = Field(min_length=20, max_length=200_000)
    rail: str | None = Field(default=None, max_length=32)
    coupon: str | None = Field(default=None, max_length=128)
    promoId: str | None = Field(default=None, max_length=128)
    proxy: str | None = Field(default=None, max_length=512)


class MultiPromoBody(BaseModel):
    access_token: str = Field(min_length=20, max_length=200_000)
    proxy: str | None = Field(default=None, max_length=512)
    coupons: list[str] = Field(default_factory=list, max_length=16)


class AccountCreateBody(BaseModel):
    email: str = Field(default="", max_length=320)
    password: str = Field(default="", max_length=256)
    proxy: str = Field(default="", max_length=512)
    region: str = Field(default="ID", max_length=8)
    otp_mode: str = Field(default="manual", max_length=16)
    otp: str = Field(default="", max_length=32)
    otp_api_url: str = Field(default="", max_length=512)
    otp_api_method: str = Field(default="POST", max_length=8)
    otp_api_key: str = Field(default="", max_length=256)
    otp_provider: str = Field(default="generic", max_length=32)
    otp_query_params: dict[str, str] | None = Field(default=None, max_length=32)
    otp_keyword: str = Field(default="", max_length=128)
    otp_wait_ms: int = Field(default=0, ge=0, le=60000)
    provider_options: dict[str, str] | None = Field(default=None, max_length=32)
    mail_providers: list[str] = Field(default_factory=list, max_length=16)
    mail_provider_options_json: str | dict[str, dict[str, Any]] | None = Field(default=None)
    mail_api_base: str = Field(default="", max_length=512)
    mail_domain: str = Field(default="", max_length=256)
    mail_admin_token: str = Field(default="", max_length=512)
    mail_refresh_token: str = Field(default="", max_length=2048)
    mail_client_id: str = Field(default="", max_length=256)
    mail_basic_auth: str = Field(default="", max_length=512)
    mail_mailbox_token: str = Field(default="", max_length=2048)
    excluded_otps: list[str] = Field(default_factory=list, max_length=32)
    seen_message_ids: list[str] = Field(default_factory=list, max_length=64)
    baseline_code: str = Field(default="", max_length=16)
    sender_contains: str = Field(default="", max_length=128)
    recipient_contains: str = Field(default="", max_length=128)
    otp_validate_flow: str = Field(default="authorize_continue", max_length=48)
    document_navigation_id: str = Field(default="", max_length=256)
    cookie_stable_id: str = Field(default="", max_length=256)
    cookie_obi: str = Field(default="", max_length=256)
    cookie_rg_context: str = Field(default="", max_length=256)
    cookie_iss_context: str = Field(default="", max_length=256)
    cf_clearance: str = Field(default="", max_length=2048)
    cf_bm: str = Field(default="", max_length=2048)
    cfuvid: str = Field(default="", max_length=2048)
    cflb: str = Field(default="", max_length=2048)
    imap_host: str = Field(default="", max_length=256)
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_user: str = Field(default="", max_length=320)
    imap_password: str = Field(default="", max_length=256)
    imap_mailbox: str = Field(default="INBOX", max_length=128)
    otp_timeout: float = Field(default=90.0, ge=5, le=600)
    name: str = Field(default="", max_length=128)
    birthdate: str = Field(default="1994-05-20", max_length=32)


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        with suppress(Exception):
            await asyncio.to_thread(cleanup_database, RETENTION_DAYS)
            cutoff = time.time() - min(max(RETENTION_DAYS, 1), 3650) * 86400
            for folder in (ROOT / "run-output" / "upi-link-jobs", ROOT / "run-output" / "upi-link-debug"):
                if not folder.exists():
                    continue
                for path in folder.glob("*.json"):
                    if path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if len(SECRET_KEY) < 48:
        raise RuntimeError("PAYRAIL_SECRET_KEY is missing or too short")
    if not configured_password_hash().startswith("pbkdf2_sha256$"):
        raise RuntimeError("PAYRAIL_PASSWORD_HASH is missing or invalid")
    init_database()
    bootstrap_default_rails()
    recover_stale_upi_records(max_age_sec=360)
    cleanup_database(RETENTION_DAYS)
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(
    title="PayRail Hub",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY or "startup-validation-will-reject-this-value",
    session_cookie="payrail_session",
    max_age=8 * 3600,
    path=BASE_PATH or "/",
    same_site="strict",
    https_only=(not app_config.allow_http()),
)
_raw_hosts = app_config.allowed_hosts()
ALLOWED_HOSTS = [h.strip() for h in _raw_hosts.split(",") if h.strip()] or ["localhost", "127.0.0.1"]
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=ALLOWED_HOSTS,
)


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"success": False, "error": str(exc.detail)}, status_code=exc.status_code)


@app.get("/healthz")
async def healthz() -> dict:
    with get_primary_db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"ok": True, "service": "payrail"}


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if current_user(request):
        return RedirectResponse(f"{BASE_PATH}/", status_code=303)
    return templates.TemplateResponse(request=request, name="login.html", context={"base_path": BASE_PATH})


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not current_user(request):
        return RedirectResponse(f"{BASE_PATH}/login", status_code=303)
    csrf = issue_csrf(request)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"base_path": BASE_PATH, "csrf_token": csrf},
    )


@app.post("/api/auth/login")
async def login(request: Request, body: LoginBody):
    client_key = request.client.host if request.client else "unknown"
    if not login_allowed(client_key):
        raise HTTPException(status_code=429, detail="Too many login attempts. Please try again later.")
    expected = configured_password_hash()
    if not expected or not verify_password(body.password, expected):
        await asyncio.sleep(0.35)
        raise HTTPException(status_code=401, detail="Invalid password")
    clear_login_attempts(client_key)
    request.session.clear()
    request.session["user_id"] = "owner"
    csrf = issue_csrf(request)
    return {"success": True, "csrf_token": csrf}


@app.post("/api/auth/logout")
async def logout(request: Request):
    require_user(request)
    require_csrf(request)
    request.session.clear()
    return {"success": True}


def _rail_status_list() -> list[dict]:
    bootstrap_default_rails()
    dedicated_promotion = str(
        os.environ.get("PAYRAIL_PROMOTION_PROXY")
        or os.environ.get("UPI_LINK_PROMOTION_PROXY")
        or ""
    ).strip()
    items: list[dict] = []
    for rail_id in sorted(RAILS):
        spec = SPECS.get(rail_id)
        if not spec:
            items.append({"rail_id": rail_id, "label": rail_id.upper()})
            continue
        proxy = resolve_rail_proxy(rail_id)
        promo_region = spec.resolve_promotion_region()
        promo_proxy = resolve_upi_promotion_proxy(proxy, promotion_region=promo_region) if promo_region else ""
        items.append({
            "rail_id": spec.rail_id,
            "label": spec.display_label(),
            "country": spec.country,
            "currency": spec.currency,
            "payment_method_type": spec.payment_method_type,
            "requires_promotion_proxy": bool(promo_region),
            "promotion_region": promo_region or "",
            "proxy_configured": bool(proxy),
            "promotion_proxy_configured": bool(dedicated_promotion) if promo_region else True,
            "proxy_masked": _mask_proxy(proxy),
            "promotion_proxy_masked": _mask_proxy(promo_proxy) if promo_region else "",
        })
    return items


@app.get("/api/rails")
async def list_rails(request: Request):
    require_user(request)
    return {"success": True, "rails": _rail_status_list()}


@app.get("/api/config")
async def config(request: Request):
    require_user(request)
    rails_list = _rail_status_list()
    upi_entry = next((r for r in rails_list if r.get("rail_id") == "upi"), None)
    return {
        "success": True,
        "mode": get_upi_link_submit_override(),
        "india_proxy_configured": bool(upi_entry.get("proxy_configured")) if upi_entry else False,
        "promotion_proxy_configured": bool(upi_entry.get("promotion_proxy_configured")) if upi_entry else False,
        "india_proxy_masked": str(upi_entry.get("proxy_masked") or "") if upi_entry else "",
        "promotion_proxy_masked": str(upi_entry.get("promotion_proxy_masked") or "") if upi_entry else "",
        "hourly_limit": HOURLY_LIMIT,
        "rails": rails_list,
    }


@app.post("/api/settings/mode")
async def save_mode(request: Request, body: ModeBody):
    require_user(request)
    require_csrf(request)
    try:
        mode = set_upi_link_submit_override(body.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "mode": mode}


def _hourly_usage(user_id: str) -> int:
    with get_primary_db() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM upi_link_extractions
            WHERE user_id = ? AND created_at >= datetime('now', '-1 hour')
            """,
            (user_id,),
        ).fetchone()
    return int(row["cnt"] if row else 0)


@app.post("/api/precheck")
async def precheck(request: Request, body: PrecheckBody):
    require_user(request)
    require_csrf(request)
    proxy = str(body.proxy or "").strip()
    rail_id = str(body.rail or "").strip().lower()
    spec = None
    if rail_id:
        if rail_id not in SPECS:
            raise HTTPException(status_code=400, detail=f"Unsupported rail: {rail_id}")
        spec = get_spec(rail_id)
        if not proxy:
            proxy = resolve_rail_proxy(spec.rail_id, spec=spec)
    explicit_coupon = body.coupon if body.coupon is not None else body.promoId
    if explicit_coupon is not None:
        coupon = str(explicit_coupon).strip()
    elif spec is not None:
        coupon = str(spec.resolve_promo_campaign() or "").strip()
    else:
        coupon = resolve_default_coupon(rail=rail_id)
    result = await asyncio.to_thread(
        precheck_account_sync,
        body.access_token.strip(),
        proxy,
        coupon=coupon,
        rail=rail_id,
        spec=spec,
    )
    return {"success": True, **result}


@app.post("/api/account/promos")
async def account_promos(request: Request, body: MultiPromoBody):
    require_user(request)
    require_csrf(request)
    proxy = str(body.proxy or "").strip()
    if not proxy:
        proxy = resolve_rail_proxy("gopay")
    result = await asyncio.to_thread(
        check_promos_sync,
        body.access_token.strip(),
        body.coupons,
        proxy,
    )
    return result


def _parse_mail_provider_options_json(
    raw: str | dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"mail_provider_options_json must be valid JSON: {exc}") from exc
    elif isinstance(raw, dict):
        parsed = raw
    else:
        raise ValueError("mail_provider_options_json must be a JSON object keyed by provider")
    if not isinstance(parsed, dict):
        raise ValueError("mail_provider_options_json must be a JSON object keyed by provider")
    out: dict[str, dict[str, Any]] = {}
    for provider_key, opts in parsed.items():
        norm_provider = str(provider_key or "").strip().lower()
        if not norm_provider:
            raise ValueError("mail_provider_options_json contains an empty provider key")
        if not isinstance(opts, dict):
            raise ValueError(f"mail_provider_options_json[{provider_key!r}] must be a JSON object")
        out[norm_provider] = {
            str(k).strip(): v
            for k, v in opts.items()
            if str(k).strip() and v is not None
        }
    return out


@app.post("/api/account/create")
async def account_create(request: Request, body: AccountCreateBody):
    require_user(request)
    require_csrf(request)
    proxy = str(body.proxy or "").strip() or resolve_rail_proxy("gopay")
    if not proxy:
        raise HTTPException(status_code=503, detail="Proxy is required for account registration")
    provider_opts: dict[str, str] = {
        str(k).strip(): str(v).strip()
        for k, v in (body.provider_options or {}).items()
        if str(k).strip() and v is not None and str(v).strip() != ""
    }
    for opt_key, raw_val in (
        ("api_base", body.mail_api_base),
        ("domain", body.mail_domain),
        ("admin_token", body.mail_admin_token),
        ("refresh_token", body.mail_refresh_token),
        ("client_id", body.mail_client_id),
        ("basic_auth", body.mail_basic_auth),
        ("mailbox_token", body.mail_mailbox_token),
    ):
        val = str(raw_val or "").strip()
        if val:
            provider_opts[opt_key] = val
    try:
        provider_options_by_provider = _parse_mail_provider_options_json(body.mail_provider_options_json)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    mail_providers = tuple(
        item.strip().lower()
        for raw_entry in (body.mail_providers or [])
        for item in str(raw_entry or "").split(",")
        if item.strip()
    )

    mail = MailConfig(
        mode=body.otp_mode.strip().lower(),
        otp=body.otp.strip(),
        api_url=body.otp_api_url.strip(),
        api_method=body.otp_api_method.strip().upper() or "POST",
        api_key=body.otp_api_key.strip(),
        api_provider=body.otp_provider.strip().lower() or "generic",
        api_query_params=dict(body.otp_query_params or {}),
        api_keyword=body.otp_keyword.strip(),
        api_wait_ms=int(body.otp_wait_ms or 0),
        excluded_otps=tuple(str(x).strip() for x in (body.excluded_otps or []) if str(x).strip()),
        seen_message_ids=tuple(str(x).strip() for x in (body.seen_message_ids or []) if str(x).strip()),
        baseline_code=body.baseline_code.strip(),
        sender_contains=body.sender_contains.strip(),
        recipient_contains=body.recipient_contains.strip(),
        imap_host=body.imap_host.strip(),
        imap_port=body.imap_port,
        imap_user=body.imap_user.strip(),
        imap_password=body.imap_password,
        imap_mailbox=body.imap_mailbox.strip() or "INBOX",
        timeout=float(body.otp_timeout),
        provider_options=provider_opts,
        providers=mail_providers,
        provider_options_by_provider=provider_options_by_provider,
    )
    cfg = RegistrationConfig(
        email=body.email.strip(),
        password=body.password.strip(),
        proxy=proxy,
        region=body.region.strip().upper() or "ID",
        mail=mail,
        name=body.name.strip(),
        birthdate=body.birthdate.strip() or "1994-05-20",
        otp_validate_flow=body.otp_validate_flow.strip() or "authorize_continue",
        document_navigation_id=body.document_navigation_id.strip(),
        cookie_stable_id=body.cookie_stable_id.strip(),
        cookie_obi=body.cookie_obi.strip(),
        cookie_rg_context=body.cookie_rg_context.strip(),
        cookie_iss_context=body.cookie_iss_context.strip(),
        cf_clearance=body.cf_clearance.strip(),
        cf_bm=body.cf_bm.strip(),
        cfuvid=body.cfuvid.strip(),
        cflb=body.cflb.strip(),
    )
    try:
        result = await asyncio.to_thread(register_account, cfg)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, **result}


@app.post("/api/extract")
async def extract(request: Request, body: ExtractBody):
    user_id = require_user(request)
    require_csrf(request)
    if get_upi_link_submit_override() == "offline":
        raise HTTPException(status_code=503, detail="Extraction is under maintenance")
    bootstrap_default_rails()
    rail_id = str(body.rail or _default_rail_id()).strip().lower()
    if not rail_id:
        raise HTTPException(status_code=400, detail="rail is required (or set PAYRAIL_DEFAULT_RAIL)")
    options = body.to_options()
    custom_spec = None
    if rail_id == "custom":
        try:
            custom_spec = build_custom_spec(
                country=str(options.get("country") or ""),
                currency=str(options.get("currency") or ""),
                payment_method_type=str(options.get("payment_method_type") or ""),
                options=options,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        spec = custom_spec
        rail_service = None
    else:
        if rail_id not in RAILS:
            raise HTTPException(status_code=400, detail=f"Unsupported rail: {rail_id}")
        spec = get_spec(rail_id).with_overrides(options)
        rail_service = get_rail(rail_id)

    user_proxy = str(options.get("proxy") or "").strip()
    proxy = user_proxy or resolve_rail_proxy(spec.rail_id, spec=spec)
    if not proxy:
        raise HTTPException(status_code=503, detail=f"Proxy for rail '{rail_id}' is not configured")
    promo_region = spec.resolve_promotion_region()
    if promo_region:
        user_promo_proxy = str(options.get("promotion_proxy") or "").strip()
        dedicated_promotion = user_promo_proxy or str(
            os.environ.get("PAYRAIL_PROMOTION_PROXY")
            or os.environ.get("UPI_LINK_PROMOTION_PROXY")
            or ""
        ).strip()
        promotion = user_promo_proxy or resolve_upi_promotion_proxy(proxy, promotion_region=promo_region)
        if not promotion or not dedicated_promotion:
            raise HTTPException(
                status_code=503,
                detail=f"Promotion proxy ({promo_region}) is not configured for rail '{rail_id}'",
            )
    if _hourly_usage(user_id) >= HOURLY_LIMIT:
        raise HTTPException(status_code=429, detail="Hourly job limit reached")
    raw = body.access_token.strip()
    if not (raw.startswith("{") or raw.startswith("[") or raw.lower().startswith("bearer ") or ("next-auth.session-" in raw and "=" in raw) or raw.count(".") >= 2):
        raise HTTPException(status_code=400, detail="Please paste a Session JSON, cookie export, or valid accessToken")
    if custom_spec is not None:
        result = await asyncio.to_thread(
            start_rail_extract,
            custom_spec.rail_id,
            raw,
            user_id=user_id,
            proxy=proxy,
            spec=custom_spec,
            options=options,
        )
    else:
        result = await asyncio.to_thread(
            rail_service.start_extract,
            raw,
            user_id=user_id,
            proxy=proxy,
            options=options,
        )
    if not result.get("success"):
        error = sanitize_upi_extract_message(result.get("error")) or "Failed to create job"
        raise HTTPException(status_code=400, detail=error)
    return result


@app.get("/api/status")
async def status(request: Request, job_id: str):
    user_id = require_user(request)
    if not re.fullmatch(r"[a-f0-9]{32}", job_id or ""):
        raise HTTPException(status_code=400, detail="Invalid job_id")
    result = get_upi_link_status(job_id, user_id=user_id)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error") or "Job not found")
    return result


@app.get("/api/records")
async def records(request: Request, search: str = "", rail: str = "", limit: int = 80, offset: int = 0):
    require_user(request)
    recover_stale_upi_records(max_age_sec=360)
    return {"success": True, **list_upi_link_records(search=search, rail=rail, limit=limit, offset=offset)}
