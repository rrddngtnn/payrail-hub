"""Rail specifications — per-rail parameters for the extraction engine.

The extraction engine (upi_link_service.py) is region/method parameterized
through these specs. UPI is the reference rail; iDEAL/Pix/GoPay/MoMo
demonstrate the contract for additional locales.

URL patterns are matched case-insensitively against extracted payment
redirects. Stripe generic redirects are included as a fallback because
every rail resolves through the same hosted-redirect flow.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from typing import Any

_UNSET: Any = object()


def _is_disabled_value(raw: Any) -> bool:
    return str(raw or "").strip().lower() in ("none", "off", "0", "false", "unlimited")


@dataclass(frozen=True)
class RailSpec:
    """Parameterization of one local payment rail."""

    rail_id: str
    #: country for checkout + billing identity (ISO alpha-2)
    country: str
    #: currency code (Stripe minor-unit context)
    currency: str
    #: Stripe payment method type offered by this rail
    payment_method_type: str
    #: browser locale sent to Stripe init form
    browser_locale: str
    #: timezone sent to Stripe init form
    timezone: str
    #: env prefix for billing identity overrides (e.g. UPI_BILLING_NAME)
    billing_env_prefix: str
    #: regexes that recognize an extracted payment URL for this rail
    url_patterns: tuple[str, ...] = ()
    #: accept-language for the checkout country client
    accept_language: str = ""
    #: promo campaign (None = no promo step; rail extracts a full-price link)
    promo_campaign_id: str | None = None
    #: promotion region used to apply the promo (None = skip handoff)
    promotion_region: str | None = None
    #: display label for UI/API discovery
    label: str = ""
    #: primary env var holding this rail's egress proxy
    proxy_env_var: str = ""
    #: max allowed Stripe minor-unit amount (None = no ceiling enforced)
    amount_policy_max: int | None = None
    #: optional host rewrite for Stripe confirm return_url (e.g. "pay.openai.com")
    return_url_host: str = ""
    #: optional OAICS custom_payment_method_type_id (defaults to payment_method_type)
    custom_method_id: str = ""
    #: default checkout UI mode ("custom" or "hosted")
    checkout_ui_mode: str = "custom"
    #: optional default checkout plan slug (e.g. "chatgptplusplan")
    plan_name: str = ""
    #: whether promo_campaign_id was explicitly overridden at runtime (bypasses env)
    _promo_explicit: bool = False
    #: whether promotion_region was explicitly overridden at runtime (bypasses env)
    _promo_region_explicit: bool = False
    #: whether amount_policy_max was explicitly overridden at runtime (bypasses env)
    _amount_max_explicit: bool = False
    #: whether return_url_host was explicitly overridden at runtime (bypasses env)
    _return_url_host_explicit: bool = False
    #: whether plan_name was explicitly overridden at runtime (bypasses env)
    _plan_name_explicit: bool = False

    def display_label(self) -> str:
        return self.label or self.rail_id.upper()

    def resolve_promo_campaign(self) -> str | None:
        if self._promo_explicit:
            return self.promo_campaign_id
        for key in (f"PAYRAIL_PROMO_{self.rail_id.upper()}", "PAYRAIL_PROMO"):
            env_val = os.environ.get(key, "").strip()
            if env_val:
                return None if _is_disabled_value(env_val) else env_val
        return self.promo_campaign_id

    def resolve_promotion_region(self) -> str | None:
        if self._promo_region_explicit:
            return self.promotion_region if self.resolve_promo_campaign() else None
        for key in (f"PAYRAIL_PROMO_REGION_{self.rail_id.upper()}", "PAYRAIL_PROMO_REGION"):
            env_val = os.environ.get(key, "").strip()
            if env_val:
                return None if _is_disabled_value(env_val) else env_val.upper()
        return self.promotion_region if self.resolve_promo_campaign() else None

    def resolve_amount_max(self) -> int | None:
        if self._amount_max_explicit:
            return self.amount_policy_max
        for key in (f"PAYRAIL_AMOUNT_MAX_{self.rail_id.upper()}", "PAYRAIL_AMOUNT_MAX"):
            raw = os.environ.get(key, "").strip()
            if raw:
                if _is_disabled_value(raw):
                    return None
                try:
                    return int(raw)
                except ValueError:
                    pass
        return self.amount_policy_max

    def resolve_return_url_host(self, override: str = "") -> str:
        val = str(override or "").strip()
        if val:
            return "" if _is_disabled_value(val) else val
        if self._return_url_host_explicit:
            return self.return_url_host
        for key in (f"PAYRAIL_RETURN_URL_HOST_{self.rail_id.upper()}", "PAYRAIL_RETURN_URL_HOST"):
            env_val = os.environ.get(key, "").strip()
            if env_val:
                return "" if _is_disabled_value(env_val) else env_val
        return self.return_url_host

    def resolve_plan_name(self, override: str | None = None) -> str:
        val = str(override or "").strip()
        if val:
            return val
        if self._plan_name_explicit and self.plan_name:
            return self.plan_name
        for key in (f"PAYRAIL_PLAN_NAME_{self.rail_id.upper()}", "PAYRAIL_PLAN_NAME"):
            env_val = os.environ.get(key, "").strip()
            if env_val:
                return env_val
        return self.plan_name or "chatgptplusplan"

    def resolve_custom_method_id(self, override: str = "") -> str:
        val = str(override or "").strip()
        if val:
            return val
        for key in (f"PAYRAIL_CUSTOM_METHOD_ID_{self.rail_id.upper()}", "PAYRAIL_CUSTOM_METHOD_ID"):
            env_val = os.environ.get(key, "").strip()
            if env_val:
                return env_val
        return self.custom_method_id or self.payment_method_type

    def resolve_checkout_ui_mode(self, override: str = "") -> str:
        val = str(override or "").strip().lower()
        if val in ("custom", "hosted"):
            return val
        for key in (f"PAYRAIL_CHECKOUT_UI_MODE_{self.rail_id.upper()}", "PAYRAIL_CHECKOUT_UI_MODE"):
            env_val = os.environ.get(key, "").strip().lower()
            if env_val in ("custom", "hosted"):
                return env_val
        return self.checkout_ui_mode or "custom"

    def with_overrides(self, options: dict[str, Any] | None = None) -> RailSpec:
        """Return a derived RailSpec with per-request user overrides applied (no global mutation)."""
        if not options:
            return self
        updates: dict[str, Any] = {}
        cc = str(options.get("country") or "").strip().upper()
        if cc:
            updates["country"] = cc
        cur = str(options.get("currency") or "").strip().upper()
        if cur:
            updates["currency"] = cur
        pmt = str(options.get("payment_method_type") or "").strip().lower()
        if pmt:
            updates["payment_method_type"] = pmt
        locale = str(options.get("browser_locale") or "").strip()
        if locale:
            updates["browser_locale"] = locale
        tz = str(options.get("timezone") or "").strip()
        if tz:
            updates["timezone"] = tz
        al = str(options.get("accept_language") or "").strip()
        if al:
            updates["accept_language"] = al
        if "promo_campaign_id" in options and options["promo_campaign_id"] is not None:
            raw_p = str(options["promo_campaign_id"]).strip()
            updates["promo_campaign_id"] = None if (not raw_p or _is_disabled_value(raw_p)) else raw_p
            updates["_promo_explicit"] = True
        if "promotion_region" in options and options["promotion_region"] is not None:
            raw_r = str(options["promotion_region"]).strip()
            updates["promotion_region"] = None if (not raw_r or _is_disabled_value(raw_r)) else raw_r.upper()
            updates["_promo_region_explicit"] = True
        if "amount_max" in options and options["amount_max"] is not None:
            raw_m = options["amount_max"]
            if _is_disabled_value(raw_m):
                updates["amount_policy_max"] = None
                updates["_amount_max_explicit"] = True
            else:
                try:
                    updates["amount_policy_max"] = int(raw_m)
                    updates["_amount_max_explicit"] = True
                except (TypeError, ValueError):
                    pass
        if "return_url_host" in options and options["return_url_host"] is not None:
            raw_h = str(options["return_url_host"]).strip()
            updates["return_url_host"] = "" if _is_disabled_value(raw_h) else raw_h
            updates["_return_url_host_explicit"] = True
        if "plan_name" in options and options["plan_name"] is not None:
            raw_plan = str(options["plan_name"]).strip()
            if raw_plan:
                updates["plan_name"] = raw_plan
                updates["_plan_name_explicit"] = True
        if "custom_method_id" in options and options["custom_method_id"] is not None:
            updates["custom_method_id"] = str(options["custom_method_id"]).strip()
        if "checkout_ui_mode" in options and options["checkout_ui_mode"] is not None:
            ui = str(options["checkout_ui_mode"]).strip().lower()
            if ui in ("custom", "hosted"):
                updates["checkout_ui_mode"] = ui
        raw_pats = options.get("url_patterns")
        if isinstance(raw_pats, (list, tuple)) and raw_pats:
            updates["url_patterns"] = tuple(str(p).strip() for p in raw_pats if str(p).strip())
        return replace(self, **updates) if updates else self

    def checkout_body(self, plan_name: str | None = None, *, ui_mode: str = "") -> dict:
        plan = self.resolve_plan_name(plan_name)
        promo = self.resolve_promo_campaign()
        return {
            "entry_point": "all_plans_pricing_modal",
            "plan_name": plan,
            "billing_details": {"country": self.country, "currency": self.currency},
            "checkout_ui_mode": self.resolve_checkout_ui_mode(ui_mode),
            **({"promo_campaign": {"promo_campaign_id": promo, "is_coupon_from_query_param": False}}
               if promo else {}),
        }

    def matches_payment_url(self, url: str) -> bool:
        u = str(url or "").strip()
        if not u:
            return False
        return any(re.search(pat, u, re.I) for pat in self.url_patterns)


_UPI_PATTERNS = (
    r"upi://pay[^\s\"<>]*",
    r"https://payments\.stripe\.com/upi/instructions/[^\s\"<>]+",
    r"https://hooks\.stripe\.com/redirect/[^\s\"<>]+",
)

_IDEAL_PATTERNS = (
    r"https://[^\s\"<>]*\.ideal[^\s\"<>]*",
    r"https://[^\s\"<>]*\.stripe\.com/[^\s\"<>]*ideal[^\s\"<>]*",
    r"https://hooks\.stripe\.com/redirect/[^\s\"<>]+",
)

_PIX_PATTERNS = (
    r"https://[^\s\"<>]*\.bcb\.gov\.br[^\s\"<>]*",
    r"https://[^\s\"<>]*\.stripe\.com/[^\s\"<>]*pix[^\s\"<>]*",
    r"https://hooks\.stripe\.com/redirect/[^\s\"<>]+",
)

_GOPAY_PATTERNS = (
    r"https://app\.midtrans\.com/snap/v\d+/redirection/[a-f0-9-]+",
    r"https://[^\s\"'<>]*(?:gopay|midtrans|gojek)[^\s\"'<>]*",
    r"gojek://[^\s\"'<>]+",
    r"https://pm-redirects\.stripe\.com/authorize/[^\s\"'<>]+",
    r"https://[^\s\"'<>]*\.stripe\.com/[^\s\"'<>]*(?:gopay|qr)[^\s\"'<>]*",
    r"https://hooks\.stripe\.com/redirect/[^\s\"'<>]+",
)

_MOMO_PATTERNS = (
    r"https://[^\s\"<>]*\.momo[^\s\"<>]*",
    r"https://[^\s\"<>]*\.stripe\.com/[^\s\"<>]*momo[^\s\"<>]*",
    r"https://hooks\.stripe\.com/redirect/[^\s\"<>]+",
)

_GCASH_PATTERNS = (
    r"https://[^\s\"'<>]*gcash\.com/[^\s\"'<>]+",
    r"https://[^\s\"'<>]*adyen\.com/[^\s\"'<>]+",
    r"https://pm-redirects\.stripe\.com/authorize/[^\s\"'<>]+",
)

_PAYPAL_PATTERNS = (
    r"https://[^\s\"'<>]*paypal\.com/agreements/approve[^\s\"'<>]*",
    r"https://[^\s\"'<>]*paypal\.com/checkoutnow[^\s\"'<>]*",
    r"https://pm-redirects\.stripe\.com/authorize/[^\s\"'<>]+",
)

_KR_NICEPAY_PATTERNS = (
    r"https://[^\s\"'<>]*nicepay\.co\.kr/[^\s\"'<>]+",
    r"https://[^\s\"'<>]*kakaopay[^\s\"'<>]+",
    r"https://[^\s\"'<>]*naver\.com/[^\s\"'<>]+",
    r"https://pm-redirects\.stripe\.com/authorize/[^\s\"'<>]+",
)


UPI_SPEC = RailSpec(
    rail_id="upi",
    label="UPI (India)",
    country="IN",
    currency="INR",
    payment_method_type="upi",
    browser_locale="en-IN",
    timezone="Asia/Kolkata",
    billing_env_prefix="UPI_BILLING_",
    proxy_env_var="UPI_LINK_PROXY",
    amount_policy_max=50000,
    url_patterns=_UPI_PATTERNS,
    accept_language="en-IN,en;q=0.9,hi;q=0.8",
    promo_campaign_id="plus-1-month-free",
    promotion_region="VN",
)

IDEAL_SPEC = RailSpec(
    rail_id="ideal",
    label="iDEAL (Netherlands)",
    country="NL",
    currency="EUR",
    payment_method_type="ideal",
    browser_locale="en-NL",
    timezone="Europe/Amsterdam",
    billing_env_prefix="IDEAL_BILLING_",
    proxy_env_var="IDEAL_LINK_PROXY",
    url_patterns=_IDEAL_PATTERNS,
    accept_language="en-NL,nl;q=0.9",
    promo_campaign_id=None,
    promotion_region=None,
)

PIX_SPEC = RailSpec(
    rail_id="pix",
    label="Pix (Brazil)",
    country="BR",
    currency="BRL",
    payment_method_type="pix",
    browser_locale="pt-BR",
    timezone="America/Sao_Paulo",
    billing_env_prefix="PIX_BILLING_",
    proxy_env_var="PIX_LINK_PROXY",
    url_patterns=_PIX_PATTERNS,
    accept_language="pt-BR,pt;q=0.9,en;q=0.8",
    promo_campaign_id=None,
    promotion_region=None,
)

GOPAY_SPEC = RailSpec(
    rail_id="gopay",
    label="GoPay (Indonesia)",
    country="ID",
    currency="IDR",
    payment_method_type="gopay",
    browser_locale="en-ID",
    timezone="Asia/Jakarta",
    billing_env_prefix="GOPAY_BILLING_",
    proxy_env_var="GOPAY_LINK_PROXY",
    url_patterns=_GOPAY_PATTERNS,
    accept_language="en-ID,id;q=0.9",
    promo_campaign_id=None,
    promotion_region=None,
    return_url_host="pay.openai.com",
)

MOMO_SPEC = RailSpec(
    rail_id="momo",
    label="MoMo (Vietnam)",
    country="VN",
    currency="VND",
    payment_method_type="momo",
    browser_locale="vi-VN",
    timezone="Asia/Ho_Chi_Minh",
    billing_env_prefix="MOMO_BILLING_",
    proxy_env_var="MOMO_LINK_PROXY",
    url_patterns=_MOMO_PATTERNS,
    accept_language="vi-VN,vi;q=0.9,en;q=0.8",
    promo_campaign_id=None,
    promotion_region=None,
)

GCASH_SPEC = RailSpec(
    rail_id="gcash",
    label="GCash (Philippines)",
    country="PH",
    currency="PHP",
    payment_method_type="gcash",
    browser_locale="en-PH",
    timezone="Asia/Manila",
    billing_env_prefix="GCASH_BILLING_",
    proxy_env_var="GCASH_LINK_PROXY",
    url_patterns=_GCASH_PATTERNS,
    accept_language="en-PH,en;q=0.9",
    promo_campaign_id=None,
    promotion_region=None,
)

PAYPAL_SPEC = RailSpec(
    rail_id="paypal",
    label="PayPal (Germany / EU)",
    country="DE",
    currency="EUR",
    payment_method_type="paypal",
    browser_locale="de-DE",
    timezone="Europe/Berlin",
    billing_env_prefix="PAYPAL_BILLING_",
    proxy_env_var="PAYPAL_LINK_PROXY",
    url_patterns=_PAYPAL_PATTERNS,
    accept_language="de-DE,de;q=0.9,en;q=0.8",
    promo_campaign_id=None,
    promotion_region=None,
)

KAKAOPAY_SPEC = RailSpec(
    rail_id="kakaopay",
    label="KakaoPay (South Korea)",
    country="KR",
    currency="KRW",
    payment_method_type="kakao_pay",
    browser_locale="ko-KR",
    timezone="Asia/Seoul",
    billing_env_prefix="KAKAOPAY_BILLING_",
    proxy_env_var="KAKAOPAY_LINK_PROXY",
    url_patterns=_KR_NICEPAY_PATTERNS,
    accept_language="ko-KR,ko;q=0.9,en;q=0.8",
    promo_campaign_id=None,
    promotion_region=None,
)

NAVERPAY_SPEC = RailSpec(
    rail_id="naverpay",
    label="NaverPay (South Korea)",
    country="KR",
    currency="KRW",
    payment_method_type="naver_pay",
    browser_locale="ko-KR",
    timezone="Asia/Seoul",
    billing_env_prefix="NAVERPAY_BILLING_",
    proxy_env_var="NAVERPAY_LINK_PROXY",
    url_patterns=_KR_NICEPAY_PATTERNS,
    accept_language="ko-KR,ko;q=0.9,en;q=0.8",
    promo_campaign_id=None,
    promotion_region=None,
)

SPECS: dict[str, RailSpec] = {
    s.rail_id: s
    for s in (
        UPI_SPEC,
        IDEAL_SPEC,
        PIX_SPEC,
        GOPAY_SPEC,
        MOMO_SPEC,
        GCASH_SPEC,
        PAYPAL_SPEC,
        KAKAOPAY_SPEC,
        NAVERPAY_SPEC,
    )
}

_GENERIC_PAYMENT_PATTERNS = (
    r"https://app\.midtrans\.com/snap/v\d+/redirection/[^\s\"'<>]+",
    r"https://[^\s\"'<>]*paypal\.com/agreements/approve[^\s\"'<>]*",
    r"https://[^\s\"'<>]*ideal\.nl/[^\s\"'<>]+",
    r"https://[^\s\"'<>]*gcash\.com/[^\s\"'<>]+",
    r"https://[^\s\"'<>]*nicepay\.co\.kr/[^\s\"'<>]+",
    r"https://[^\s\"'<>]*kakaopay[^\s\"'<>]+",
    r"https://pm-redirects\.stripe\.com/authorize/[^\s\"'<>]+",
    r"https://hooks\.stripe\.com/redirect/[^\s\"'<>]+",
    r"https://payments\.stripe\.com/[^\s\"'<>]+",
)


def build_custom_spec(
    *,
    country: str,
    currency: str,
    payment_method_type: str,
    rail_id: str = "custom",
    options: dict[str, Any] | None = None,
) -> RailSpec:
    """Build an ad-hoc RailSpec for any country/currency/payment method without code changes."""
    cc = str(country or "").strip().upper()
    cur = str(currency or "").strip().upper()
    pmt = str(payment_method_type or "").strip().lower()
    if not (cc and cur and pmt):
        raise ValueError("custom rail requires country, currency, and payment_method_type")
    rid = re.sub(r"[^a-z0-9_-]", "", str(rail_id or "custom").strip().lower()) or "custom"
    base = RailSpec(
        rail_id=rid,
        label=f"{pmt.upper()} ({cc}/{cur})",
        country=cc,
        currency=cur,
        payment_method_type=pmt,
        browser_locale=f"en-{cc}",
        timezone="UTC",
        billing_env_prefix=f"{rid.upper()}_BILLING_",
        proxy_env_var=f"{rid.upper()}_LINK_PROXY",
        url_patterns=(
            rf"https://[^\s\"'<>]*{re.escape(pmt)}[^\s\"'<>]*",
            *_GENERIC_PAYMENT_PATTERNS,
        ),
        accept_language=f"en-{cc},en;q=0.9",
        promo_campaign_id=None,
        promotion_region=None,
    )
    return base.with_overrides(options)


def get_spec(rail_id: str) -> RailSpec:
    rid = str(rail_id or "").strip().lower()
    try:
        return SPECS[rid]
    except KeyError:
        raise KeyError(f"unknown rail {rail_id!r}; known: {sorted(SPECS)}") from None
