import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from offer_watcher.ingestion import VINTED_DETAIL_REASON
from offer_watcher.listings import ListingPrice
from offer_watcher.models import Offer, OfferEvent
from offer_watcher.repository import Observation, Repository, StaleClaim
from offer_watcher.vinted_detail import (
    VintedDetailAmbiguousError,
    VintedDetailIdentityError,
    VintedDetailInterstitialError,
    VintedDetailMalformedError,
    complete_vinted_detail,
    evaluate_vinted_detail,
    parse_vinted_item_page,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures'
DETAIL = FIXTURES / 'vinted_detail_synthetic.html'
INTERSTITIAL = FIXTURES / 'vinted_interstitial_synthetic.html'
NOW = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)


def page(listing_id='111', price='50', currency='PLN', *, html_time=None,
         product_fields=None, offer_fields=None, canonical=True, og_url=True,
         offer_url=True, product_url=False, body=''):
    offer = {'@type': 'Offer', 'priceCurrency': currency, 'price': price}
    if offer_url is not False:
        offer['url'] = offer_url if isinstance(offer_url, str) else (
            f'https://www.vinted.pl/items/{listing_id}-synthetic-slug')
    if offer_fields:
        offer.update(offer_fields)
    product = {'@type': 'Product', 'name': 'LEGO Synthetic 1001', 'description': 'private',
               'offers': offer}
    if product_url:
        product['url'] = f'https://www.vinted.pl/items/{listing_id}'
    if product_fields:
        product.update(product_fields)
    head = []
    if canonical is not False:
        href = canonical if isinstance(canonical, str) else (
            f'https://www.vinted.pl/items/{listing_id}-slug')
        head.append(f'<link rel="canonical" href="{href}">')
    if og_url is not False:
        value = og_url if isinstance(og_url, str) else (
            f'https://www.vinted.pl/items/{listing_id}-slug')
        head.append(f'<meta property="og:url" content="{value}">')
    timestamp = '' if html_time is None else (
        f'<div itemprop="upload_date"><time datetime="{html_time}">2 godz.</time></div>')
    return ('<!doctype html><html><head>' + ''.join(head)
            + '<script type="application/ld+json">'
            + json.dumps(product, ensure_ascii=False) + '</script></head><body>'
            + timestamp + body + '</body></html>')


def migrate(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    url = f'sqlite:///{path}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    return url


def snapshot(url):
    engine = create_engine(url)
    try:
        with Session(engine) as session:
            offers = {row.listing_id: row for row in session.scalars(select(Offer))}
            events = list(session.scalars(select(OfferEvent).order_by(OfferEvent.id)))
        return offers, events
    finally:
        engine.dispose()


def claimed_repo(tmp_path, listing_id='111'):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    repo.ingest(Observation('lego-vintage', 'vinted', listing_id, 'needs_detail',
                            VINTED_DETAIL_REASON, title='LEGO Synthetic 1001'))
    claim = repo.claim('needs_detail', 'detail-worker', 1, 60)[0]
    return repo, url, claim


def test_synthetic_detail_fixture_extracts_authoritative_price_and_explicit_time():
    detail = parse_vinted_item_page(DETAIL.read_text(encoding='utf-8'), '111')
    assert detail.listing_id == '111'
    assert detail.listing_url == 'https://www.vinted.pl/items/111'
    assert detail.title == 'LEGO Synthetic Castle 1001'
    assert detail.price == ListingPrice('priced', Decimal('50'), 'PLN')
    assert detail.posted_at == datetime(2026, 1, 15, 9, 30, tzinfo=timezone.utc)
    assert not hasattr(detail, 'description')
    assert parse_vinted_item_page(DETAIL.read_text(encoding='utf-8'), '111') == detail


def test_detail_identity_must_exactly_match_expected_id_and_host():
    for change in (
        {'canonical': 'https://www.vinted.pl/items/222-slug'},
        {'og_url': 'https://www.vinted.pl/items/222-slug'},
        {'offer_url': 'https://www.vinted.pl/items/222-slug'},
        {'offer_url': 'https://vinted.com/items/111'},
        {'offer_url': 'https://user@www.vinted.pl/items/111'},
        {'offer_url': 'https://www.vinted.pl/items/111?ref=catalog'},
        {'offer_url': 'https://www.vinted.pl/items/111#fragment'},
        {'offer_url': '/items/111'},
        {'offer_url': 'https://www.vinted.pl/items/0111'},
    ):
        with pytest.raises((VintedDetailIdentityError, VintedDetailMalformedError)):
            parse_vinted_item_page(page(**change), '111')

    with pytest.raises(VintedDetailAmbiguousError, match='canonical identity'):
        parse_vinted_item_page(page(canonical=False, og_url=False, offer_url=False), '111')
    with pytest.raises(VintedDetailMalformedError):
        parse_vinted_item_page(page(canonical=''), '111')
    with pytest.raises(ValueError, match='expected_listing_id'):
        parse_vinted_item_page(page(), '0111')


def test_interstitial_and_malformed_pages_are_distinct_rejections():
    with pytest.raises(VintedDetailInterstitialError) as exc:
        parse_vinted_item_page(INTERSTITIAL.read_text(encoding='utf-8'), '111')
    assert exc.value.reason == 'interstitial'

    for text in ('', '<html><body>no product JSON-LD</body></html>',
                 '<script type="application/ld+json">not-json</script>'):
        with pytest.raises(VintedDetailMalformedError) as caught:
            parse_vinted_item_page(text, '111')
        assert caught.value.reason == 'malformed'
    with pytest.raises(VintedDetailMalformedError):
        parse_vinted_item_page(b'<html></html>', '111')


def test_product_offer_ambiguity_and_missing_or_bad_price_currency_are_rejected():
    for bad_price in (True, -1, '50,00', '50 zł', 'NaN', None, []):
        with pytest.raises(VintedDetailMalformedError):
            parse_vinted_item_page(page(price=bad_price), '111')
    for bad_currency in ('', 'EURO', 'PL', None, 1):
        with pytest.raises(VintedDetailMalformedError):
            parse_vinted_item_page(page(currency=bad_currency), '111')
    with pytest.raises(VintedDetailMalformedError):
        parse_vinted_item_page(page(offer_fields={'priceCurrency': 'PLN'}, price=''), '111')

    product = {'@type': 'Product', 'offers': [
        {'@type': 'Offer', 'price': 50, 'priceCurrency': 'PLN'},
        {'@type': 'Offer', 'price': 60, 'priceCurrency': 'PLN'}]}
    text = ('<html><head><link rel="canonical" href="https://www.vinted.pl/items/111">'
            '<script type="application/ld+json">' + json.dumps(product) + '</script></head></html>')
    with pytest.raises(VintedDetailAmbiguousError):
        parse_vinted_item_page(text, '111')

    duplicate = ('<script type="application/ld+json">'
                 + json.dumps({'@type': 'Product', 'url': 'https://www.vinted.pl/items/111',
                               'offers': {'price': 50, 'priceCurrency': 'PLN'}})
                 + '</script><script type="application/ld+json">'
                 + json.dumps({'@type': 'Product', 'url': 'https://www.vinted.pl/items/111',
                               'offers': {'price': 50, 'priceCurrency': 'PLN'}})
                 + '</script>')
    with pytest.raises(VintedDetailAmbiguousError):
        parse_vinted_item_page(duplicate, '111')


def test_price_and_list_shape_variants_and_lowercase_currency():
    assert parse_vinted_item_page(page(price='60.00', currency='pln'), '111').price == \
        ListingPrice('priced', Decimal('60.00'), 'PLN')
    assert parse_vinted_item_page(page(price=200, currency='DKK'), '111').price == \
        ListingPrice('priced', Decimal('200'), 'DKK')
    wrapped = ('<html><head><link rel="canonical" href="https://www.vinted.pl/items/111">'
               '<script type="application/ld+json">'
               + json.dumps({'@context': 'https://schema.org', '@graph': [
                   {'@type': 'Organization', 'name': 'Vinted'},
                   {'@type': 'Product', 'name': 'LEGO', 'offers': {
                       '@type': 'Offer', 'price': 50, 'priceCurrency': 'PLN'}}]})
               + '</script></head></html>')
    assert parse_vinted_item_page(wrapped, '111').price == ListingPrice('priced', Decimal('50'), 'PLN')


def test_relative_age_label_is_never_converted_into_a_timestamp():
    text = page(body='<div itemprop="upload_date"><span>godziny</span></div>',
                offer_fields={'datePosted': None})
    detail = parse_vinted_item_page(text, '111')
    assert detail.posted_at is None
    result = evaluate_vinted_detail(detail, NOW)
    assert result.verdict == 'needs_detail'
    assert 'timestamp is missing' in result.reason
    assert result.original_price is None and result.price_pln is None


def test_measured_relative_age_labels_verify_freshness_without_a_timestamp():
    fresh = parse_vinted_item_page(
        page(body='<div itemprop="upload_date"><span>36 min ago</span></div>'), '111')
    assert fresh.posted_at is None and fresh.age_label == '36 min ago'
    result = evaluate_vinted_detail(fresh, NOW)
    assert result.verdict == 'pending_review'
    assert 'relative freshness' in result.reason and '36 min ago' in result.reason

    for body, verdict in (
        ('<div itemprop="upload_date"><span>1 godz.</span></div>', 'pending_review'),
        ('<div itemprop="upload_date"><span>3 hours ago</span></div>', 'rejected'),
        ('<div itemprop="upload_date"><span>2 dni</span></div>', 'rejected'),
        ('<div itemprop="upload_date"><span>5 days ago</span></div>', 'rejected'),
        ('<div itemprop="upload_date"><span>wczoraj</span></div>', 'needs_detail'),
    ):
        detail = parse_vinted_item_page(page(body=body), '111')
        assert detail.posted_at is None
        evaluated = evaluate_vinted_detail(detail, NOW)
        assert evaluated.verdict == verdict
        if verdict == 'rejected':
            assert 'freshness window' in evaluated.reason
        if verdict == 'needs_detail':
            assert 'timestamp is missing' in evaluated.reason

    ambiguous = parse_vinted_item_page(
        page(body='<div itemprop="upload_date"><span>1 hour ago</span>'
                  '<span>2 hours ago</span></div>'), '111')
    assert evaluate_vinted_detail(ambiguous, NOW).verdict == 'needs_detail'


def test_relative_age_uses_catalog_settings_without_inventing_a_timestamp():
    from offer_watcher.catalog import load_catalog_dir
    catalog = load_catalog_dir(FIXTURES / 'rebrickable')
    detail = parse_vinted_item_page(
        page(product_fields={'name': 'LEGO 1001 Start Castle'},
             body='<div itemprop="upload_date"><span>36 min ago</span></div>'), '111')
    result = evaluate_vinted_detail(detail, NOW, catalog=catalog)
    assert result.verdict == 'pending_review'
    assert 'catalog match 1001-1' in result.reason
    assert 'relative age' in result.reason and detail.posted_at is None


def test_explicit_timestamps_require_timezone_and_must_not_conflict():
    naive = page(offer_fields={'datePosted': '2026-01-15T10:30:00'})
    with pytest.raises(VintedDetailAmbiguousError, match='timezone'):
        parse_vinted_item_page(naive, '111')
    bad = page(offer_fields={'datePosted': 'not-a-time'})
    with pytest.raises(VintedDetailMalformedError):
        parse_vinted_item_page(bad, '111')
    conflict = page(html_time='2026-01-15T10:30:00+01:00',
                    offer_fields={'datePosted': '2026-01-15T10:00:00Z'})
    with pytest.raises(VintedDetailAmbiguousError, match='conflicting'):
        parse_vinted_item_page(conflict, '111')

    same_instant = page(html_time='2026-01-15T10:30:00+01:00',
                        product_fields={'datePublished': '2026-01-15T09:30:00Z'})
    assert parse_vinted_item_page(same_instant, '111').posted_at == \
        datetime(2026, 1, 15, 9, 30, tzinfo=timezone.utc)
    offer_time = page(offer_fields={'datePosted': '2026-01-15T10:30:00+02:00'})
    assert parse_vinted_item_page(offer_time, '111').posted_at == \
        datetime(2026, 1, 15, 8, 30, tzinfo=timezone.utc)


def test_evaluation_boundaries_currency_cap_and_freshness():
    eligible = parse_vinted_item_page(DETAIL.read_text(encoding='utf-8'), '111')
    ok = evaluate_vinted_detail(eligible, NOW)
    assert ok.verdict == 'pending_review'
    assert (ok.original_price, ok.original_currency, ok.price_pln) == \
        (Decimal('50'), 'PLN', Decimal('50'))

    at_cap = parse_vinted_item_page(page(price=60, html_time='2026-01-15T09:00:00Z'), '111')
    assert evaluate_vinted_detail(at_cap, NOW).verdict == 'pending_review'
    over = parse_vinted_item_page(page(price='60.01', html_time='2026-01-15T09:00:00Z'), '111')
    rejected = evaluate_vinted_detail(over, NOW)
    assert rejected.verdict == 'rejected' and 'above asking-price cap' in rejected.reason
    assert rejected.original_price == Decimal('60.01')

    stale = parse_vinted_item_page(page(html_time='2026-01-15T08:30:00Z'), '111')
    stale_result = evaluate_vinted_detail(stale, NOW)
    assert stale_result.verdict == 'rejected' and 'freshness window' in stale_result.reason
    assert stale_result.price_pln == Decimal('50')

    future = parse_vinted_item_page(page(html_time='2026-01-15T12:00:00Z'), '111')
    assert evaluate_vinted_detail(future, NOW).verdict == 'needs_detail'

    for currency in ('EUR', 'DKK'):
        foreign = parse_vinted_item_page(
            page(price=10, currency=currency, html_time='2026-01-15T10:30:00+01:00'), '111')
        result = evaluate_vinted_detail(foreign, NOW)
        assert result.verdict == 'needs_detail' and 'no conversion' in result.reason
        assert result.price_pln is None and result.original_price is None


def test_offline_completion_advances_verified_candidate_atomically(tmp_path):
    repo, url, claim = claimed_repo(tmp_path)
    try:
        result = complete_vinted_detail(
            repo, claim, DETAIL.read_text(encoding='utf-8'), NOW)
    finally:
        repo.engine.dispose()
    assert result.verdict == 'pending_review'
    assert result.offer.review_status == 'pending_review'
    offers, events = snapshot(url)
    offer = offers['111']
    assert offer.delivery_status == 'pending' and offer.lease_token is None
    assert offer.original_price == Decimal('50')
    assert offer.original_currency == 'PLN' and offer.price_pln == Decimal('50')
    assert offer.reason == result.reason == 'detail verified price and freshness'
    assert [(e.event_type, e.stage, e.details) for e in events] == [
        ('ingested', 'prefilter', None), ('transition', 'needs_detail', 'pending_review')]
    assert events[-1].reason == result.reason
    assert offer.review_status not in ('approved',)


def test_offline_completion_rejects_over_cap_and_stale_with_price_evidence(tmp_path):
    for text, expected_reason in (
        (page(price='60.01', html_time='2026-01-15T10:30:00+01:00'), 'above asking-price cap'),
        (page(price=50, html_time='2026-01-15T08:30:00Z'), 'freshness window'),
    ):
        repo, url, claim = claimed_repo(tmp_path / str(abs(hash(expected_reason))))
        try:
            result = complete_vinted_detail(repo, claim, text, NOW)
        finally:
            repo.engine.dispose()
        assert result.verdict == 'rejected' and expected_reason in result.reason
        offer = snapshot(url)[0]['111']
        assert offer.review_status == 'rejected'
        assert offer.original_currency == 'PLN' and offer.price_pln == result.original_price
        assert snapshot(url)[1][-1].details == 'rejected'


def test_offline_completion_keeps_missing_ambiguous_foreign_and_mismatch_needs_detail(tmp_path):
    cases = [
        page(html_time=None),
        page(price=10, currency='EUR', html_time='2026-01-15T10:30:00+01:00'),
        page(listing_id='111', offer_url='https://www.vinted.pl/items/222-slug'),
        '<html><body>not a detail page</body></html>',
        INTERSTITIAL.read_text(encoding='utf-8'),
    ]
    for index, text in enumerate(cases):
        repo, url, claim = claimed_repo(tmp_path / f'case-{index}')
        try:
            result = complete_vinted_detail(repo, claim, text, NOW)
            offers, events = snapshot(url)
            offer = offers['111']
            assert offer.review_status == 'needs_detail'
            assert offer.reason == result.reason and offer.lease_token is None
            assert offer.original_price is None and offer.price_pln is None
            assert events[-1].event_type == 'detail_incomplete'
            assert events[-1].reason == result.reason
            assert offer.review_status not in ('approved', 'rejected')
            again = repo.claim('needs_detail', 'second-worker', 1, 60)
        finally:
            repo.engine.dispose()
        assert result.verdict == 'needs_detail'
        assert again and again[0].offer_id == claim.offer_id


def test_repeated_deterministic_detail_failures_are_bounded(tmp_path):
    repo, url, claim = claimed_repo(tmp_path)
    text = page(html_time=None)
    try:
        first = complete_vinted_detail(repo, claim, text, NOW, max_attempts=3)
        assert first.verdict == 'needs_detail'
        claim = repo.claim('needs_detail', 'detail-worker', 1, 60)[0]
        second = complete_vinted_detail(repo, claim, text, NOW, max_attempts=3)
        assert second.verdict == 'needs_detail'
        claim = repo.claim('needs_detail', 'detail-worker', 1, 60)[0]
        third = complete_vinted_detail(repo, claim, text, NOW, max_attempts=3)
        assert third.verdict == 'rejected' and 'after 3 attempts' in third.reason
        offer = snapshot(url)[0]['111']
        assert offer.review_status == 'rejected' and offer.reason == third.reason
        events = snapshot(url)[1]
        assert [event.event_type for event in events] == [
            'ingested', 'detail_incomplete', 'detail_incomplete', 'transition']
        assert events[-1].details == 'rejected'
    finally:
        repo.engine.dispose()


def test_fx_unavailable_detail_retry_is_not_bounded(tmp_path):
    repo, url, claim = claimed_repo(tmp_path)
    text = page(price=10, currency='EUR', html_time=None)
    try:
        result = complete_vinted_detail(repo, claim, text, NOW, max_attempts=1)
        assert result.verdict == 'needs_detail' and 'no conversion' in result.reason
        assert snapshot(url)[0]['111'].review_status == 'needs_detail'
    finally:
        repo.engine.dispose()


def test_acquisition_failures_do_not_count_toward_evidence_attempt_bound(tmp_path):
    repo, url, claim = claimed_repo(tmp_path)
    text = page(html_time=None)
    try:
        for _ in range(5):
            repo.record_detail_incomplete(claim, 'detail fetch failed (acquisition_failed)')
            claim = repo.claim('needs_detail', 'detail-worker', 1, 60)[0]
        first = complete_vinted_detail(repo, claim, text, NOW, max_attempts=2)
        assert first.verdict == 'needs_detail'
        claim = repo.claim('needs_detail', 'detail-worker', 1, 60)[0]
        second = complete_vinted_detail(repo, claim, text, NOW, max_attempts=2)
        assert second.verdict == 'rejected' and 'after 2 attempts' in second.reason
    finally:
        repo.engine.dispose()


def test_historical_unmarked_detail_events_do_not_consume_attempt_budget(tmp_path):
    repo, url, claim = claimed_repo(tmp_path)
    text = page(html_time=None)
    try:
        with repo.engine.begin() as conn:
            for _ in range(275):
                conn.execute(OfferEvent.__table__.insert().values(
                    offer_id=claim.offer_id, event_type='detail_incomplete',
                    occurred_at=datetime.now(timezone.utc), stage='needs_detail',
                    reason='detail explicit posting timestamp is missing', details='needs_detail'))
        first = complete_vinted_detail(repo, claim, text, NOW, max_attempts=2)
        assert first.verdict == 'needs_detail'
        claim = repo.claim('needs_detail', 'detail-worker', 1, 60)[0]
        second = complete_vinted_detail(repo, claim, text, NOW, max_attempts=2)
        assert second.verdict == 'rejected' and 'after 2 attempts' in second.reason
    finally:
        repo.engine.dispose()


def test_stale_or_expired_claim_cannot_complete_or_defer(tmp_path):
    repo, url, claim = claimed_repo(tmp_path)
    try:
        with repo.engine.begin() as conn:
            conn.execute(Offer.__table__.update().where(Offer.id == claim.offer_id)
                         .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))
        with pytest.raises(StaleClaim):
            complete_vinted_detail(repo, claim, DETAIL.read_text(encoding='utf-8'), NOW)
        with pytest.raises(StaleClaim):
            repo.record_detail_incomplete(claim, 'late')
    finally:
        repo.engine.dispose()
    offer = snapshot(url)[0]['111']
    assert offer.review_status == 'needs_detail' and offer.original_price is None


def test_completion_price_update_and_audit_roll_back_together(tmp_path):
    repo, url, claim = claimed_repo(tmp_path)

    def fail_event(conn, cursor, statement, parameters, context, executemany):
        if statement.lower().startswith('insert into offer_events'):
            raise RuntimeError('event failure')

    event.listen(repo.engine, 'before_cursor_execute', fail_event)
    try:
        with pytest.raises(RuntimeError, match='event failure'):
            complete_vinted_detail(repo, claim, DETAIL.read_text(encoding='utf-8'), NOW)
    finally:
        event.remove(repo.engine, 'before_cursor_execute', fail_event)
        repo.engine.dispose()
    offer = snapshot(url)[0]['111']
    assert offer.review_status == 'needs_detail'
    assert offer.original_price is None and offer.lease_token == claim.token
    assert len(snapshot(url)[1]) == 1


def test_completion_requires_valid_detail_claim_and_vinted_platform(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    try:
        repo.ingest(Observation('lego-vintage', 'olx', '111', 'needs_detail', VINTED_DETAIL_REASON))
        claim = repo.claim('needs_detail', 'worker', 1, 60)[0]
        with pytest.raises(ValueError, match='vinted offer'):
            complete_vinted_detail(repo, claim, DETAIL.read_text(encoding='utf-8'), NOW)
        offer = snapshot(url)[0]['111']
        assert offer.review_status == 'needs_detail'
        assert offer.reason == VINTED_DETAIL_REASON
        assert len(snapshot(url)[1]) == 1
    finally:
        repo.engine.dispose()
