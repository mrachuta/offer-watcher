"""Offline parser and bounded HTTP adapter for OLX search-result pages."""
from datetime import datetime, timezone
import json
import re
from urllib.parse import quote, urlsplit

from .listings import ListingPrice, NormalizedListing, ParseResult
from .transports import (
    AcquisitionError, BlockedError, HttpTransport, RateLimitedError,
    UnrecognizedPageError, UnexpectedHostError, UnexpectedRouteError,
    UrllibHttpTransport, parse_retry_after, sanitize_route,
)

_MARKER = re.compile(r"window\.__PRERENDERED_STATE__\s*=\s*")
_ALLOWED_HOSTS = frozenset(('olx.pl', 'www.olx.pl'))


def _primary_id(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and int(value) > 0 and len(value) <= 255:
        return value
    return None


def _valid_link(value):
    if not isinstance(value, str) or not value or value != value.strip() or any(ch.isspace() for ch in value):
        return None
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or parts.hostname not in _ALLOWED_HOSTS:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return value


def _price(value):
    if not isinstance(value, dict):
        return ListingPrice('unknown')
    if value.get('exchange') is True:
        return ListingPrice('swap')
    if value.get('free') is True:
        return ListingPrice('free')
    regular = value.get('regularPrice')
    if isinstance(regular, dict):
        return ListingPrice('priced', regular.get('value'), regular.get('currencyCode'))
    return ListingPrice('unknown')


def _text(value):
    return value if isinstance(value, str) else None


_PHOTO_HOST_SUFFIX = 'olxcdn.com'
_PHOTO_LIMIT = 8
_DESCRIPTION_LIMIT = 4000


def _description(value):
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = ''.join(ch for ch in value if ch == '\n' or (ord(ch) >= 32 and ord(ch) != 127))
    return cleaned.strip()[:_DESCRIPTION_LIMIT] or None


def _photos(values):
    if not isinstance(values, list):
        return ()
    result = []
    for value in values:
        if not isinstance(value, str) or not value or value != value.strip() or len(value) > 2048:
            continue
        if any(ch.isspace() or ord(ch) < 32 for ch in value):
            continue
        try:
            parts = urlsplit(value)
            _ = parts.port
        except ValueError:
            continue
        host = (parts.hostname or '').lower()
        if parts.scheme != 'https' or parts.username is not None or parts.password is not None:
            continue
        if not (host == _PHOTO_HOST_SUFFIX or host.endswith('.' + _PHOTO_HOST_SUFFIX)):
            continue
        if value not in result:
            result.append(value)
        if len(result) >= _PHOTO_LIMIT:
            break
    return tuple(result)


def _decode_state(text):
    if not isinstance(text, str):
        raise ValueError('OLX saved page must be text')
    match = _MARKER.search(text)
    if match is None:
        raise ValueError('Invalid OLX saved page: missing prerendered state')
    try:
        state, _ = json.JSONDecoder().raw_decode(text[match.end():])
        # OLX saves the state JSON as a JSON string (double encoded).
        for _ in range(2):
            if not isinstance(state, str):
                break
            state = json.loads(state)
        else:
            if isinstance(state, str):
                raise ValueError('state remains double encoded')
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError('Invalid OLX saved page: malformed prerendered state') from exc
    if not isinstance(state, dict):
        raise ValueError('Invalid OLX saved page shape: state is not an object')
    listing = state.get('listing')
    if not isinstance(listing, dict):
        raise ValueError('Invalid OLX saved page shape: missing listing')
    inner = listing.get('listing')
    if not isinstance(inner, dict):
        raise ValueError('Invalid OLX saved page shape: missing listing listing')
    ads = inner.get('ads')
    if not isinstance(ads, list):
        raise ValueError('Invalid OLX saved page shape: ads is not a list')
    return ads


class OlxHtmlAdapter:
    platform = 'olx'

    def parse_saved_page(self, text: str) -> ParseResult:
        ads = _decode_state(text)
        listings = []
        invalid_ids = invalid_links = malformed = 0
        for ad in ads:
            if not isinstance(ad, dict):
                malformed += 1
                continue
            listing_id = _primary_id(ad.get('id'))
            if listing_id is None:
                invalid_ids += 1
                continue
            url = _valid_link(ad.get('url'))
            if url is None:
                invalid_links += 1
                continue
            listings.append(NormalizedListing(
                platform=self.platform,
                listing_id=listing_id,
                title=_text(ad.get('title')),
                listing_url=url,
                price=_price(ad.get('price')),
                posted_at=_text(ad.get('createdTime')),
                refreshed_at=_text(ad.get('lastRefreshTime')),
                image_urls=_photos(ad.get('photos')),
                description=_description(ad.get('description')),
            ))
        return ParseResult(tuple(listings), invalid_ids, invalid_links, malformed)


def parse_olx_saved_page(text: str) -> ParseResult:
    return OlxHtmlAdapter().parse_saved_page(text)


def olx_search_url(query, page=1):
    if not isinstance(query, str) or not query.strip():
        raise ValueError('A non-empty OLX query is required')
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError('page must be a positive integer')
    slug = quote(query.replace(' ', '-'), safe='-')
    url = 'https://www.olx.pl/oferty/q-' + slug + '/?search%5Border%5D=created_at:desc'
    return url + ('&page=' + str(page) if page > 1 else '')


def _validate_olx_url(final_url):
    route = sanitize_route(final_url)
    try:
        parts = urlsplit(final_url or '')
        _ = parts.port
    except ValueError:
        raise UnexpectedHostError('OLX response URL is malformed', route=route) from None
    if parts.scheme.lower() not in ('http', 'https') or (parts.hostname or '').lower() not in _ALLOWED_HOSTS:
        raise UnexpectedHostError('OLX response is not on an OLX host', route=route)
    if parts.username is not None or parts.password is not None:
        raise UnexpectedHostError('OLX response URL has credentials', route=route)
    if not (parts.path == '/oferty' or parts.path.startswith('/oferty/')):
        raise UnexpectedRouteError('OLX response did not end on the offers route', route=route)
    return route


class OlxHttpAdapter(OlxHtmlAdapter):
    """Bounded live OLX HTTP acquisition behind an injectable transport."""

    # Live OLX search pages embed the full prerendered JSON state (~4.2 MB observed),
    # so the bound sits above 4 MB to avoid rejecting real pages.
    MAX_BYTES = 12_000_000

    def __init__(self, transport: HttpTransport | None = None, *, timeout: float = 30,
                 max_bytes: int = MAX_BYTES):
        self.transport: HttpTransport = transport or UrllibHttpTransport(allowed_hosts=_ALLOWED_HOSTS)
        self.timeout = timeout
        self.max_bytes = max_bytes

    def fetch_search(self, query, page=1, *, now=None) -> ParseResult:
        url = olx_search_url(query, page)
        result = self.transport.fetch(url, timeout=self.timeout, max_bytes=self.max_bytes)
        final = result.final_url or url
        route = sanitize_route(final)
        retry_after = parse_retry_after(result.header('retry-after'), now)
        if result.status == 403:
            raise BlockedError('OLX returned HTTP 403', status=403, retry_after=retry_after, route=route)
        if result.status == 429:
            raise RateLimitedError('OLX returned HTTP 429', status=429, retry_after=retry_after, route=route)
        if result.status >= 400:
            raise AcquisitionError(
                f'OLX returned HTTP {result.status}', status=result.status,
                retry_after=retry_after, route=route)
        _validate_olx_url(final)
        try:
            return self.parse_saved_page(result.body)
        except ValueError as exc:
            raise UnrecognizedPageError(
                f'OLX saved page is unrecognized: {exc}', status=result.status, route=route) from exc
