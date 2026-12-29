"""Offline parser for saved Vinted catalog HTML; never fetches URLs or solves challenges."""
from decimal import Decimal, InvalidOperation
from html import unescape
from html.parser import HTMLParser
import re
from urllib.parse import quote, urlencode, urlsplit

from .listings import ListingPrice, NormalizedListing, ParseResult
from .transports import (
    AcquisitionError, BlockedError, HttpTransport, ItemIdMismatchError,
    ListingGoneError, RateLimitedError, SessionRefreshError, UnrecognizedPageError,
    UnexpectedHostError, UnexpectedRouteError, parse_retry_after, sanitize_route,
)

_ALLOWED_HOSTS = frozenset(('vinted.pl', 'www.vinted.pl'))
_CARD_PREFIX = 'product-item-id-'
_ID = re.compile(r'[1-9]\d{0,19}\Z')
_ITEM_PATH = re.compile(r'/items/([1-9]\d{0,19})(?:-[^/]*)?/?\Z')
_VOID_TAGS = frozenset((
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
    'link', 'meta', 'param', 'source', 'track', 'wbr',
))
_AMOUNT = re.compile(r'(?P<number>\d[\d \u00a0\u202f]*(?:[,.]\d{2})?)\s*'
                     r'(?P<currency>zł|zl|€|kč|£|\$|[A-Za-z]{3})\Z', re.I)
_GROUPED_AMOUNT = re.compile(r'(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{2})?\Z')
_CURRENCY_SYMBOLS = {
    'zł': 'PLN', 'zl': 'PLN', '€': 'EUR', 'kč': 'CZK', '£': 'GBP', '$': 'USD',
}
_TITLE_MARKER = re.compile(r',\s*(?:marka|brand)\s*:', re.I)


class VintedParseError(ValueError):
    """A saved Vinted page that cannot be parsed as a recognized catalog page."""
    reason = 'malformed'


class VintedInterstitialError(VintedParseError):
    """A recognized session-refresh interstitial rather than a catalog page."""
    reason = 'interstitial'


class VintedMalformedError(VintedParseError):
    """A page with no recognized bounded catalog card structure."""
    reason = 'malformed'


def _is_session_refresh_href(value):
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.scheme or parts.netloc:
        if parts.scheme.lower() not in ('http', 'https') or parts.hostname not in _ALLOWED_HOSTS:
            return False
        if parts.username is not None or parts.password is not None:
            return False
    path = parts.path.rstrip('/').lower()
    return path == '/session-refresh' or path.startswith('/session-refresh/')


def _canonical_item_url(value, expected_id):
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ch.isspace() or ord(ch) < 32 for ch in value)):
        return None
    if value.startswith('//'):
        return None
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None or parts.fragment:
        return None
    if parts.scheme or parts.netloc:
        if parts.scheme.lower() not in ('http', 'https') or parts.hostname not in _ALLOWED_HOSTS:
            return None
    match = _ITEM_PATH.fullmatch(parts.path)
    if match is None or match.group(1) != expected_id:
        return None
    return f'https://www.vinted.pl/items/{expected_id}'


def _display_price(text):
    """Parse only explicit display evidence; never infer currency from a bare number."""
    if not isinstance(text, str):
        return ListingPrice('unknown')
    cleaned = ' '.join(unescape(text).replace('\xa0', ' ').replace('\u202f', ' ').split())
    match = _AMOUNT.fullmatch(cleaned)
    if match is None:
        return ListingPrice('unknown')
    number = match.group('number').strip()
    if _GROUPED_AMOUNT.fullmatch(number) is None:
        return ListingPrice('unknown')
    token = match.group('currency')
    lowered = token.casefold()
    currency = _CURRENCY_SYMBOLS.get(lowered)
    if currency is None and len(token) == 3 and token.isascii() and token.isalpha():
        currency = token.upper()
    if currency is None:
        return ListingPrice('unknown')
    amount_text = re.sub(r'[ \u00a0\u202f]', '', number).replace(',', '.')
    try:
        amount = Decimal(amount_text)
    except InvalidOperation:
        return ListingPrice('unknown')
    if not amount.is_finite() or amount < 0:
        return ListingPrice('unknown')
    return ListingPrice('priced', amount, currency)


def _display_title(alt):
    if not isinstance(alt, str):
        return None
    value = ' '.join(unescape(alt).split()).strip()
    if not value:
        return None
    title = _TITLE_MARKER.split(value, maxsplit=1)[0].strip()
    return title or None


def _image_url(value):
    """Bounded, validated public Vinted catalog photo reference."""
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in value)):
        return None
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or parts.username is not None or parts.password is not None:
        return None
    if not (host == 'vinted.net' or host.endswith('.vinted.net')):
        return None
    return value


class _CatalogParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.cards = []
        self.card = None
        self.interstitial = False
        self._captures = []

    def _close_captures(self):
        while self._captures and self._captures[-1]['depth'] > len(self.stack):
            capture = self._captures.pop()
            capture['card']['price_parts'].append(''.join(capture['parts']))

    def _start(self, tag, attrs):
        testid = attrs.get('data-testid') or ''
        if tag == 'link' and 'canonical' in (attrs.get('rel') or '').lower().split():
            if _is_session_refresh_href(attrs.get('href')):
                self.interstitial = True
        if self.card is None and testid.startswith(_CARD_PREFIX):
            tail = testid[len(_CARD_PREFIX):]
            if '--' not in tail:
                self.card = {
                    'raw_id': tail,
                    'depth': len(self.stack) + 1,
                    'href': None,
                    'alt': None,
                    'image_src': None,
                    'price_parts': [],
                    'price_found': False,
                }
                self.cards.append(self.card)
        if self.card is not None:
            raw_id = self.card['raw_id']
            price_testid = f'{_CARD_PREFIX}{raw_id}--price-text'
            if testid == price_testid:
                self.card['price_found'] = True
                self._captures.append({
                    'card': self.card,
                    'depth': len(self.stack) + 1,
                    'parts': [],
                })
            elif testid == f'{_CARD_PREFIX}{raw_id}--overlay-link' and tag == 'a':
                self.card['href'] = attrs.get('href')
            elif testid == f'{_CARD_PREFIX}{raw_id}--image--img' and tag == 'img':
                self.card['alt'] = attrs.get('alt')
                self.card['image_src'] = attrs.get('src')

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self._start(tag, attrs)
        if tag not in _VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, dict(attrs))

    def handle_endtag(self, tag):
        if tag in _VOID_TAGS:
            return
        if tag in self.stack:
            while self.stack:
                if self.stack.pop() == tag:
                    break
        self._close_captures()
        if self.card is not None and self.card['depth'] > len(self.stack):
            self.card = None

    def handle_data(self, data):
        for capture in self._captures:
            capture['parts'].append(data)


class VintedHtmlAdapter:
    platform = 'vinted'

    def parse_saved_page(self, text: str) -> ParseResult:
        if not isinstance(text, str):
            raise VintedMalformedError('Vinted saved page must be text')
        parser = _CatalogParser()
        try:
            parser.feed(text)
            parser.close()
        except Exception as exc:  # HTMLParser is tolerant; keep a distinct malformed failure.
            raise VintedMalformedError('Invalid Vinted saved page: malformed HTML') from exc
        if parser.interstitial:
            raise VintedInterstitialError(
                'Vinted saved page is a session-refresh interstitial, not a catalog page')
        if not parser.cards:
            raise VintedMalformedError(
                'Invalid Vinted saved page: no bounded product-item-id cards found; '
                'confirmed empty catalog pages are not recognized without a verified empty marker')

        listings = []
        invalid_ids = invalid_links = malformed = 0
        for card in parser.cards:
            raw_id = card['raw_id']
            if _ID.fullmatch(raw_id) is None:
                invalid_ids += 1
                continue
            url = _canonical_item_url(card['href'], raw_id)
            if url is None:
                invalid_links += 1
                continue
            if not card['price_found']:
                malformed += 1
                continue
            price_text = ' '.join(card['price_parts'])
            image = _image_url(card['image_src'])
            listings.append(NormalizedListing(
                platform=self.platform,
                listing_id=raw_id,
                title=_display_title(card['alt']),
                listing_url=url,
                price=_display_price(price_text),
                posted_at=None,
                refreshed_at=None,
                image_urls=(image,) if image else (),
            ))
        return ParseResult(tuple(listings), invalid_ids, invalid_links, malformed)


def parse_vinted_saved_page(text: str) -> ParseResult:
    return VintedHtmlAdapter().parse_saved_page(text)


def vinted_search_url(query, page=1):
    if not isinstance(query, str) or not query.strip():
        raise ValueError('A non-empty Vinted query is required')
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError('page must be a positive integer')
    return 'https://www.vinted.pl/catalog?' + urlencode({
        'search_text': query.strip(), 'order': 'newest_first', 'page': page,
    })


def vinted_item_url(listing_id):
    if _ID.fullmatch(str(listing_id)) is None:
        raise ValueError('listing_id must be a positive numeric Vinted listing ID')
    return f'https://www.vinted.pl/items/{listing_id}'


def _response_failure(result, now, platform_name='Vinted', *, detail=False):
    route = sanitize_route(result.final_url or '')
    retry_after = parse_retry_after(result.header('retry-after'), now)
    if result.status == 403:
        raise BlockedError(f'{platform_name} returned HTTP 403', status=403,
                           retry_after=retry_after, route=route)
    if result.status == 429:
        raise RateLimitedError(f'{platform_name} returned HTTP 429', status=429,
                               retry_after=retry_after, route=route)
    if detail and result.status in (404, 410):
        raise ListingGoneError(f'{platform_name} listing is gone (HTTP {result.status})',
                               status=result.status, retry_after=retry_after, route=route)
    if result.status >= 400:
        raise AcquisitionError(f'{platform_name} returned HTTP {result.status}',
                               status=result.status, retry_after=retry_after, route=route)


def _validate_vinted_route(final_url, *, catalog):
    route = sanitize_route(final_url)
    try:
        parts = urlsplit(final_url or '')
        _ = parts.port
    except ValueError:
        raise UnexpectedHostError('Vinted response URL is malformed', route=route) from None
    if parts.scheme.lower() not in ('http', 'https') or (parts.hostname or '').lower() not in _ALLOWED_HOSTS:
        raise UnexpectedHostError('Vinted response is not on a Vinted host', route=route)
    if parts.username is not None or parts.password is not None:
        raise UnexpectedHostError('Vinted response URL has credentials', route=route)
    path = (parts.path or '').rstrip('/').lower()
    if path == '/session-refresh' or path.startswith('/session-refresh/'):
        raise SessionRefreshError('Vinted ended on the session-refresh interstitial', route=route)
    if catalog:
        if not (path == '/catalog' or path.startswith('/catalog/')):
            raise UnexpectedRouteError('Vinted search did not end on the catalog route', route=route)
    else:
        match = _ITEM_PATH.fullmatch(parts.path or '')
        if match is None:
            raise UnexpectedRouteError('Vinted item response did not end on an item route', route=route)
        return match.group(1), route
    return None, route


class VintedBrowserAdapter(VintedHtmlAdapter):
    """Bounded Vinted acquisition behind an injectable browser/HTTP transport."""

    def __init__(self, transport: HttpTransport | None = None, *, timeout: float = 30,
                 max_bytes: int = 8 * 1024 * 1024):
        if transport is None:
            from .transports import PlaywrightBrowserTransport
            transport = PlaywrightBrowserTransport(allowed_hosts=_ALLOWED_HOSTS)
        self.transport: HttpTransport = transport
        self.timeout = timeout
        self.max_bytes = max_bytes

    def fetch_search(self, query, page=1, *, now=None) -> ParseResult:
        url = vinted_search_url(query, page)
        result = self.transport.fetch(url, timeout=self.timeout, max_bytes=self.max_bytes)
        _response_failure(result, now)
        final = result.final_url or url
        _validate_vinted_route(final, catalog=True)
        try:
            return self.parse_saved_page(result.body)
        except VintedInterstitialError as exc:
            raise SessionRefreshError(
                'Vinted search returned the session-refresh interstitial', route=sanitize_route(final)) from exc
        except VintedParseError as exc:
            raise UnrecognizedPageError(
                f'Vinted catalog page is unrecognized: {exc}', status=result.status,
                route=sanitize_route(final)) from exc

    def fetch_detail(self, listing_id, *, now=None, expected_url=None):
        url = expected_url or vinted_item_url(listing_id)
        result = self.transport.fetch(url, timeout=self.timeout, max_bytes=self.max_bytes)
        _response_failure(result, now, detail=True)
        final = result.final_url or url
        item_id, route = _validate_vinted_route(final, catalog=False)
        if item_id != str(listing_id):
            raise ItemIdMismatchError('Vinted item response resolved to another listing ID',
                                      status=result.status, route=route)
        return result
