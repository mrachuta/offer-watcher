"""Offline verification of saved Vinted item detail HTML (stdlib only).

This module only reads saved page text.  It never fetches pages, follows links,
loads cookies, or converts currencies.  Product/Offer JSON-LD is treated as the
authoritative detail price/currency source.  Freshness may come from an
explicit, timezone-aware timestamp or, when absent, a measured relative age
label captured from the page; labels are never converted into fabricated
timestamps.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlsplit

from .fx import DEFAULT_MAX_RATE_AGE_DAYS, FxUnavailable, quote_to_pln
from .listings import ListingPrice, NormalizedListing
from .prefilter import DEFAULT_MAX_PRICE, _catalog_result, freshness_hours, prefilter
from .repository import OfferRecord, Repository

_ALLOWED_HOSTS = frozenset(('vinted.pl', 'www.vinted.pl'))
_ID = re.compile(r'[1-9]\d{0,19}\Z')
_ITEM_PATH = re.compile(r'/items/([1-9]\d{0,19})(?:-[^/]*)?/?\Z')
_CURRENCY = re.compile(r'[A-Za-z]{3}\Z')
_PRICE_TEXT = re.compile(r'(?:0|[1-9]\d*)(?:\.\d+)?\Z')
_VOID_TAGS = frozenset((
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
    'link', 'meta', 'param', 'source', 'track', 'wbr',
))
_TIMESTAMP_FIELDS = ('datePosted', 'datePublished')
_UNIT_END = r'(?![^\W\d_])'
_RELATIVE_AGE_PATTERNS = (
    (re.compile(r'(?<!\d)(\d+)\s*(?:min\.?|minut\w*|minutes?)' + _UNIT_END, re.I), 1),
    (re.compile(r'(?<!\d)(\d+)\s*(?:godz\.?|godzin\w*|hours?|hrs?\.?)' + _UNIT_END, re.I), 60),
    (re.compile(r'(?<!\d)(\d+)\s*(?:dzie[nń]|dni\w*|days?)' + _UNIT_END, re.I), 1440),
    (re.compile(r'(?<!\d)(\d+)\s*(?:tyg\.?|tygodni\w*|weeks?)' + _UNIT_END, re.I), 10080),
    (re.compile(r'(?<!\d)(\d+)\s*(?:mies\w*|months?)' + _UNIT_END, re.I), 43200),
    (re.compile(r'(?<!\d)(\d+)\s*(?:rok\w*|lat\w*|years?)' + _UNIT_END, re.I), 525600),
)


class VintedDetailError(ValueError):
    """A saved Vinted item page that cannot be accepted as authoritative detail."""
    reason = 'malformed'


class VintedDetailInterstitialError(VintedDetailError):
    """A session-refresh interstitial rather than an item detail page."""
    reason = 'interstitial'


class VintedDetailMalformedError(VintedDetailError):
    """Malformed HTML, JSON-LD, price, currency, or timestamp evidence."""
    reason = 'malformed'


class VintedDetailIdentityError(VintedDetailError):
    """The page identity does not exactly match the expected listing ID."""
    reason = 'identity_mismatch'


class VintedDetailAmbiguousError(VintedDetailError):
    """Missing or conflicting evidence that cannot be resolved safely."""
    reason = 'ambiguous'


@dataclass(frozen=True)
class VintedItemDetail:
    """Only verified detail fields; never descriptions, seller or contact data."""
    listing_id: str
    listing_url: str
    title: str | None
    price: ListingPrice
    posted_at: datetime | None
    image_urls: tuple[str, ...] = ()
    age_label: str | None = None


def _image_url(value):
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


def _product_images(product):
    raw = product.get('image')
    values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    result = []
    for value in values:
        url = _image_url(value)
        if url and url not in result:
            result.append(url)
        if len(result) >= 3:
            break
    return tuple(result)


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


def _identity_url(value, expected_id):
    """Strict absolute canonical item URL for the exact expected ID."""
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ch.isspace() or ord(ch) < 32 for ch in value)):
        raise VintedDetailMalformedError('canonical identity URL is malformed')
    if value.startswith('//'):
        raise VintedDetailMalformedError('canonical identity URL is malformed')
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise VintedDetailMalformedError('canonical identity URL is malformed') from exc
    if (parts.username is not None or parts.password is not None
            or parts.fragment or parts.query):
        raise VintedDetailMalformedError('canonical identity URL is malformed')
    if parts.scheme.lower() not in ('http', 'https') or parts.hostname not in _ALLOWED_HOSTS:
        raise VintedDetailMalformedError('canonical identity URL is not a Vinted item URL')
    match = _ITEM_PATH.fullmatch(parts.path)
    if match is None:
        raise VintedDetailMalformedError('canonical identity URL is not a Vinted item URL')
    if match.group(1) != expected_id:
        raise VintedDetailIdentityError('canonical identity does not match expected listing ID')
    return f'https://www.vinted.pl/items/{expected_id}'


def _authoritative_price(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise VintedDetailMalformedError('Product/Offer JSON-LD price is malformed')
    raw = value if isinstance(value, str) else str(value)
    if _PRICE_TEXT.fullmatch(raw) is None:
        raise VintedDetailMalformedError('Product/Offer JSON-LD price is malformed')
    try:
        amount = Decimal(raw)
    except InvalidOperation as exc:
        raise VintedDetailMalformedError('Product/Offer JSON-LD price is malformed') from exc
    if not amount.is_finite() or amount < 0 or amount >= Decimal('1000000000000'):
        raise VintedDetailMalformedError('Product/Offer JSON-LD price is malformed')
    return amount


def _authoritative_currency(value):
    if not isinstance(value, str) or _CURRENCY.fullmatch(value) is None:
        raise VintedDetailMalformedError('Product/Offer JSON-LD priceCurrency is malformed')
    return value.upper()


def _explicit_timestamp(value, source):
    """Return aware UTC datetime for an explicit ISO-8601 value; never infer a zone."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise VintedDetailMalformedError(f'{source} timestamp is malformed')
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise VintedDetailMalformedError(f'{source} timestamp is malformed') from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise VintedDetailAmbiguousError(f'{source} timestamp lacks an explicit timezone')
    return parsed.astimezone(timezone.utc)


def _relative_age_options(label):
    """Measured minute values from supported relative labels; unit-only/calendar labels yield ()."""
    if not isinstance(label, str) or not label.strip():
        return ()
    values = set()
    for pattern, multiplier in _RELATIVE_AGE_PATTERNS:
        for match in pattern.finditer(label):
            values.add(int(match.group(1)) * multiplier)
    return tuple(sorted(values))


class _DetailParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.canonical_hrefs = []
        self.og_urls = []
        self.interstitial = False
        self.datetime_values = []
        self.upload_text = []
        self.ld_json_blocks = []
        self._upload_depth = 0

    def _start(self, tag, attrs):
        itemprop_tokens = (attrs.get('itemprop') or '').lower().split()
        upload_scope = (
            'upload_date' in itemprop_tokens
            or (attrs.get('data-testid') or '').strip() == 'item-attributes-upload_date'
        )
        if tag == 'link' and 'canonical' in (attrs.get('rel') or '').lower().split():
            href = attrs.get('href')
            self.canonical_hrefs.append(href)
            if _is_session_refresh_href(href):
                self.interstitial = True
        if tag == 'meta' and (attrs.get('property') or '').strip().lower() == 'og:url':
            content = attrs.get('content')
            self.og_urls.append(content)
            if _is_session_refresh_href(content):
                self.interstitial = True
        in_upload = upload_scope or self._upload_depth > 0
        if in_upload:
            value = attrs.get('datetime')
            if value is not None:
                self.datetime_values.append((tag, value))
            if tag == 'meta' and 'upload_date' in itemprop_tokens and attrs.get('content') is not None:
                self.datetime_values.append((tag, attrs.get('content')))
        frame = {'tag': tag, 'upload': upload_scope, 'script': None}
        if tag == 'script' and (attrs.get('type') or '').strip().lower() == 'application/ld+json':
            frame['script'] = []
        if upload_scope:
            self._upload_depth += 1
        return frame

    def _finish_frame(self, frame):
        if frame['script'] is not None:
            self.ld_json_blocks.append(''.join(frame['script']))
        if frame['upload']:
            self._upload_depth -= 1

    def handle_starttag(self, tag, attrs):
        attrs = {key.lower(): value for key, value in attrs}
        frame = self._start(tag, attrs)
        if tag in _VOID_TAGS:
            self._finish_frame(frame)
        else:
            self.stack.append(frame)

    def handle_startendtag(self, tag, attrs):
        attrs = {key.lower(): value for key, value in attrs}
        frame = self._start(tag, attrs)
        self._finish_frame(frame)

    def handle_endtag(self, tag):
        if tag in _VOID_TAGS:
            return
        if tag not in [frame['tag'] for frame in self.stack]:
            return
        while self.stack:
            frame = self.stack.pop()
            self._finish_frame(frame)
            if frame['tag'] == tag:
                break

    def handle_data(self, data):
        if self.stack and self.stack[-1]['script'] is not None:
            self.stack[-1]['script'].append(data)
        if self._upload_depth > 0:
            self.upload_text.append(data)


def _products(value):
    if isinstance(value, list):
        for item in value:
            yield from _products(item)
        return
    if not isinstance(value, dict):
        return
    kind = value.get('@type')
    if kind == 'Product' or (isinstance(kind, list) and 'Product' in kind):
        yield value
        return
    graph = value.get('@graph')
    if graph is not None:
        yield from _products(graph)


def _single_offer(product):
    offers = product.get('offers')
    if isinstance(offers, list):
        if len(offers) != 1:
            raise VintedDetailAmbiguousError('Product/Offer JSON-LD has multiple offers')
        offers = offers[0]
    if not isinstance(offers, dict):
        raise VintedDetailMalformedError('Product/Offer JSON-LD is missing offers')
    kind = offers.get('@type')
    if kind is not None and not (
            kind == 'Offer' or (isinstance(kind, list) and 'Offer' in kind)):
        raise VintedDetailAmbiguousError('Product/Offer JSON-LD offer type is not Offer')
    return offers


def _parse_detail(text, expected_listing_id):
    if _ID.fullmatch(expected_listing_id) is None:
        raise ValueError('expected_listing_id must be a positive numeric Vinted listing ID')
    if not isinstance(text, str):
        raise VintedDetailMalformedError('Vinted item page must be text')
    parser = _DetailParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception as exc:
        raise VintedDetailMalformedError('Invalid Vinted item page: malformed HTML') from exc
    if parser.interstitial:
        raise VintedDetailInterstitialError(
            'Vinted item page is a session-refresh interstitial, not a detail page')
    if not parser.ld_json_blocks:
        raise VintedDetailMalformedError('Missing Product/Offer JSON-LD on Vinted item page')

    products = []
    for raw in parser.ld_json_blocks:
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise VintedDetailMalformedError('Malformed Product/Offer JSON-LD') from exc
        products.extend(_products(value))
    if not products:
        raise VintedDetailMalformedError('Missing Product JSON-LD on Vinted item page')
    if len(products) != 1:
        raise VintedDetailAmbiguousError('Multiple Product JSON-LD blocks on Vinted item page')
    product = products[0]
    offer = _single_offer(product)

    if 'price' not in offer or 'priceCurrency' not in offer:
        raise VintedDetailMalformedError(
            'Product/Offer JSON-LD is missing price or priceCurrency')
    amount = _authoritative_price(offer.get('price'))
    currency = _authoritative_currency(offer.get('priceCurrency'))

    identity_urls = []
    for href in parser.canonical_hrefs:
        identity_urls.append(_identity_url(href, expected_listing_id))
    for content in parser.og_urls:
        identity_urls.append(_identity_url(content, expected_listing_id))
    for value in (offer.get('url'), product.get('url')):
        if value is not None:
            identity_urls.append(_identity_url(value, expected_listing_id))
    if not identity_urls:
        raise VintedDetailAmbiguousError(
            'Vinted item page has no canonical identity to verify against expected listing ID')
    listing_url = identity_urls[0]

    timestamp_values = []
    for _, value in parser.datetime_values:
        timestamp_values.append(_explicit_timestamp(value, 'upload_date'))
    for source, mapping in (('Product', product), ('Offer', offer)):
        for field in _TIMESTAMP_FIELDS:
            if field in mapping and mapping[field] is not None:
                timestamp_values.append(_explicit_timestamp(mapping[field], f'{source} {field}'))
    unique_timestamps = sorted(set(timestamp_values))
    if len(unique_timestamps) > 1:
        raise VintedDetailAmbiguousError(
            'Vinted item page has conflicting explicit timestamps')
    posted_at = unique_timestamps[0] if len(unique_timestamps) else None
    age_label = ' '.join(' '.join(parser.upload_text).split()) or None

    name = product.get('name')
    title = ' '.join(name.split()).strip() if isinstance(name, str) else None
    return VintedItemDetail(
        listing_id=expected_listing_id,
        listing_url=listing_url,
        title=title or None,
        price=ListingPrice('priced', amount, currency),
        posted_at=posted_at,
        image_urls=_product_images(product),
        age_label=age_label,
    )


def parse_vinted_item_page(text: str, expected_listing_id: str) -> VintedItemDetail:
    """Parse saved Vinted item HTML and verify exact canonical identity."""
    return _parse_detail(text, expected_listing_id)


@dataclass(frozen=True)
class VintedDetailResult:
    verdict: str  # 'pending_review', 'rejected', or 'needs_detail'
    reason: str
    original_price: Decimal | None = None
    original_currency: str | None = None
    price_pln: Decimal | None = None
    detail: VintedItemDetail | None = None
    offer: OfferRecord | None = None


def _aware_now(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be a timezone-aware datetime')
    return now


def _cap(value):
    try:
        cap = Decimal(str(value))
        if not cap.is_finite() or cap < 0:
            raise ValueError
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise ValueError('max_price must be a finite non-negative Decimal') from None
    return cap


def evaluate_vinted_detail(detail: VintedItemDetail, now: datetime,
                           max_price: Decimal = DEFAULT_MAX_PRICE, *, catalog=None,
                           fx=None, max_rate_age_days: int = DEFAULT_MAX_RATE_AGE_DAYS,
                           day_hours: int = 2, night_hours: int = 6) -> VintedDetailResult:
    """Decide a detail verified candidate without inventing price or time."""
    now = _aware_now(now)
    cap = _cap(max_price)
    if (isinstance(day_hours, bool) or not isinstance(day_hours, int) or day_hours < 1
            or isinstance(night_hours, bool) or not isinstance(night_hours, int) or night_hours < 1):
        raise ValueError('Freshness window hours must be positive integers')
    price = detail.price
    if price.kind != 'priced' or price.currency is None:
        return VintedDetailResult('needs_detail', 'detail price evidence is missing')
    try:
        amount = Decimal(str(price.amount))
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return VintedDetailResult('needs_detail', 'detail price evidence is ambiguous')
    quote = None
    if price.currency != 'PLN':
        if fx is None:
            return VintedDetailResult(
                'needs_detail', 'detail price currency is unsupported; no conversion performed')
        try:
            quote = quote_to_pln(amount, price.currency, fx, now, max_age_days=max_rate_age_days)
        except FxUnavailable as exc:
            return VintedDetailResult('needs_detail', str(exc))
        pln = quote.pln
    else:
        pln = amount
    evidence = dict(original_price=amount, original_currency=price.currency, price_pln=pln)
    suffix = f'; {quote.evidence}' if quote is not None else ''
    if pln > cap:
        return VintedDetailResult(
            'rejected', 'detail verified asking price is above asking-price cap' + suffix, **evidence)
    window = timedelta(hours=freshness_hours(now, day_hours, night_hours))
    relative_note = ''
    if detail.posted_at is not None:
        if detail.posted_at > now:
            return VintedDetailResult(
                'needs_detail', 'detail posting timestamp is after verification time')
        if now - detail.posted_at > window:
            return VintedDetailResult(
                'rejected', 'detail verified posting is outside the freshness window' + suffix, **evidence)
    else:
        ages = _relative_age_options(detail.age_label)
        if len(ages) > 1:
            return VintedDetailResult('needs_detail', 'detail relative posting age is ambiguous')
        if not ages:
            return VintedDetailResult(
                'needs_detail',
                'detail posting timestamp is missing and relative age is unavailable')
        if timedelta(minutes=ages[0]) > window:
            return VintedDetailResult(
                'rejected',
                'detail verified relative posting age is outside the freshness window'
                f' (label: {detail.age_label})' + suffix, **evidence)
        relative_note = f' (relative age: {detail.age_label})'
    if catalog is not None:
        if detail.posted_at is not None:
            verified_price = ListingPrice('priced', pln, 'PLN')
            listing = NormalizedListing(
                platform='vinted', listing_id=detail.listing_id, title=detail.title,
                listing_url=detail.listing_url, price=verified_price,
                posted_at=detail.posted_at.isoformat(), refreshed_at=None)
            checked = prefilter(listing, now, cap, catalog=catalog,
                                day_hours=day_hours, night_hours=night_hours)
        else:
            checked = _catalog_result(
                catalog.classify(detail.title), pln, amount, price.currency, 'relative',
                policy=getattr(catalog, 'policy', None))
        if checked.verdict == 'rejected':
            return VintedDetailResult('rejected', checked.reason + suffix, **evidence)
        if checked.verdict != 'pending_review':
            return VintedDetailResult('needs_detail', 'detail catalog eligibility is unverified')
        return VintedDetailResult(
            'pending_review', checked.reason + relative_note + suffix, **evidence)
    if detail.posted_at is not None:
        return VintedDetailResult(
            'pending_review', 'detail verified price and freshness' + suffix, **evidence)
    return VintedDetailResult(
        'pending_review', 'detail verified price and relative freshness' + relative_note + suffix,
        **evidence)


def _parse_failure_reason(exc: VintedDetailError):
    return f'detail verification failed ({exc.reason}): {exc}'


def _terminal_evidence_failure(reason: str) -> bool:
    """Only deterministic evidence failures are bounded; fetch/FX/time-skew waits stay retryable."""
    return not any(token in reason for token in (
        'NBP rate', 'after verification time', 'no conversion', 'detail fetch failed',
        '(interstitial)'))


def complete_vinted_detail(repository: Repository, claim, html_text: str,
                           now: datetime, max_price: Decimal = DEFAULT_MAX_PRICE, *,
                           catalog=None, fx=None, max_rate_age_days: int = DEFAULT_MAX_RATE_AGE_DAYS,
                           day_hours: int = 2, night_hours: int = 6,
                           retry_after_seconds: int = 0,
                           raise_interstitial: bool = False,
                           max_attempts: int | None = None) -> VintedDetailResult:
    """Verify a fenced needs_detail claim against saved item HTML for its listing.

    Missing, ambiguous, malformed, interstitial, or mismatched evidence keeps the
    offer in needs_detail and releases the claim, unless ``max_attempts`` bounds
    repeated deterministic evidence failures with a terminal rejection.  Only
    verified eligible detail evidence advances to pending_review; authoritative
    over-cap/stale evidence may reject.  No approval, delivery, or notification
    transition is performed.
    """
    if claim.stage != 'needs_detail':
        raise ValueError('Vinted detail completion requires a needs_detail claim')
    if max_attempts is not None and (
            isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1):
        raise ValueError('max_attempts must be a positive integer or None')
    now = _aware_now(now)
    _cap(max_price)
    record = repository.claimed_offer(claim)
    if record.platform != 'vinted':
        raise ValueError('Vinted detail completion requires a vinted offer')

    def _incomplete(reason: str, *, detail=None, terminal_eligible: bool = True) -> VintedDetailResult:
        attempts = repository.detail_evidence_attempts(claim.offer_id) + 1
        deterministic = terminal_eligible and _terminal_evidence_failure(reason)
        if max_attempts is not None and attempts >= max_attempts and deterministic:
            updated = repository.complete(
                claim, 'rejected',
                f'detail evidence unavailable after {attempts} attempts: {reason}')
            return VintedDetailResult('rejected', updated.reason, detail=detail, offer=updated)
        updated = repository.record_detail_incomplete(
            claim, reason, retry_after_seconds=retry_after_seconds,
            evidence_failure=deterministic)
        return VintedDetailResult('needs_detail', reason, detail=detail, offer=updated)

    try:
        detail = _parse_detail(html_text, record.listing_id)
    except VintedDetailInterstitialError:
        if raise_interstitial:
            raise
        reason = _parse_failure_reason(VintedDetailInterstitialError(
            'Vinted item page is a session-refresh interstitial, not a detail page'))
        updated = repository.record_detail_incomplete(
            claim, reason, retry_after_seconds=retry_after_seconds)
        return VintedDetailResult('needs_detail', reason, offer=updated)
    except VintedDetailError as exc:
        return _incomplete(_parse_failure_reason(exc))
    result = evaluate_vinted_detail(
        detail, now, max_price, catalog=catalog, fx=fx,
        max_rate_age_days=max_rate_age_days, day_hours=day_hours, night_hours=night_hours)
    if result.verdict == 'needs_detail':
        return _incomplete(result.reason, detail=detail)
    updated = repository.complete(
        claim, result.verdict, result.reason,
        original_price=result.original_price,
        original_currency=result.original_currency,
        price_pln=result.price_pln,
    )
    return VintedDetailResult(
        result.verdict, result.reason, result.original_price,
        result.original_currency, result.price_pln, detail=detail, offer=updated)
