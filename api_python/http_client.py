"""HTTP client, Chrome impersonation profiles, locale defaults, and header builders."""
from __future__ import annotations

import os
import random
import time
import uuid
from typing import Any

from curl_cffi import requests as curl_requests

IN_CHROME_PROFILES = (
    {
        'impersonate': 'chrome136',
        'major': 136,
        'build': 7103,
        'patch_range': (48, 175),
        'sec_ch_ua': '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
    },
    {
        'impersonate': 'chrome131',
        'major': 131,
        'build': 6778,
        'patch_range': (69, 205),
        'sec_ch_ua': '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    },
)

COUNTRY_LOCALES = {
    'IN': ('en-IN,en;q=0.9,hi;q=0.8', 'en-IN'),
    'VN': ('vi-VN,vi;q=0.9,en;q=0.8', 'vi-VN'),
    'NL': ('en-NL,nl;q=0.9,en;q=0.8', 'en-NL'),
    'BR': ('pt-BR,pt;q=0.9,en;q=0.8', 'pt-BR'),
    'ID': ('en-ID,id;q=0.9,en;q=0.8', 'en-ID'),
    'PH': ('en-PH,en;q=0.9', 'en-PH'),
    'TH': ('th-TH,th;q=0.9,en;q=0.8', 'th-TH'),
}

HUMAN_DELAY_SHORT = (0.8, 1.8)
HUMAN_DELAY_MED = (1.5, 3.2)
HUMAN_DELAY_LONG = (2.5, 5.0)
REGION_HANDOFF_DELAY = (3.5, 6.5)

CHATGPT_CLIENT_VERSION = (
    os.environ.get('PAYRAIL_CHATGPT_CLIENT_VERSION')
    or 'prod-db390ebea64862bf1899c420a4c736e0cf639747'
)
CHATGPT_CLIENT_BUILD = os.environ.get('PAYRAIL_CHATGPT_CLIENT_BUILD') or '7904904'


def _country_locale_defaults(region: str) -> tuple[str, str]:
    cc = str(region or '').strip().upper()
    if cc in COUNTRY_LOCALES:
        return COUNTRY_LOCALES[cc]
    if cc:
        return (f'en-{cc},en;q=0.9', f'en-{cc}')
    return ('en-US,en;q=0.9', 'en-US')


def _pick_india_chrome_profile() -> dict[str, Any]:
    order = list(IN_CHROME_PROFILES)
    random.shuffle(order)
    last_err: Exception | None = None
    for profile in order:
        name = str(profile['impersonate'])
        try:
            curl_requests.Session(impersonate=name)
            return profile
        except Exception as exc:
            last_err = exc
            continue
    fallback = {
        'impersonate': 'chrome124',
        'major': 124,
        'build': 6367,
        'patch_range': (60, 207),
        'sec_ch_ua': '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    }
    try:
        curl_requests.Session(impersonate='chrome124')
        return fallback
    except Exception as exc:
        raise RuntimeError(f'curl_cffi has no usable Chrome impersonate profile: {last_err or exc}') from exc


class UpiHttpClient:

    def __init__(self, proxy: str, *, region: str = '', accept_language: str = '', locale: str = ''):
        self.base_proxy = str(proxy or '').strip()
        self.proxy = self.base_proxy
        self.region = str(region or '').strip().upper()
        profile = _pick_india_chrome_profile()
        major = int(profile['major'])
        build = int(profile['build'])
        patch = random.randint(*profile['patch_range'])
        self.chrome_full = f'{major}.0.{build}.{patch}'
        self.impersonate = str(profile['impersonate'])
        self.ua = (
            f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
            f'(KHTML, like Gecko) Chrome/{self.chrome_full} Safari/537.36'
        )
        self.sec_ch_ua = str(profile['sec_ch_ua'])
        self.sec_ch_ua_platform = '"Windows"'
        default_accept, default_locale = _country_locale_defaults(self.region)
        self.accept_language = accept_language or default_accept
        self.locale = locale or default_locale
        self.device_id = str(uuid.uuid4())
        self.oai_session_id = str(uuid.uuid4())
        self.session = curl_requests.Session(impersonate=self.impersonate)
        self.session.trust_env = False
        self.session.headers.update(self._browser_headers())
        self.session.cookies.set('oai-did', self.device_id, domain='chatgpt.com')
        self.session.cookies.set('oai-did', self.device_id, domain='.chatgpt.com')
        self._apply_proxy(self.base_proxy)

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    def _browser_headers(self) -> dict[str, str]:
        return {
            'User-Agent': self.ua,
            'Accept-Language': self.accept_language,
            'sec-ch-ua': self.sec_ch_ua,
            'sec-ch-ua-mobile': '?0',
            'sec-ch-ua-platform': self.sec_ch_ua_platform,
            'sec-ch-ua-full-version': f'"{self.chrome_full}"',
        }

    def _apply_proxy(self, proxy: str | None) -> str:
        effective = str(self.base_proxy if proxy is None else proxy).strip()
        self.proxy = effective
        if effective:
            self.session.proxies.update({'http': effective, 'https': effective})
        else:
            self.session.proxies.clear()
        return effective

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict | None = None,
        form: dict[str, str] | None = None,
        timeout: float = 45.0,
        allow_redirects: bool = False,
        proxy: str | None = None,
    ) -> tuple[int, str, dict[str, str]]:
        self._apply_proxy(proxy)
        hdrs = dict(headers or {})
        try:
            resp = self.session.request(
                method.upper(),
                url,
                headers=hdrs,
                json=json_body,
                data=form,
                timeout=timeout,
                allow_redirects=allow_redirects,
                impersonate=self.impersonate,
            )
            return (resp.status_code, resp.text or '', {k.lower(): v for k, v in resp.headers.items()})
        except Exception as exc:
            raise RuntimeError(f'Network request failed ({self.impersonate}): {exc}') from exc


def _human_pause(kind: str = 'med') -> None:
    spans = {
        'short': HUMAN_DELAY_SHORT,
        'med': HUMAN_DELAY_MED,
        'long': HUMAN_DELAY_LONG,
        'handoff': REGION_HANDOFF_DELAY,
    }
    low, high = spans.get(kind, HUMAN_DELAY_MED)
    time.sleep(random.uniform(low, high))


def _merged_cookie_header(client: Any, extra_cookie: str = '') -> str:
    cookies_map: dict[str, str] = {}
    jar_container = getattr(getattr(client, 'session', None), 'cookies', None)
    if jar_container is not None:
        raw_jar = getattr(jar_container, 'jar', None)
        if raw_jar is not None:
            for c in raw_jar:
                domain = str(getattr(c, 'domain', '') or '').strip().lower().lstrip('.')
                if domain and domain != 'chatgpt.com':
                    continue
                if callable(getattr(c, 'is_expired', None)):
                    try:
                        if c.is_expired():
                            continue
                    except Exception:
                        pass
                name = str(getattr(c, 'name', '') or '').strip()
                val = getattr(c, 'value', None)
                if name and val is not None:
                    cookies_map[name] = str(val)
        elif isinstance(jar_container, dict):
            for k, v in jar_container.items():
                name = str(k or '').strip()
                if name and v is not None:
                    cookies_map[name] = str(v)
        else:
            try:
                for k, v in jar_container.items():
                    name = str(k or '').strip()
                    if name and v is not None:
                        cookies_map[name] = str(v)
            except Exception:
                pass
    device_id = str(getattr(client, 'device_id', '') or '').strip()
    if device_id and 'oai-did' not in cookies_map:
        cookies_map['oai-did'] = device_id
    if extra_cookie:
        for part in str(extra_cookie).split(';'):
            item = part.strip()
            if '=' not in item:
                continue
            k, v = item.split('=', 1)
            k = k.strip()
            if k:
                cookies_map[k] = v.strip()
    return '; '.join(f'{k}={v}' for k, v in cookies_map.items())


def _chatgpt_headers(
    client: UpiHttpClient,
    token: str,
    *,
    promotion: bool = False,
    session_id: str = '',
    cookie_header: str = '',
    sessionshift_bridge: str = '',
) -> dict[str, str]:
    accept_language = client.accept_language
    browser_locale = client.locale
    oai_sid = str(session_id or getattr(client, 'oai_session_id', '') or str(uuid.uuid4()))
    hdrs = {
        'user-agent': client.ua,
        'accept': '*/*',
        'accept-language': accept_language,
        'authorization': f'Bearer {token}',
        'origin': 'https://chatgpt.com',
        'referer': 'https://chatgpt.com/',
        'content-type': 'application/json',
        'oai-device-id': client.device_id,
        'oai-language': browser_locale,
        'oai-session-id': oai_sid,
        'oai-client-version': CHATGPT_CLIENT_VERSION,
        'oai-client-build-number': CHATGPT_CLIENT_BUILD,
        'sec-ch-ua': client.sec_ch_ua,
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': client.sec_ch_ua_platform,
        'sec-fetch-dest': 'empty',
        'sec-fetch-mode': 'cors',
        'sec-fetch-site': 'same-origin',
        'cookie': _merged_cookie_header(client, cookie_header),
    }
    bridge = str(sessionshift_bridge or '').strip()
    if bridge:
        hdrs['x-sessionshift-bridge'] = bridge
    return hdrs


def _target_headers(base: dict[str, str], path: str, referer: str) -> dict[str, str]:
    hdrs = dict(base)
    hdrs['referer'] = referer
    hdrs['x-openai-target-path'] = path
    hdrs['x-openai-target-route'] = path
    return hdrs


def _stripe_headers(client: UpiHttpClient) -> dict[str, str]:
    return {
        'user-agent': client.ua,
        'accept-language': client.accept_language,
        'origin': 'https://js.stripe.com',
        'referer': 'https://js.stripe.com/',
        'sec-ch-ua': client.sec_ch_ua,
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': client.sec_ch_ua_platform,
    }


def _redirect_nav_headers(client: UpiHttpClient, *, spec: Any = None, referer: str = '') -> dict[str, str]:
    eff_referer = str(referer or '').strip()
    if not eff_referer and spec is not None and hasattr(spec, 'resolve_return_url_host'):
        host = str(spec.resolve_return_url_host('') or '').strip()
        if host:
            eff_referer = f'https://{host}/'
    if not eff_referer:
        eff_referer = 'https://checkout.stripe.com/'
    return {
        'user-agent': client.ua,
        'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'accept-language': client.accept_language,
        'referer': eff_referer,
        'sec-ch-ua': client.sec_ch_ua,
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': client.sec_ch_ua_platform,
        'sec-fetch-dest': 'document',
        'sec-fetch-mode': 'navigate',
        'sec-fetch-site': 'cross-site',
        'upgrade-insecure-requests': '1',
    }
