"""Deterministic prefilter for normalized listings."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from .listings import NormalizedListing

WARSAW = ZoneInfo('Europe/Warsaw')
DEFAULT_MAX_PRICE = Decimal('60')
_DAY_WINDOW_HOURS = 2
_NIGHT_WINDOW_HOURS = 6


@dataclass(frozen=True)
class PrefilterResult:
    verdict: str  # 'pending_review' or 'rejected'
    reason: str
    price_pln: Decimal | None = None
    original_price: Decimal | None = None
    original_currency: str | None = None
    freshness_source: str | None = None


def _aware_now(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be a timezone-aware datetime')
    return now


def freshness_hours(now: datetime, day_hours: int = _DAY_WINDOW_HOURS,
                    night_hours: int = _NIGHT_WINDOW_HOURS) -> int:
    """Warsaw midnight (inclusive) to 06:00 (exclusive) is night, otherwise day."""
    hour = _aware_now(now).astimezone(WARSAW).hour
    return night_hours if hour < 6 else day_hours


def _parse_time(value):
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('timestamp is naive')
        return value
    if not isinstance(value, str) or not value:
        raise ValueError('timestamp is missing')
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('timestamp is naive')
    return parsed


def _price(listing: NormalizedListing, max_price: Decimal):
    price = listing.price
    if price.kind == 'swap':
        return None, 'swap-only offer'
    if price.kind == 'free':
        return Decimal('0'), None
    if price.kind != 'priced' or price.currency != 'PLN':
        return None, 'no verified PLN asking price'
    try:
        amount = Decimal(str(price.amount))
        if not amount.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None, 'invalid asking price'
    if amount < 0:
        return None, 'invalid asking price'
    if amount > max_price:
        return None, 'above asking-price cap'
    return amount, None


def _catalog_result(decision, amount, original_price, original_currency, freshness_source,
                    policy=None):
    if decision.status == 'eligible':
        return PrefilterResult('pending_review',
                               'prefilter passed; catalog match ' + ', '.join(decision.set_nums),
                               amount, original_price, original_currency, freshness_source)
    if decision.status == 'accessory_only':
        return PrefilterResult('rejected', 'catalog listing is accessory-only')
    if decision.status == 'ambiguous':
        return PrefilterResult('pending_review', 'prefilter passed; ambiguous catalog identity',
                               amount, original_price, original_currency, freshness_source)
    if decision.status == 'rejected':
        reasons = set(decision.reasons)
        low = getattr(policy, 'min_year', 1994)
        high = getattr(policy, 'max_year', 2002)
        if reasons == {'year'}:
            reason = f'catalog set outside {low}-{high} vintage range'
        elif reasons == {'excluded_theme'}:
            reason = 'catalog set in excluded theme'
        else:
            reason = 'catalog set outside vintage policy (year and excluded theme)'
        return PrefilterResult('rejected', reason)
    return PrefilterResult('pending_review', 'prefilter passed; catalog identity not confirmed',
                           amount, original_price, original_currency, freshness_source)


def _validate_hours(day_hours: int, night_hours: int):
    for value in (day_hours, night_hours):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 168:
            raise ValueError('Freshness window hours must be positive integers')


def prefilter(listing: NormalizedListing, now: datetime, max_price: Decimal = DEFAULT_MAX_PRICE,
              *, catalog=None, day_hours: int = _DAY_WINDOW_HOURS,
              night_hours: int = _NIGHT_WINDOW_HOURS) -> PrefilterResult:
    now = _aware_now(now)
    _validate_hours(day_hours, night_hours)
    try:
        cap = Decimal(str(max_price))
        if not cap.is_finite() or cap < 0:
            raise ValueError
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise ValueError('max_price must be a finite non-negative Decimal')

    amount, price_reason = _price(listing, cap)
    if price_reason is not None:
        return PrefilterResult('rejected', price_reason)
    original_price = amount
    original_currency = 'PLN'

    try:
        posted = _parse_time(listing.posted_at)
        if posted > now:
            raise ValueError('posting is after now')
    except (ValueError, TypeError, OverflowError, OSError):
        return PrefilterResult('rejected', 'invalid original posting timestamp')

    window = timedelta(hours=freshness_hours(now, day_hours, night_hours))
    if now - posted <= window:
        if catalog is not None:
            return _catalog_result(catalog.classify(listing.title), amount, original_price,
                                   original_currency, 'posted',
                                   policy=getattr(catalog, 'policy', None))
        return PrefilterResult('pending_review', 'prefilter passed', amount, original_price,
                               original_currency, 'posted')

    try:
        refreshed = _parse_time(listing.refreshed_at)
        if refreshed < posted or refreshed > now:
            raise ValueError('refresh is outside posting/now range')
    except (ValueError, TypeError, OverflowError, OSError):
        return PrefilterResult('rejected', 'outside posting window; refresh timestamp missing or invalid')

    if now - refreshed > window:
        return PrefilterResult('rejected', 'outside posting and refresh window')
    if catalog is not None:
        return _catalog_result(catalog.classify(listing.title), amount, original_price,
                               original_currency, 'refreshed',
                               policy=getattr(catalog, 'policy', None))
    return PrefilterResult('pending_review', 'prefilter passed', amount, original_price,
                           original_currency, 'refreshed')
