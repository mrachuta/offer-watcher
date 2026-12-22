"""Vinted platform adapter: Chromium opened and closed per scrape cycle.

Cookies survive across cycles because the cycle transport uses a persistent
Chromium profile directory under the watcher's ``data_dir`` (ephemeral emptyDir
in Kubernetes).  Images, media and fonts stay blocked and detail fetches are
paced by ``detail_interval_seconds``.
"""
from datetime import datetime, timezone
from pathlib import Path
import time

from ..transports import (
    AcquisitionError, HttpResult, TransportError, TransportUnavailableError,
    UnexpectedHostError, _headers, _host_allowed, sanitize_route,
)
from ..vinted import VintedBrowserAdapter
from .base import PLATFORM_HOSTS

SETTLE_MS = 1500


class VintedCycleBrowser:
    """Open one headless Chromium context per scrape cycle and close it after."""

    def __init__(self, profile_dir=None, allowed_hosts=None, *, settle_ms: int = SETTLE_MS):
        self.profile_dir = Path(profile_dir) if profile_dir else None
        self.allowed_hosts = allowed_hosts
        self.settle_ms = settle_ms
        self._playwright = None
        self._context = None
        self._browser = None

    @property
    def is_open(self) -> bool:
        return self._context is not None

    def open(self):
        if self._context is not None:
            return self
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise TransportUnavailableError('Playwright is not installed') from exc
        self._playwright = sync_playwright().start()
        try:
            options = dict(
                headless=True,
                user_agent='Offer-Watcher/0.1 (personal public listing monitor)',
                locale='pl-PL',
                viewport={'width': 1280, 'height': 900},
            )
            if self.profile_dir is not None:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
                self._context = self._playwright.chromium.launch_persistent_context(
                    str(self.profile_dir), **options)
            else:
                self._browser = self._playwright.chromium.launch(headless=True)
                self._context = self._browser.new_context(**options)
        except Exception:
            self.close()
            raise
        return self

    def close(self):
        context, browser, playwright = self._context, self._browser, self._playwright
        self._context = self._browser = self._playwright = None
        for closer in (getattr(context, 'close', None), getattr(browser, 'close', None),
                       getattr(playwright, 'stop', None)):
            if closer is None:
                continue
            try:
                closer()
            except Exception:
                pass

    def __enter__(self):
        return self.open()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def fetch(self, url: str, *, timeout: float = 30, max_bytes: int = 8 * 1024 * 1024) -> HttpResult:
        if not _host_allowed(url, self.allowed_hosts):
            raise UnexpectedHostError('Request URL is outside the allowed host',
                                      route=sanitize_route(url))
        self.open()
        timeout_ms = int(timeout * 1000)
        last = {'status': None, 'headers': {}}
        blocked = {'url': None}
        page = None
        try:
            page = self._context.new_page()

            def block(route):
                request = route.request
                if request.is_navigation_request() and not _host_allowed(request.url, self.allowed_hosts):
                    blocked['url'] = request.url
                    route.abort()
                    return
                if request.resource_type in ('image', 'media', 'font'):
                    route.abort()
                else:
                    route.continue_()

            page.route('**/*', block)

            def on_response(response):
                try:
                    if response.request.is_navigation_request() and response.frame == page.main_frame:
                        last['status'] = response.status
                        last['headers'] = _headers(response.headers)
                except Exception:
                    pass

            page.on('response', on_response)
            response = page.goto(url, wait_until='domcontentloaded', timeout=timeout_ms)
            if blocked['url'] is not None:
                raise UnexpectedHostError('Navigation left the allowed host',
                                          route=sanitize_route(blocked['url']))
            if response is not None:
                last['status'] = response.status
                last['headers'] = _headers(response.headers)
            if self.settle_ms > 0:
                page.wait_for_timeout(self.settle_ms)
            final_url = page.url
            if not _host_allowed(final_url, self.allowed_hosts):
                raise UnexpectedHostError('Final page is outside the allowed host',
                                          route=sanitize_route(final_url))
            body = page.content()
            if len(body.encode('utf-8')) > max_bytes:
                raise TransportError(f'Response exceeds size bound ({len(body.encode("utf-8"))} bytes)')
            status = last['status'] if last['status'] is not None else 200
            return HttpResult(status=int(status), headers=last['headers'], body=body, final_url=final_url)
        except AcquisitionError:
            raise
        except Exception as exc:
            if blocked['url'] is not None:
                raise UnexpectedHostError('Navigation left the allowed host',
                                          route=sanitize_route(blocked['url'])) from exc
            raise TransportError(f'Browser transport failed: {type(exc).__name__}: {str(exc)[:160]}') from exc
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass


class VintedPlatform:
    platform = 'vinted'
    allowed_hosts = PLATFORM_HOSTS['vinted']

    def __init__(self, transport=None, *, timeout: float = 30,
                 detail_interval_seconds: float = 4.0, data_dir=None):
        if transport is None:
            profile = Path(data_dir) / 'vinted-profile' if data_dir else None
            transport = VintedCycleBrowser(profile_dir=profile, allowed_hosts=self.allowed_hosts)
        self.transport = transport
        self.adapter = VintedBrowserAdapter(transport, timeout=timeout)
        self.detail_interval_seconds = float(detail_interval_seconds or 0)
        self._last_detail_at = None

    def open_cycle(self):
        opener = getattr(self.transport, 'open', None)
        if callable(opener):
            opener()

    def close_cycle(self):
        closer = getattr(self.transport, 'close', None)
        if callable(closer):
            closer()

    def search_catalog(self, query, page=1, *, now=None):
        return self.adapter.fetch_search(query, page, now=now)

    # Compatibility with the existing scheduler adapter seam.
    fetch_search = search_catalog

    def fetch_detail(self, listing_id, *, now=None):
        self._pace()
        try:
            return self.adapter.fetch_detail(listing_id, now=now)
        finally:
            self._last_detail_at = time.monotonic()

    def _pace(self):
        if self._last_detail_at is None or self.detail_interval_seconds <= 0:
            return
        remaining = self.detail_interval_seconds - (time.monotonic() - self._last_detail_at)
        if remaining > 0:
            time.sleep(remaining)

    def parse_saved_page(self, text):
        return self.adapter.parse_saved_page(text)
