from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from offer_watcher.listings import ListingPrice, NormalizedListing
from offer_watcher.prefilter import freshness_hours, prefilter

WARSAW = ZoneInfo('Europe/Warsaw')
DAY_NOW = datetime(2026, 1, 15, 12, 0, tzinfo=WARSAW)
_UNSET = object()


def listing(price=None, posted: object = _UNSET, refreshed=None, listing_id='1'):
    if posted is _UNSET:
        posted_at = (DAY_NOW - timedelta(minutes=30)).isoformat()
    else:
        posted_at = cast(str | None, posted)
    if price is None:
        price = ListingPrice('priced', '10', 'PLN')
    return NormalizedListing('olx', listing_id, 'title', 'https://www.olx.pl/d/oferta/1.html',
                             price, posted_at, refreshed)


def test_freshness_hours_warsaw_midnight_to_0600():
    assert freshness_hours(datetime(2026, 1, 15, 23, 59, 59, tzinfo=WARSAW)) == 2
    assert freshness_hours(datetime(2026, 1, 16, 0, 0, tzinfo=WARSAW)) == 6
    assert freshness_hours(datetime(2026, 1, 16, 5, 59, 59, tzinfo=WARSAW)) == 6
    assert freshness_hours(datetime(2026, 1, 16, 6, 0, tzinfo=WARSAW)) == 2
    assert freshness_hours(datetime(2026, 1, 15, 4, 30, tzinfo=ZoneInfo('UTC'))) == 6
    assert freshness_hours(datetime(2026, 1, 15, 5, 0, tzinfo=ZoneInfo('UTC'))) == 2
    with pytest.raises(ValueError):
        freshness_hours(datetime(2026, 1, 15, 12, 0))


def test_price_cap_is_inclusive_and_free_and_swap_are_explicit():
    at_cap = prefilter(listing(price=ListingPrice('priced', '60.00', 'PLN')), DAY_NOW)
    assert at_cap.verdict == 'pending_review'
    assert at_cap.price_pln == Decimal('60')
    assert at_cap.original_price == Decimal('60') and at_cap.original_currency == 'PLN'

    over = prefilter(listing(price=ListingPrice('priced', '60.01', 'PLN')), DAY_NOW)
    assert over.verdict == 'rejected' and over.reason == 'above asking-price cap'

    free = prefilter(listing(price=ListingPrice('free')), DAY_NOW)
    assert free.verdict == 'pending_review' and free.price_pln == Decimal('0')

    swap = prefilter(listing(price=ListingPrice('swap')), DAY_NOW)
    assert swap.verdict == 'rejected' and swap.reason == 'swap-only offer'

    foreign = prefilter(listing(price=ListingPrice('priced', '10', 'USD')), DAY_NOW)
    assert foreign.verdict == 'rejected' and foreign.reason == 'no verified PLN asking price'

    missing = prefilter(listing(price=ListingPrice('unknown')), DAY_NOW)
    assert missing.verdict == 'rejected' and missing.reason == 'no verified PLN asking price'


@pytest.mark.parametrize('amount', [None, 'abc', '12,50', 'NaN', 'Infinity', '-1', Decimal('NaN'), True, [], {}])
def test_invalid_pln_prices_rejected(amount):
    result = prefilter(listing(price=ListingPrice('priced', amount, 'PLN')), DAY_NOW)
    assert result.verdict == 'rejected' and result.reason == 'invalid asking price'
    assert result.price_pln is None and result.original_price is None


def test_invalid_max_price_argument():
    for bad in (Decimal('-1'), Decimal('NaN'), Decimal('Infinity'), 'abc'):
        with pytest.raises(ValueError):
            prefilter(listing(), DAY_NOW, bad)  # type: ignore[arg-type]


def test_posting_window_boundaries_inclusive():
    posted = (DAY_NOW - timedelta(hours=2)).isoformat()
    result = prefilter(listing(posted=posted), DAY_NOW)
    assert result.verdict == 'pending_review' and result.freshness_source == 'posted'

    too_old = (DAY_NOW - timedelta(hours=2, seconds=1)).isoformat()
    result = prefilter(listing(posted=too_old), DAY_NOW)
    assert result.verdict == 'rejected'
    assert result.reason == 'outside posting window; refresh timestamp missing or invalid'

    exact_now = prefilter(listing(posted=DAY_NOW.isoformat()), DAY_NOW)
    assert exact_now.verdict == 'pending_review' and exact_now.freshness_source == 'posted'


@pytest.mark.parametrize('posted', [
    None, '', 'not-a-time', '2026-01-15T11:30:00',
    (DAY_NOW + timedelta(seconds=1)).isoformat(),
])
def test_invalid_or_future_posting_times_rejected(posted):
    result = prefilter(listing(posted=posted), DAY_NOW)
    assert result.verdict == 'rejected' and result.reason == 'invalid original posting timestamp'


def test_valid_refresh_boundaries_and_rejections():
    old_post = (DAY_NOW - timedelta(hours=10)).isoformat()
    refreshed = (DAY_NOW - timedelta(hours=2)).isoformat()
    result = prefilter(listing(posted=old_post, refreshed=refreshed), DAY_NOW)
    assert result.verdict == 'pending_review' and result.freshness_source == 'refreshed'

    too_old = (DAY_NOW - timedelta(hours=2, seconds=1)).isoformat()
    result = prefilter(listing(posted=old_post, refreshed=too_old), DAY_NOW)
    assert result.verdict == 'rejected' and result.reason == 'outside posting and refresh window'

    for bad in (None, '', 'bad',
                (DAY_NOW - timedelta(hours=11)).isoformat(),
                (DAY_NOW + timedelta(seconds=1)).isoformat()):
        result = prefilter(listing(posted=old_post, refreshed=bad), DAY_NOW)
        assert result.verdict == 'rejected'
        assert result.reason == 'outside posting window; refresh timestamp missing or invalid'


def test_night_window_is_six_hours_and_day_window_two():
    night = datetime(2026, 1, 15, 3, 0, tzinfo=WARSAW)
    posted = (night - timedelta(hours=6)).isoformat()
    assert prefilter(listing(posted=posted), night).verdict == 'pending_review'
    rejected = prefilter(listing(posted=(night - timedelta(hours=6, seconds=1)).isoformat()), night)
    assert rejected.verdict == 'rejected'
    old_post = (night - timedelta(hours=12)).isoformat()
    refreshed = (night - timedelta(hours=6)).isoformat()
    assert prefilter(listing(posted=old_post, refreshed=refreshed), night).freshness_source == 'refreshed'
    assert prefilter(listing(posted=old_post,
                             refreshed=(night - timedelta(hours=6, seconds=1)).isoformat()), night).verdict == 'rejected'

    morning = datetime(2026, 1, 15, 6, 0, tzinfo=WARSAW)
    assert prefilter(listing(posted=(morning - timedelta(hours=3)).isoformat()), morning).verdict == 'rejected'


def test_naive_now_is_rejected():
    with pytest.raises(ValueError):
        prefilter(listing(posted=DAY_NOW.isoformat()), datetime(2026, 1, 15, 12, 0))


def test_configured_freshness_windows_override_defaults():
    posted = (DAY_NOW - timedelta(hours=3)).isoformat()
    assert prefilter(listing(posted=posted), DAY_NOW).verdict == 'rejected'
    result = prefilter(listing(posted=posted), DAY_NOW, day_hours=24, night_hours=6)
    assert result.verdict == 'pending_review' and result.freshness_source == 'posted'
    with pytest.raises(ValueError):
        prefilter(listing(posted=posted), DAY_NOW, day_hours=0)
