"""Bounded, injectable acquisition transports and fixed failure classification.

No transport bypasses a block, interstitial, or rate limit.  Tests supply
``FixtureTransport`` or a small fake implementing ``fetch``.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Protocol
import json
import math
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class AcquisitionError(ValueError):
    """A failed acquisition that must never be interpreted as an empty result."""
    reason = 'acquisition_failed'

    def __init__(self, message=None, *, status=None, retry_after=None, route=None):
        self.status = status
        self.retry_after = retry_after
        self.route = route or ''
        super().__init__(message or self.reason)


class BlockedError(AcquisitionError):
    reason = 'blocked_403'


class RateLimitedError(AcquisitionError):
    reason = 'rate_limited'


class SessionRefreshError(AcquisitionError):
    reason = 'session_refresh'


class ListingGoneError(AcquisitionError):
    reason = 'listing_gone'


class UnexpectedHostError(AcquisitionError):
    reason = 'unexpected_host'


class UnexpectedRouteError(AcquisitionError):
    reason = 'unexpected_route'


class ItemIdMismatchError(AcquisitionError):
    reason = 'item_id_mismatch'


class UnrecognizedPageError(AcquisitionError):
    reason = 'unrecognized_page'


class TransportError(AcquisitionError):
    reason = 'transport_error'


class TransportUnavailableError(AcquisitionError):
    reason = 'transport_unavailable'


class FixtureMissingError(TransportError):
    reason = 'fixture_missing'


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ''
    final_url: str = ''

    def header(self, name):
        return self.headers.get(name.lower())

    @property
    def ok(self):
        return 200 <= self.status < 300


class HttpTransport(Protocol):
    def fetch(self, url: str, *, timeout: float = 30, max_bytes: int = 4_000_000) -> HttpResult:
        ...


def _headers(mapping):
    return {str(key).lower(): str(value) for key, value in (mapping or {}).items()}


def sanitize_route(url):
    """Short, loggable route: scheme+host+path only, no query/fragment/slug text."""
    if not isinstance(url, str):
        return ''
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(url)
    except ValueError:
        return ''
    if parts.scheme.lower() not in ('http', 'https') or not parts.netloc:
        return ''
    segments = []
    for segment in parts.path.split('/'):
        if not segment:
            continue
        if segment.isdigit() or (segment[:1].isdigit() and re.match(r'\d{1,20}-', segment)):
            segments.append('{item_id}')
        elif segment.replace('-', '').replace('_', '').isalnum() and len(segment) <= 48:
            segments.append(segment)
        else:
            segments.append('{segment}')
    route = '/' + '/'.join(segments)
    return f'{parts.scheme.lower()}://{parts.netloc}{route}'


def parse_retry_after(value, now=None) -> int | None:
    """Parse Retry-After seconds or HTTP-date into a non-negative delay."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return max(0, math.ceil((parsed - now).total_seconds()))


def _host_allowed(url, allowed_hosts):
    try:
        parts = urlsplit(url or '')
        _ = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() not in ('http', 'https'):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or '').lower()
    if not host:
        return False
    if allowed_hosts is None:
        return True
    return host in {item.lower() for item in allowed_hosts}


class _BoundedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate each redirect destination before urllib opens it."""

    max_redirections = 5
    max_repeats = 2

    def __init__(self, allowed_hosts):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _host_allowed(newurl, self.allowed_hosts):
            raise UnexpectedHostError(
                'Refusing HTTP redirect outside the allowed host',
                route=sanitize_route(newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class UrllibHttpTransport:
    """Bounded standard-library HTTP transport, one request per call."""

    def __init__(self, user_agent='Offer-Watcher/0.1 (personal public listing monitor)',
                 allowed_hosts=None):
        self.user_agent = user_agent
        self.allowed_hosts = allowed_hosts

    def fetch(self, url: str, *, timeout: float = 30, max_bytes: int = 4_000_000) -> HttpResult:
        if not isinstance(url, str) or not url:
            raise TransportError('URL is required', route='')
        if not _host_allowed(url, self.allowed_hosts):
            raise UnexpectedHostError('Request URL is outside the allowed host',
                                      route=sanitize_route(url))
        request = urllib.request.Request(url, headers={
            'User-Agent': self.user_agent,
            'Accept': 'text/html,application/xhtml+xml',
            'Accept-Language': 'pl-PL,pl;q=0.9,en;q=0.5',
        })
        opener = urllib.request.build_opener(_BoundedRedirectHandler(self.allowed_hosts))
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise TransportError('Response exceeds size bound')
                final_url = response.geturl() or url
                if not _host_allowed(final_url, self.allowed_hosts):
                    raise UnexpectedHostError('Final response URL is outside the allowed host',
                                              route=sanitize_route(final_url))
                return HttpResult(
                    status=int(getattr(response, 'status', 0) or response.code or 200),
                    headers=_headers(response.headers),
                    body=raw.decode('utf-8', 'replace'),
                    final_url=final_url,
                )
        except AcquisitionError:
            raise
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(max_bytes + 1)
            except Exception:
                raw = b''
            if len(raw) > max_bytes:
                raw = raw[:max_bytes]
            final_url = exc.geturl() or url
            if not _host_allowed(final_url, self.allowed_hosts):
                raise UnexpectedHostError('HTTP error URL is outside the allowed host',
                                          route=sanitize_route(final_url)) from exc
            return HttpResult(
                status=int(exc.code),
                headers=_headers(exc.headers),
                body=raw.decode('utf-8', 'replace'),
                final_url=final_url,
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise TransportError(f'HTTP transport failed: {type(exc).__name__}') from exc


class PlaywrightBrowserTransport:
    """Headless Chromium transport for dynamic Vinted pages.

    Playwright is imported lazily so offline code and tests need no browser.
    No proxy rotation, user-agent switching, CAPTCHA solving, or retries are
    attempted.  Off-host navigation is blocked before the request is sent, and
    the final document status is reported so 403/429 are failures.
    """

    def __init__(self, profile_dir=None, allowed_hosts=None):
        self.profile_dir = Path(profile_dir) if profile_dir else None
        self.allowed_hosts = allowed_hosts

    def fetch(self, url: str, *, timeout: float = 30, max_bytes: int = 4_000_000) -> HttpResult:
        if not _host_allowed(url, self.allowed_hosts):
            raise UnexpectedHostError('Request URL is outside the allowed host',
                                      route=sanitize_route(url))
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise TransportUnavailableError('Playwright is not installed') from exc
        timeout_ms = int(timeout * 1000)
        last = {'status': None, 'headers': {}}
        blocked = {'url': None}
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(
                        user_agent='Offer-Watcher/0.1 (personal public listing monitor)',
                        locale='pl-PL',
                        viewport={'width': 1280, 'height': 900},
                    )
                    page = context.new_page()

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
                        raise UnexpectedHostError(
                            'Navigation left the allowed host',
                            route=sanitize_route(blocked['url']))
                    if response is not None:
                        last['status'] = response.status
                        last['headers'] = _headers(response.headers)
                    final_url = page.url
                    if not _host_allowed(final_url, self.allowed_hosts):
                        raise UnexpectedHostError('Final page is outside the allowed host',
                                                  route=sanitize_route(final_url))
                    body = page.content()
                    if len(body.encode('utf-8')) > max_bytes:
                        raise TransportError('Response exceeds size bound')
                    status = last['status'] if last['status'] is not None else 200
                    return HttpResult(status=int(status), headers=last['headers'],
                                      body=body, final_url=final_url)
                finally:
                    browser.close()
        except AcquisitionError:
            raise
        except Exception as exc:
            if blocked['url'] is not None:
                raise UnexpectedHostError(
                    'Navigation left the allowed host',
                    route=sanitize_route(blocked['url'])) from exc
            raise TransportError(f'Browser transport failed: {type(exc).__name__}') from exc


class FixtureTransport:
    """Deterministic in-memory/file transport used by tests and smoke ticks."""

    def __init__(self, responses=None, root=None):
        self.responses = dict(responses or {})
        self.root = Path(root) if root else None

    @classmethod
    def from_manifest(cls, path):
        path = Path(path)
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ValueError(f'Unable to read fixture manifest: {path}') from exc
        responses = payload.get('responses') if isinstance(payload, dict) else None
        if not isinstance(responses, dict):
            raise ValueError('Fixture manifest must contain a responses object')
        return cls(responses, root=path.parent)

    def _entry(self, url):
        entry = self.responses.get(url)
        if entry is None:
            raise FixtureMissingError('No fixture response for requested URL', route=url)
        if isinstance(entry, str):
            entry = {'status': 200, 'body': entry}
        if not isinstance(entry, dict):
            raise FixtureMissingError('Malformed fixture response entry', route=url)
        body = entry.get('body')
        if body is None and entry.get('body_file'):
            body_path = Path(entry['body_file'])
            if not body_path.is_absolute() and self.root is not None:
                body_path = self.root / body_path
            try:
                body = body_path.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError) as exc:
                raise FixtureMissingError(f'Unable to read fixture body: {body_path}', route=url) from exc
        if not isinstance(body, str):
            body = ''
        status = entry.get('status', 200)
        if isinstance(status, bool) or not isinstance(status, int):
            raise FixtureMissingError('Malformed fixture status', route=url)
        headers = _headers(entry.get('headers'))
        final_url = entry.get('final_url', url)
        if not isinstance(final_url, str):
            final_url = url
        return HttpResult(status=status, headers=headers, body=body, final_url=final_url)

    def fetch(self, url: str, *, timeout: float = 30, max_bytes: int = 4_000_000) -> HttpResult:
        result = self._entry(url)
        if len(result.body.encode('utf-8')) > max_bytes:
            raise TransportError('Response exceeds size bound', route=url)
        return result
