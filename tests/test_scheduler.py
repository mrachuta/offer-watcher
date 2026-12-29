from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import threading
import time

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from offer_watcher.catalog import CatalogDecision
from offer_watcher.config import load_config
from offer_watcher.fx import NbpTable
from offer_watcher.ingestion import VINTED_DETAIL_REASON
from offer_watcher.listings import ParseResult
from offer_watcher.models import Offer, OfferEvent, ScrapeRun
from offer_watcher.olx import olx_search_url
from offer_watcher.repository import Observation, Repository, StaleClaim
from offer_watcher.scheduler import run_tick
from offer_watcher.state import RuntimeStore, TickLockLost
from offer_watcher.transports import AcquisitionError, FixtureTransport
from offer_watcher.triage import (
    VINTED_NO_IMAGE_REASON, VINTED_TRIAGE_REASON, route_vinted_card,
    usable_image_urls,
)
from offer_watcher.vinted import VintedBrowserAdapter, vinted_item_url, vinted_search_url
from offer_watcher.vinted_detail import complete_vinted_detail

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures'
MANIFEST = FIXTURES / 'tick_fixtures.json'
NOW = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)
APP, WATCHERS = load_config(ROOT / 'configs/app.yaml', ROOT / 'configs/watchers')
BASE = WATCHERS[0]


def migrate(path):
    url = f'sqlite:///{path}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    return url


def configure(platform, *, queries=None, max_detail_fetches=None, interval_seconds=None,
              rules=None):
    cfg = BASE.platforms[platform]
    updates = {}
    if queries is not None:
        updates['queries'] = queries
    if max_detail_fetches is not None:
        updates['max_detail_fetches'] = max_detail_fetches
    if interval_seconds is not None:
        updates['interval_seconds'] = interval_seconds
    if updates:
        cfg = cfg.model_copy(update=updates)
    rule_cfg = BASE.rules.model_copy(update=rules or {})
    return BASE.model_copy(update={
        'platforms': {**BASE.platforms, platform: cfg}, 'rules': rule_cfg})


def snapshot(url):
    engine = create_engine(url)
    try:
        with Session(engine) as session:
            offers = {row.listing_id: row for row in session.scalars(select(Offer))}
            events = list(session.scalars(select(OfferEvent).order_by(OfferEvent.id)))
            runs = list(session.scalars(select(ScrapeRun).order_by(ScrapeRun.id)))
        return offers, events, runs
    finally:
        engine.dispose()


def fixture_transport():
    return FixtureTransport.from_manifest(MANIFEST)


class RecordingTransport:
    def __init__(self, responses=None, root=None):
        self.inner = FixtureTransport(responses, root=root)
        self.calls = []

    def fetch(self, url, **kwargs):
        self.calls.append(url)
        return self.inner.fetch(url, **kwargs)


def vinted_detail_page(listing_id='111', *, price='50', currency='PLN',
                       timestamp='2026-01-15T10:30:00+01:00', include_time=True):
    offer = {'@type': 'Offer', 'priceCurrency': currency, 'price': price,
             'url': f'https://www.vinted.pl/items/{listing_id}-slug'}
    product = {'@type': 'Product', 'name': 'LEGO Synthetic 1001', 'offers': offer}
    stamp = '' if not include_time else (
        f'<div itemprop="upload_date"><time datetime="{timestamp}">2 godz.</time></div>')
    return ('<!doctype html><html><head>'
            f'<link rel="canonical" href="https://www.vinted.pl/items/{listing_id}-slug">'
            f'<meta property="og:url" content="https://www.vinted.pl/items/{listing_id}-slug">'
            '<script type="application/ld+json">'
            + json.dumps(product, ensure_ascii=False) + '</script></head><body>'
            + stamp + '</body></html>')


def test_olx_fixture_tick_persists_status_reasons_replay_and_interval(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    transport = fixture_transport()
    try:
        result = run_tick(repo, configure('olx'), 'olx', now=NOW, transport=transport, force=True)
        assert result.status == 'ok'
        assert result.summary['parsed'] == 12
        assert result.summary['queued'] == 3 and result.summary['rejected'] == 9
        assert result.summary['searched'] == 1
        offers, events, runs = snapshot(url)
        assert set(offers) == {str(i) for i in range(101, 113)}
        assert len(events) == 12 and len(runs) == 1
        assert runs[0].status == 'ok'
        summary = json.loads(runs[0].summary)
        assert summary['queued'] == 3 and summary['parsed'] == 12
        assert offers['101'].review_status == 'pending_review'
        assert offers['102'].review_status == 'pending_review'
        assert offers['102'].reason == 'prefilter passed'
        assert offers['103'].review_status == 'pending_review'
        assert offers['104'].review_status == 'rejected' and offers['104'].reason == 'swap-only offer'
        assert offers['105'].reason == 'above asking-price cap'
        assert offers['110'].reason == 'outside posting window; refresh timestamp missing or invalid'
        assert offers['112'].reason == 'outside posting and refresh window'
        assert all(offer.delivery_status == 'pending' for offer in offers.values())
        assert all(event.event_type == 'ingested' for event in events)

        # Replay before the configured interval is skipped without a new run.
        early = run_tick(repo, configure('olx'), 'olx', now=NOW + timedelta(seconds=1),
                         transport=transport)
        assert early.status == 'not_due'
        assert len(snapshot(url)[2]) == 1

        # Force replay dedupes without new rows, events, or changed reasons.
        replay = run_tick(repo, configure('olx'), 'olx', now=NOW, transport=transport, force=True)
        assert replay.status == 'ok'
        assert replay.summary['duplicates'] == 12
        assert replay.summary['queued'] == 0 and replay.summary['rejected'] == 0
        offers_after, events_after, runs_after = snapshot(url)
        assert len(offers_after) == 12 and len(events_after) == 12 and len(runs_after) == 2
        assert offers_after['104'].reason == 'swap-only offer'
        assert offers_after['101'].review_status == 'pending_review'

        # Once due, the same bounded tick runs again (deduped).
        later = NOW + timedelta(seconds=900)
        due = run_tick(repo, configure('olx'), 'olx', now=later, transport=transport)
        assert due.status == 'ok' and due.summary['duplicates'] == 12
        assert len(snapshot(url)[2]) == 3
    finally:
        repo.engine.dispose()


def test_olx_403_holds_without_partial_ingestion_and_clear_hold_recovers(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    olx_html = (FIXTURES / 'olx_saved.html').read_text(encoding='utf-8')
    good = olx_search_url('vintage lego')
    blocked = olx_search_url('lego city')
    transport = RecordingTransport({
        good: {'status': 200, 'body': olx_html},
        blocked: {'status': 403, 'body': 'blocked', 'headers': {'Retry-After': '60'}},
    })
    watcher = configure('olx', queries=['vintage lego', 'lego city'])
    try:
        result = run_tick(repo, watcher, 'olx', now=NOW, transport=transport, force=True)
        assert result.status == 'held'
        assert result.summary['hold_reason'] == 'blocked_403'
        assert result.summary['phase'] == 'search' and result.summary['http_status'] == 403
        assert len(transport.calls) == 2
        offers, events, runs = snapshot(url)
        assert offers == {} and events == []
        assert runs[-1].status == 'held'
        store = RuntimeStore(repo)
        hold = store.get_hold('lego-vintage', 'olx')
        assert hold and hold['reason'] == 'blocked_403' and hold['phase'] == 'search'
        assert len(transport.calls) == 2

        # The persisted hold outranks force and performs no new fetch.
        again = run_tick(repo, watcher, 'olx', now=NOW + timedelta(seconds=1),
                         transport=transport, force=True)
        assert again.status == 'held' and len(transport.calls) == 2
        assert snapshot(url)[0] == {}

        assert store.clear_hold('lego-vintage', 'olx') is True
        recovered = run_tick(repo, watcher, 'olx', now=NOW + timedelta(seconds=2),
                             transport=RecordingTransport({good: {'status': 200, 'body': olx_html},
                                                           blocked: {'status': 200, 'body': olx_html}}),
                             force=True)
        assert recovered.status == 'ok'
        assert len(snapshot(url)[0]) == 12
    finally:
        repo.engine.dispose()


def test_olx_429_honors_retry_after_and_blocks_until_expiry(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    olx_html = (FIXTURES / 'olx_saved.html').read_text(encoding='utf-8')
    searched = olx_search_url('vintage lego')
    transport = RecordingTransport({
        searched: {'status': 429, 'body': 'slow', 'headers': {'Retry-After': '120'}}})
    watcher = configure('olx', interval_seconds=900)
    try:
        result = run_tick(repo, watcher, 'olx', now=NOW, transport=transport, force=True)
        assert result.status == 'rate_limited'
        assert result.summary['backoff_until'] == (NOW + timedelta(seconds=120)).isoformat()
        assert snapshot(url)[0] == {}
        assert len(transport.calls) == 1

        early = run_tick(repo, watcher, 'olx', now=NOW + timedelta(seconds=60),
                         transport=transport, force=True)
        assert early.status == 'rate_limited' and len(transport.calls) == 1
        assert early.summary['backoff_until'] == (NOW + timedelta(seconds=120)).isoformat()

        later_transport = RecordingTransport({searched: {'status': 200, 'body': olx_html}})
        recovered = run_tick(repo, watcher, 'olx', now=NOW + timedelta(seconds=121),
                             transport=later_transport, force=True)
        assert recovered.status == 'ok' and len(snapshot(url)[0]) == 12
        assert len(later_transport.calls) == 1
    finally:
        repo.engine.dispose()


def test_unrecognized_or_offhost_page_is_failure_not_empty(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = olx_search_url('vintage lego')
    watcher = configure('olx')
    try:
        bad = run_tick(repo, watcher, 'olx', now=NOW, transport=FixtureTransport({
            searched: {'status': 200, 'body': '<html>challenge</html>'}}), force=True)
        assert bad.status == 'failed'
        assert bad.summary['failure'] == 'unrecognized_page'
        assert bad.summary['parsed'] == 0
        offers, events, runs = snapshot(url)
        assert offers == {} and events == []
        assert runs[-1].status == 'failed'
        assert RuntimeStore(repo).get_hold('lego-vintage', 'olx') is None

        offhost = run_tick(repo, watcher, 'olx', now=NOW, transport=FixtureTransport({
            searched: {'status': 200, 'body': '<html></html>',
                       'final_url': 'https://evil.example/phish'}}), force=True)
        assert offhost.status == 'failed'
        assert offhost.summary['failure'] == 'unexpected_host'
        assert snapshot(url)[0] == {}
    finally:
        repo.engine.dispose()


def test_vinted_fixture_tick_routes_triage_detail_and_replays(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=fixture_transport(), force=True)
        assert result.status == 'ok'
        assert result.summary['parsed'] == 6
        assert result.summary['queued_triage'] == 1
        assert result.summary['queued_detail'] == 5
        assert result.summary['details_claimed'] == 1
        assert result.summary['details_fetched'] == 1
        assert result.summary['details_pending_review'] == 1
        offers, events, runs = snapshot(url)
        assert len(offers) == 6 and len(events) == 7 and len(runs) == 1
        assert offers['111'].review_status == 'pending_review'
        assert offers['111'].reason == 'detail verified price and freshness'
        assert offers['111'].original_currency == 'PLN'
        assert offers['111'].original_price == Decimal('50')
        assert offers['111'].price_pln == Decimal('50')
        assert json.loads(offers['111'].image_urls) == [
            'https://images1.vinted.net/example/one.webp']
        assert offers['222'].review_status == 'needs_triage'
        assert offers['222'].reason == VINTED_TRIAGE_REASON
        assert json.loads(offers['222'].image_urls) == [
            'https://images2.vinted.net/example/two.webp']
        for listing_id in ('333', '444', '555', '556'):
            assert offers[listing_id].review_status == 'needs_detail'
            assert offers[listing_id].reason == VINTED_NO_IMAGE_REASON
            assert offers[listing_id].original_price is None
            assert offers[listing_id].price_pln is None
        assert offers['333'].image_urls is None
        reasons = {event.offer_id: event.reason for event in events if event.event_type == 'ingested'}
        assert offers['111'].id in reasons and reasons[offers['111'].id] == VINTED_DETAIL_REASON
        assert reasons[offers['222'].id] == VINTED_TRIAGE_REASON
        assert offers['111'].id in {event.offer_id for event in events
                                    if event.event_type == 'transition'}

        # Replay is deduplicated and the triage queue is not enqueued again.
        replay = run_tick(repo, configure('vinted', max_detail_fetches=0), 'vinted',
                          now=NOW, transport=fixture_transport(), force=True)
        assert replay.status == 'ok'
        assert replay.summary['duplicates'] == 6
        assert replay.summary['queued'] == 0 and replay.summary['details_claimed'] == 0
        offers_after, events_after, _ = snapshot(url)
        assert len(offers_after) == 6 and len(events_after) == 7
        assert offers_after['111'].review_status == 'pending_review'
        assert offers_after['222'].review_status == 'needs_triage'
    finally:
        repo.engine.dispose()


@pytest.mark.parametrize('response,final_url,expected', [
    ({'status': 403, 'body': 'blocked'}, None, ('held', 'blocked_403')),
    ({'status': 429, 'body': 'slow', 'headers': {'Retry-After': '90'}}, None,
     ('rate_limited', 'rate_limited')),
    ({'status': 200, 'body_file': 'vinted_interstitial_synthetic.html'}, None,
     ('held', 'session_refresh')),
    ({'status': 200, 'body_file': 'vinted_catalog_synthetic.html'}, '/session-refresh',
     ('held', 'session_refresh')),
])
def test_vinted_search_block_rate_limit_and_interstitial_hold(tmp_path, response, final_url, expected):
    url = migrate(tmp_path / f"scratch-{expected[0]}-{abs(hash((str(response), final_url))) % 10000}.db")
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    entry = dict(response)
    if 'body_file' in entry:
        entry['body_file'] = str(FIXTURES / entry['body_file'])
    if final_url:
        entry['final_url'] = 'https://www.vinted.pl/session-refresh'
    transport = FixtureTransport({searched: entry})
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=0), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == expected[0]
        assert result.summary['failure'] == expected[1]
        assert snapshot(url)[0] == {}
        store = RuntimeStore(repo)
        if expected[0] == 'held':
            hold = store.get_hold('lego-vintage', 'vinted')
            assert hold is not None and hold['reason'] == expected[1]
        else:
            assert store.get_backoff('lego-vintage', 'vinted', now=NOW) is not None
    finally:
        repo.engine.dispose()


def test_vinted_detail_403_holds_and_does_not_strand_batch_claims(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {'status': 403, 'body': 'blocked'},
    })
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=3), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'held'
        assert result.summary['phase'] == 'detail'
        assert result.summary['http_status'] == 403
        assert result.summary['details_claimed'] == 1
        assert result.summary['details_released'] == 1
        offers, events, _ = snapshot(url)
        assert offers['111'].review_status == 'needs_detail'
        assert offers['111'].reason == VINTED_DETAIL_REASON
        assert all(offer.lease_token is None and offer.lease_owner is None
                   for offer in offers.values())
        assert events[-1].event_type == 'released'
        assert RuntimeStore(repo).get_hold('lego-vintage', 'vinted')['reason'] == 'blocked_403'
    finally:
        repo.engine.dispose()


@pytest.mark.parametrize('status', [404, 410])
def test_vinted_detail_gone_rejects_listing_terminally(tmp_path, status):
    url = migrate(tmp_path / f'scratch-{status}.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {'status': status, 'body': 'Page not found'},
    })
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'ok'
        assert result.summary['details_rejected'] == 1
        assert result.summary['details_deferred'] == 0
        assert result.summary['failure'] is None
        offers, events, _ = snapshot(url)
        assert offers['111'].review_status == 'rejected'
        assert f'listing is gone (HTTP {status})' in offers['111'].reason
        assert events[-1].event_type == 'transition'
    finally:
        repo.engine.dispose()


def test_vinted_detail_503_stays_retryable_with_status_reason(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {'status': 503, 'body': 'temporary'},
    })
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'ok'
        assert result.summary['details_deferred'] == 1
        assert result.summary['details_rejected'] == 0
        assert result.summary['failure'] == 'acquisition_failed'
        offers, _, _ = snapshot(url)
        assert offers['111'].review_status == 'needs_detail'
        assert offers['111'].reason == 'detail fetch failed (acquisition_failed, HTTP 503)'
    finally:
        repo.engine.dispose()


def test_vinted_detail_interstitial_holds_and_releases_claim(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {
            'status': 200,
            'body_file': str(FIXTURES / 'vinted_interstitial_synthetic.html'),
        },
    })
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'held'
        assert result.summary['failure'] == 'session_refresh'
        assert result.summary['phase'] == 'detail'
        assert result.summary['details_released'] == 1
        offers, events, _ = snapshot(url)
        assert offers['111'].review_status == 'needs_detail'
        assert offers['111'].reason == VINTED_DETAIL_REASON
        assert offers['111'].lease_token is None
        assert events[-1].event_type == 'released'
        assert RuntimeStore(repo).get_hold('lego-vintage', 'vinted')['reason'] == 'session_refresh'
    finally:
        repo.engine.dispose()


def test_vinted_unresolved_detail_is_deferred_and_does_not_reclaim_immediately(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {'status': 200,
                                 'body': vinted_detail_page('111', include_time=False)},
    })
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'ok'
        assert result.summary['details_deferred'] == 1
        offers, _, _ = snapshot(url)
        offer = offers['111']
        assert offer.review_status == 'needs_detail'
        assert 'posting timestamp is missing' in offer.reason
        assert offer.defer_until is not None and offer.defer_until > datetime.now(timezone.utc)
        assert offer.lease_token is None and offer.lease_owner is None
        # A new claim must not pick the deferred row back up immediately.
        claims = repo.claim('needs_detail', 'second-worker', 10, 60)
        claimed_ids = {claim.offer_id for claim in claims}
        assert offer.id not in claimed_ids
        # Once the deferral expires, the row is claimable again.
        with repo.engine.begin() as conn:
            conn.execute(update(Offer).where(Offer.id == offer.id)
                         .values(defer_until=datetime(2000, 1, 1, tzinfo=timezone.utc)))
        again = repo.claim('needs_detail', 'third-worker', 10, 60)
        assert offer.id in {claim.offer_id for claim in again}
    finally:
        repo.engine.dispose()


def test_vinted_relative_age_detail_completes_without_explicit_timestamp(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    body = vinted_detail_page('111', include_time=False).replace(
        '</body>', '<div itemprop="upload_date"><span>36 min ago</span></div></body>')
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {'status': 200, 'body': body},
    })
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'ok' and result.summary['details_pending_review'] == 1
        offers, _, _ = snapshot(url)
        assert offers['111'].review_status == 'pending_review'
        assert 'relative age: 36 min ago' in offers['111'].reason
    finally:
        repo.engine.dispose()


def test_vinted_bounded_detail_attempts_terminate_repeated_evidence_failure(tmp_path):
    class NoSearchAdapter:
        def __init__(self, inner):
            self.inner = inner

        def fetch_search(self, query, page=1, *, now=None):
            return ParseResult(listings=())

        def fetch_detail(self, listing_id, *, now=None, expected_url=None):
            return self.inner.fetch_detail(listing_id, now=now, expected_url=expected_url)

    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    inner = VintedBrowserAdapter(FixtureTransport({
        vinted_item_url('111'): {'status': 200,
                                 'body': vinted_detail_page('111', include_time=False)},
    }))
    adapter = NoSearchAdapter(inner)
    watcher = configure('vinted', max_detail_fetches=1)
    vinted = watcher.platforms['vinted'].model_copy(update={'detail_max_attempts': 2})
    watcher = watcher.model_copy(update={'platforms': {**watcher.platforms, 'vinted': vinted}})
    try:
        repo.ingest(Observation('lego-vintage', 'vinted', '111', 'needs_detail',
                                VINTED_DETAIL_REASON))
        first = run_tick(repo, watcher, 'vinted', now=NOW, adapter=adapter, force=True)
        assert first.status == 'ok' and first.summary['details_deferred'] == 1
        with repo.engine.begin() as conn:
            conn.execute(update(Offer).where(Offer.listing_id == '111')
                         .values(defer_until=datetime(2000, 1, 1, tzinfo=timezone.utc)))
        second = run_tick(repo, watcher, 'vinted', now=NOW + timedelta(seconds=1800),
                          adapter=adapter, force=True)
        assert second.status == 'ok' and second.summary['details_rejected'] == 1
        offers, _, _ = snapshot(url)
        assert offers['111'].review_status == 'rejected'
        assert 'after 2 attempts' in offers['111'].reason
    finally:
        repo.engine.dispose()


def test_vinted_tick_expires_aged_needs_detail_and_claims_newest_first(tmp_path):
    class NoSearchDetailFailureAdapter:
        def __init__(self):
            self.detail_calls = []

        def fetch_search(self, query, page=1, *, now=None):
            return ParseResult(listings=())

        def fetch_detail(self, listing_id, *, now=None, expected_url=None):
            self.detail_calls.append(listing_id)
            raise AcquisitionError('simulated detail acquisition failure', status=503)

    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    adapter = NoSearchDetailFailureAdapter()
    watcher = configure('vinted', max_detail_fetches=1)
    try:
        old, _ = repo.ingest(Observation('lego-vintage', 'vinted', 'old-1', 'needs_detail',
                                         VINTED_DETAIL_REASON))
        new, _ = repo.ingest(Observation('lego-vintage', 'vinted', 'new-1', 'needs_detail',
                                         VINTED_DETAIL_REASON))
        with repo.engine.begin() as conn:
            conn.execute(update(Offer).where(Offer.id == old.id)
                         .values(first_seen_at=NOW - timedelta(hours=48)))
            conn.execute(update(Offer).where(Offer.id == new.id)
                         .values(first_seen_at=NOW - timedelta(minutes=5)))
        result = run_tick(repo, watcher, 'vinted', now=NOW, adapter=adapter, force=True)
        assert result.status == 'ok'
        assert result.summary['details_expired'] == 1
        assert result.summary['details_claimed'] == 1
        assert adapter.detail_calls == ['new-1']
        offers, _, _ = snapshot(url)
        assert offers['old-1'].review_status == 'archived'
        assert offers['old-1'].stage == 'detail_expired'
        assert 'older than 24h' in offers['old-1'].reason
        assert offers['new-1'].review_status == 'needs_detail'
    finally:
        repo.engine.dispose()


def test_vinted_two_ticks_claim_fresh_rows_after_detail_failures(tmp_path):
    class RecordingDetailFailureAdapter:
        def __init__(self):
            self.detail_calls = []

        def fetch_search(self, query, page=1, *, now=None):
            return ParseResult(listings=())

        def fetch_detail(self, listing_id, *, now=None, expected_url=None):
            self.detail_calls.append(listing_id)
            raise AcquisitionError('simulated detail acquisition failure', status=503)

    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    adapter = RecordingDetailFailureAdapter()
    watcher = configure('vinted', max_detail_fetches=16)
    try:
        old = []
        for i in range(16):
            record, _ = repo.ingest(Observation(
                'lego-vintage', 'vinted', f'old-{i}', 'needs_detail',
                'detail must verify price and freshness'))
            old.append(record)
        with repo.engine.begin() as conn:
            conn.execute(update(Offer).where(Offer.id.in_([offer.id for offer in old]))
                         .values(first_seen_at=NOW - timedelta(hours=2)))
        first = run_tick(repo, watcher, 'vinted', now=NOW, adapter=adapter, force=True)
        assert first.status == 'ok'
        assert first.summary['details_claimed'] == 16
        assert first.summary['details_deferred'] == 16
        assert adapter.detail_calls == [offer.listing_id for offer in old]

        # Next tick, 300 s retry delay has expired, and 16 live rows are waiting.
        with repo.engine.begin() as conn:
            conn.execute(update(Offer).where(Offer.id.in_([offer.id for offer in old]))
                         .values(defer_until=datetime(2000, 1, 1, tzinfo=timezone.utc),
                                 first_seen_at=NOW - timedelta(hours=2)))
        fresh = []
        for i in range(16):
            record, _ = repo.ingest(Observation(
                'lego-vintage', 'vinted', f'fresh-{i}', 'needs_detail',
                'detail must verify price and freshness'))
            fresh.append(record)
        with repo.engine.begin() as conn:
            conn.execute(update(Offer).where(Offer.id.in_([offer.id for offer in fresh]))
                         .values(first_seen_at=NOW))
        adapter.detail_calls = []
        second = run_tick(repo, watcher, 'vinted', now=NOW + timedelta(seconds=1800),
                          adapter=adapter, force=True)
        assert second.status == 'ok'
        assert second.summary['details_claimed'] == 16
        assert second.summary['details_deferred'] == 16
        assert adapter.detail_calls == [offer.listing_id for offer in fresh]
    finally:
        repo.engine.dispose()


def test_vinted_detail_uses_source_dated_nbp_rate_and_records_evidence(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {
            'status': 200,
            'body': vinted_detail_page('111', price='10', currency='EUR'),
        },
    })
    table = NbpTable.from_mapping({'effective_date': '2026-01-15', 'table': 'A',
                                   'rates': {'EUR': '4.4513'}})
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, fx=table, force=True)
        assert result.status == 'ok' and result.summary['details_pending_review'] == 1
        offers, _, _ = snapshot(url)
        offer = offers['111']
        assert offer.review_status == 'pending_review'
        assert offer.original_price == Decimal('10')
        assert offer.original_currency == 'EUR'
        assert offer.price_pln == Decimal('44.51')
        assert 'NBP table A 2026-01-15' in offer.reason
    finally:
        repo.engine.dispose()


def test_vinted_detail_uses_configured_catalog_policy(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    transport = FixtureTransport({
        vinted_search_url('vintage lego'): {
            'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')},
        vinted_item_url('111'): {
            'status': 200,
            'body': vinted_detail_page('111', price='50', currency='PLN'),
        },
    })
    from offer_watcher.catalog import load_catalog_dir
    from offer_watcher.domains import get_domain
    catalog = load_catalog_dir(ROOT / 'tests/fixtures/rebrickable')
    watcher = configure('vinted', max_detail_fetches=1, rules={
        'params': {'min_year': 2000, 'max_year': 2002, 'excluded_themes': []}})
    domain = get_domain(watcher, catalog)
    try:
        result = run_tick(repo, watcher, 'vinted', now=NOW, transport=transport,
                          catalog=catalog, force=True, domain=domain)
        assert result.summary['details_fetched'] == 0
        offers, _, _ = snapshot(url)
        offer = offers['111']
        assert offer.review_status == 'rejected'
        assert '2000-2002' in offer.reason
    finally:
        repo.engine.dispose()


def test_platform_price_buffer_extends_asking_cap(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    watcher = configure('olx')
    platform_cfg = watcher.platforms['olx'].model_copy(update={'price_buffer_pln': 10})
    watcher = watcher.model_copy(update={
        'max_price_pln': 50,
        'platforms': {**watcher.platforms, 'olx': platform_cfg},
    })
    transport = FixtureTransport({
        olx_search_url('vintage lego'): {
            'status': 200, 'body_file': str(FIXTURES / 'olx_saved.html')},
    })
    try:
        result = run_tick(repo, watcher, 'olx', now=NOW, transport=transport, force=True)
        offers, _, _ = snapshot(url)
        assert result.status == 'ok'
        assert offers['101'].price_pln == Decimal('60')
        assert offers['105'].review_status == 'rejected'  # 60.01 > 50 + 10
    finally:
        repo.engine.dispose()


def test_vinted_detail_max_rate_age_comes_from_config(tmp_path):
    def run(db_name, limit):
        url = migrate(tmp_path / db_name)
        repo = Repository(url)
        transport = FixtureTransport({
            vinted_search_url('vintage lego'): {
                'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')},
            vinted_item_url('111'): {
                'status': 200,
                'body': vinted_detail_page('111', price='10', currency='EUR'),
            },
        })
        table = NbpTable.from_mapping({'effective_date': '2026-01-13', 'table': 'A',
                                       'rates': {'EUR': '4.4513'}})
        try:
            return run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                            now=NOW, transport=transport, fx=table, force=True,
                            max_rate_age_days=limit).summary
        finally:
            repo.engine.dispose()

    stale = run('stale.db', 1)
    assert stale['details_deferred'] == 1 and stale['details_pending_review'] == 0
    allowed = run('allowed.db', 2)
    assert allowed['details_pending_review'] == 1 and allowed['details_deferred'] == 0


def test_vinted_missing_fx_rate_stays_needs_detail_and_defers(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {
            'status': 200,
            'body': vinted_detail_page('111', price='10', currency='GBP'),
        },
    })
    table = NbpTable.from_mapping({'effective_date': '2026-01-15', 'table': 'A',
                                   'rates': {'EUR': '4.4513'}})
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, fx=table, force=True)
        assert result.summary['details_deferred'] == 1
        offers, _, _ = snapshot(url)
        offer = offers['111']
        assert offer.review_status == 'needs_detail'
        assert 'no source-dated NBP rate for GBP' in offer.reason
        assert 'no conversion performed' in offer.reason
        assert offer.original_price is None and offer.price_pln is None
        assert offer.defer_until is not None
    finally:
        repo.engine.dispose()


def test_overlapping_tick_is_prevented_and_lock_released(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    store = RuntimeStore(repo)
    watcher = configure('olx')
    try:
        token = store.acquire_tick_lock_token('lego-vintage', 'owner-a', 300, now=NOW)
        assert token and store.acquire_tick_lock('lego-vintage', 'owner-a', 300, now=NOW) is False
        overlapping = run_tick(repo, watcher, 'olx', now=NOW, transport=fixture_transport(),
                               owner='owner-b', force=True)
        assert overlapping.status == 'overlapping_tick'
        assert overlapping.summary == {'reason': 'overlapping_tick'}
        assert snapshot(url)[0] == {}
        assert store.release_tick_lock('lego-vintage', 'owner-a', token) is True
        assert store.release_tick_lock('lego-vintage', 'owner-a', token) is False
        ran = run_tick(repo, watcher, 'olx', now=NOW, transport=fixture_transport(),
                       owner='owner-b', force=True)
        assert ran.status == 'ok' and len(snapshot(url)[0]) == 12
    finally:
        repo.engine.dispose()


def test_stale_lease_cannot_overwrite_newer_claim(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    try:
        repo.ingest(Observation('lego-vintage', 'vinted', '111', 'needs_detail',
                                VINTED_DETAIL_REASON))
        old = repo.claim('needs_detail', 'old-worker', 1, 60)[0]
        with repo.engine.begin() as conn:
            conn.execute(update(Offer).where(Offer.id == old.offer_id)
                         .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))
        new = repo.claim('needs_detail', 'new-worker', 1, 60)[0]
        assert new.offer_id == old.offer_id and new.token != old.token
        with pytest.raises(StaleClaim):
            complete_vinted_detail(repo, old, vinted_detail_page('111'), NOW)
        with pytest.raises(StaleClaim):
            repo.release_claim(old)
        claimed = repo.claimed_offer(new)
        assert claimed.review_status == 'needs_detail'
        offers, _, _ = snapshot(url)
        assert offers['111'].lease_token == new.token
    finally:
        repo.engine.dispose()


def test_vinted_image_references_are_bounded_and_validated():
    assert usable_image_urls([
        'https://images1.vinted.net/a.jpg',
        'http://images1.vinted.net/b.jpg',
        'https://evil.example/c.jpg',
        'https://user@images1.vinted.net/d.jpg',
        'https://images1.vinted.net/a.jpg',
        'https://images1.vinted.net/e.jpg',
        'https://images1.vinted.net/f.jpg',
        'https://images1.vinted.net/g.jpg',
    ]) == ('https://images1.vinted.net/a.jpg',
           'https://images1.vinted.net/e.jpg',
           'https://images1.vinted.net/f.jpg')
    # Unnumbered card without photo evidence must not enter the vision queue.
    from offer_watcher.listings import ListingPrice, NormalizedListing
    listing = NormalizedListing('vinted', '111', 'Plain title', 'https://www.vinted.pl/items/111',
                                ListingPrice('priced', '10', 'PLN'), None, None,
                                image_urls=())
    assert route_vinted_card(listing) == ('needs_detail', VINTED_NO_IMAGE_REASON)
    listing = NormalizedListing('vinted', '111', 'Plain title', 'https://www.vinted.pl/items/111',
                                ListingPrice('priced', '10', 'PLN'), None, None,
                                image_urls=('https://images1.vinted.net/a.jpg',))
    assert route_vinted_card(listing) == ('needs_triage', VINTED_TRIAGE_REASON)
    listing = NormalizedListing('vinted', '111', 'LEGO 1001 Castle', 'https://www.vinted.pl/items/111',
                                ListingPrice('priced', '10', 'PLN'), None, None,
                                image_urls=('https://images1.vinted.net/a.jpg',))
    assert route_vinted_card(listing) == ('needs_detail', VINTED_DETAIL_REASON)


def test_cli_tick_fixture_smoke_replay_and_state(tmp_path, monkeypatch, capsys):
    import sys
    db = tmp_path / 'scratch.db'
    migrate(db)
    manifest = str(MANIFEST)
    def run(argv):
        monkeypatch.setattr(sys, 'argv', ['watcher', *argv])
        from offer_watcher.cli import main
        code = main()
        captured = capsys.readouterr()
        return code, captured.out, captured.err
    base = ['--database', str(db), '--platform', 'olx', '--watcher-id', 'lego-vintage',
            '--app', str(ROOT / 'configs/app.yaml'),
            '--watchers', str(ROOT / 'configs/watchers'),
            '--fixtures', manifest, '--now', '2026-01-15T11:00:00Z']
    code, out, err = run(['tick', *base])
    assert code == 0 and err == ''
    payload = json.loads(out)
    assert payload['status'] == 'ok' and payload['summary']['queued'] == 3
    assert payload['summary']['parsed'] == 12

    code, out, err = run(['tick', *base])
    assert code == 0 and json.loads(out)['status'] == 'not_due'

    code, out, err = run(['tick', *base, '--force'])
    assert code == 0 and json.loads(out)['summary']['duplicates'] == 12

    code, out, err = run(['state', '--database', str(db), '--platform', 'olx',
                          '--watcher-id', 'lego-vintage'])
    assert code == 0 and err == ''
    state = json.loads(out)
    assert state['latest_run']['status'] == 'ok'
    assert state['next_run'] == '2026-01-15T11:15:00+00:00'
    assert state['hold'] is None


def test_vinted_unrecognized_search_page_is_failure_not_empty(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    watcher = configure('vinted', max_detail_fetches=0)
    try:
        result = run_tick(repo, watcher, 'vinted', now=NOW, transport=FixtureTransport({
            searched: {'status': 200, 'body': '<html><body>no cards</body></html>'}}),
            force=True)
        assert result.status == 'failed'
        assert result.summary['failure'] == 'unrecognized_page'
        assert snapshot(url)[0] == {}
        assert RuntimeStore(repo).get_hold('lego-vintage', 'vinted') is None
    finally:
        repo.engine.dispose()


def test_vinted_detail_429_releases_claim_and_sets_backoff(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    catalog = {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')}
    transport = FixtureTransport({
        searched: catalog,
        vinted_item_url('111'): {'status': 429, 'body': 'slow',
                                 'headers': {'Retry-After': '60'}},
    })
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'rate_limited'
        assert result.summary['phase'] == 'detail'
        assert result.summary['backoff_until'] == (NOW + timedelta(seconds=60)).isoformat()
        assert result.summary['details_released'] == 1
        offers, events, _ = snapshot(url)
        assert offers['111'].review_status == 'needs_detail'
        assert offers['111'].reason == VINTED_DETAIL_REASON
        assert offers['111'].lease_token is None
        assert events[-1].event_type == 'released'
        assert RuntimeStore(repo).get_backoff('lego-vintage', 'vinted', now=NOW)['phase'] == 'detail'
    finally:
        repo.engine.dispose()


def test_vinted_detail_honors_configured_freshness_window(tmp_path):
    from offer_watcher.vinted_detail import evaluate_vinted_detail, parse_vinted_item_page
    detail = parse_vinted_item_page(vinted_detail_page('111', timestamp='2026-01-15T07:00:00Z'), '111')
    assert evaluate_vinted_detail(detail, NOW).verdict == 'rejected'
    assert evaluate_vinted_detail(detail, NOW, day_hours=24).verdict == 'pending_review'


def test_vinted_tick_claims_only_its_watcher_and_platform(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    transport = RecordingTransport({
        searched: {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')},
        vinted_item_url('111'): {
            'status': 200, 'body_file': str(FIXTURES / 'vinted_detail_synthetic.html')},
    })
    try:
        _, _ = repo.ingest(Observation('other-watcher', 'vinted', '900', 'needs_detail',
                                       VINTED_DETAIL_REASON, title='Other watcher offer'))
        _, _ = repo.ingest(Observation('lego-vintage', 'olx', '901', 'needs_detail',
                                       VINTED_DETAIL_REASON, title='OLX offer'))
        assert repo.claim('needs_detail', 'probe', 10, 60,
                          watcher_id='lego-vintage', platform='vinted') == []
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, force=True)
        assert result.status == 'ok'
        assert result.summary['details_claimed'] == 1
        offers, _, _ = snapshot(url)
        assert offers['900'].review_status == 'needs_detail'
        assert offers['900'].lease_token is None and offers['900'].reason == VINTED_DETAIL_REASON
        assert offers['901'].review_status == 'needs_detail'
        assert offers['901'].lease_token is None and offers['901'].reason == VINTED_DETAIL_REASON
        assert offers['111'].review_status == 'pending_review'
        assert transport.calls == [searched, vinted_item_url('111')]
    finally:
        repo.engine.dispose()


def test_vinted_foreign_currency_catalog_uses_verified_pln_amount(tmp_path):
    class EligibleCatalog:
        def classify(self, title):
            return CatalogDecision('eligible', ('1001',))

    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    searched = vinted_search_url('vintage lego')
    transport = FixtureTransport({
        searched: {'status': 200, 'body_file': str(FIXTURES / 'vinted_catalog_synthetic.html')},
        vinted_item_url('111'): {
            'status': 200,
            'body': vinted_detail_page('111', price='10', currency='EUR'),
        },
    })
    table = NbpTable.from_mapping({'effective_date': '2026-01-15', 'table': 'A',
                                   'rates': {'EUR': '4.4513'}})
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, transport=transport, fx=table, catalog=EligibleCatalog(),
                          force=True)
        assert result.status == 'ok' and result.summary['details_pending_review'] == 1
        offers, _, _ = snapshot(url)
        offer = offers['111']
        assert offer.review_status == 'pending_review'
        assert offer.original_price == Decimal('10')
        assert offer.original_currency == 'EUR'
        assert offer.price_pln == Decimal('44.51')
        assert 'catalog match 1001' in offer.reason
        assert 'NBP table A 2026-01-15' in offer.reason
        assert 'no verified PLN asking price' not in offer.reason
    finally:
        repo.engine.dispose()


def test_expired_tick_token_cannot_release_successor_lock(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    store = RuntimeStore(repo)
    try:
        token_a = store.acquire_tick_lock_token('lego-vintage', 'same-owner', 10, now=NOW)
        assert token_a
        successor = NOW + timedelta(seconds=11)
        token_b = store.acquire_tick_lock_token('lego-vintage', 'same-owner', 10, now=successor)
        assert token_b and token_b != token_a
        assert store.release_tick_lock('lego-vintage', 'same-owner', token_a) is False
        assert store.acquire_tick_lock_token('lego-vintage', 'same-owner', 10, now=successor) is None
        assert store.release_tick_lock('lego-vintage', 'same-owner', token_b) is True
    finally:
        repo.engine.dispose()


def test_detail_lease_expiry_error_path_is_fenced_and_not_stranded(tmp_path):
    class ExpireThenFail:
        def __init__(self, inner, repo):
            self.inner = inner
            self.repo = repo

        def fetch_search(self, *args, **kwargs):
            return self.inner.fetch_search(*args, **kwargs)

        def fetch_detail(self, listing_id, *, now=None, expected_url=None):
            with self.repo.engine.begin() as conn:
                conn.execute(update(Offer).where(
                    Offer.watcher_id == 'lego-vintage', Offer.platform == 'vinted',
                    Offer.listing_id == listing_id
                ).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))
            raise AcquisitionError('simulated detail acquisition failure')

    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    adapter = ExpireThenFail(VintedBrowserAdapter(fixture_transport()), repo)
    try:
        result = run_tick(repo, configure('vinted', max_detail_fetches=1), 'vinted',
                          now=NOW, adapter=adapter, force=True)
        assert result.status == 'ok'
        assert result.summary['details_claimed'] == 1
        assert result.summary['details_fetched'] == 0
        assert result.summary['details_deferred'] == 0
        assert result.summary['details_released'] == 1
        offers, _, _ = snapshot(url)
        offer = offers['111']
        assert offer.review_status == 'needs_detail'
        assert offer.original_price is None
        reclaimed = repo.claim('needs_detail', 'new-worker', 1, 60,
                               watcher_id='lego-vintage', platform='vinted')
        assert reclaimed and reclaimed[0].offer_id == offer.id
    finally:
        repo.engine.dispose()


def _blocking_olx_transport(inner, started, release):
    class BlockingTransport:
        def fetch(self, url, **kwargs):
            started.set()
            assert release.wait(5)
            return inner.fetch(url, **kwargs)

    return BlockingTransport()


def test_slow_tick_heartbeat_prevents_overlap_past_ttl(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    watcher = configure('olx')
    started = threading.Event()
    release = threading.Event()
    inner = fixture_transport()
    results = {}

    def run_a():
        repo_a = Repository(url)
        try:
            results['a'] = run_tick(
                repo_a, watcher, 'olx', now=NOW,
                transport=_blocking_olx_transport(inner, started, release),
                owner='owner-a', force=True, tick_lock_seconds=1)
        finally:
            repo_a.engine.dispose()

    thread = threading.Thread(target=run_a)
    thread.start()
    repo_b = Repository(url)
    store = RuntimeStore(repo_b)
    try:
        assert started.wait(3)
        # Original lease would expire at NOW+1s. The heartbeat must renew it.
        time.sleep(1.2)
        lock = store.get_tick_lock('lego-vintage')
        assert lock and lock['owner'] == 'owner-a'
        token_a = lock['token']
        assert store.tick_lock_owned(
            'lego-vintage', 'owner-a', token_a,
            now=NOW + timedelta(seconds=1.1)) is True
        assert store.acquire_tick_lock_token(
            'lego-vintage', 'owner-c', 1, now=NOW + timedelta(seconds=1.1)) is None

        # Even if a caller supplies a much later clock, a second tick cannot join.
        overlapping = run_tick(
            repo_b, watcher, 'olx', now=NOW + timedelta(seconds=60),
            transport=fixture_transport(), owner='owner-b', force=True,
            tick_lock_seconds=1)
        assert overlapping.status == 'overlapping_tick'
        offers, events, runs = snapshot(url)
        assert offers == {} and events == [] and runs == []
        assert store.get_next_run('lego-vintage', 'olx') is None
    finally:
        release.set()
        thread.join(timeout=10)
        repo_b.engine.dispose()
    assert not thread.is_alive()
    assert results['a'].status == 'ok'
    offers, events, runs = snapshot(url)
    assert len(offers) == 12 and len(runs) == 1
    assert runs[0].status == 'ok'


def test_stale_inflight_tick_cannot_overwrite_successor_state(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    watcher = configure('olx')
    started = threading.Event()
    release = threading.Event()
    inner = fixture_transport()
    results = {}

    def run_a():
        repo_a = Repository(url)
        try:
            results['a'] = run_tick(
                repo_a, watcher, 'olx', now=NOW,
                transport=_blocking_olx_transport(inner, started, release),
                owner='same-owner', force=True, tick_lock_seconds=1)
        finally:
            repo_a.engine.dispose()

    thread = threading.Thread(target=run_a)
    thread.start()
    repo_b = Repository(url)
    store = RuntimeStore(repo_b)
    try:
        assert started.wait(3)
        successor_now = NOW + timedelta(seconds=60)
        token_b = store.acquire_tick_lock_token(
            'lego-vintage', 'same-owner', 600, now=successor_now)
        assert token_b
        successor_next = successor_now + timedelta(seconds=1200)
        store.finish_tick(
            'lego-vintage', 'olx', successor_now, successor_now, 'ok',
            {'successor': True}, successor_next, now=successor_now,
            fence_owner='same-owner', fence_token=token_b)
        release.set()
        thread.join(timeout=10)
    finally:
        release.set()
        thread.join(timeout=10)
        repo_b.engine.dispose()
    assert not thread.is_alive()
    result_a = results['a']
    assert result_a.status == 'lock_lost'
    assert result_a.summary['failure'] == 'lock_lost'
    offers, events, runs = snapshot(url)
    assert offers == {} and events == []
    assert len(runs) == 1
    assert runs[0].summary == json.dumps({'successor': True}, sort_keys=True)
    store_check = RuntimeStore(Repository(url))
    try:
        assert store_check.get_next_run('lego-vintage', 'olx') == successor_next
        assert store_check.get_tick_lock('lego-vintage')['token'] == token_b
    finally:
        store_check.engine.dispose()


def test_expired_tick_fenced_writes_cannot_overwrite_successor_state(tmp_path):
    url = migrate(tmp_path / 'scratch.db')
    repo = Repository(url)
    store = RuntimeStore(repo)
    try:
        token_a = store.acquire_tick_lock_token('lego-vintage', 'same-owner', 10, now=NOW)
        assert token_a
        successor_now = NOW + timedelta(seconds=11)
        old_when = NOW + timedelta(seconds=900)

        # Expired lock cannot write even before a successor acquires it.
        with pytest.raises(TickLockLost):
            store.set_next_run(
                'lego-vintage', 'olx', old_when, now=successor_now,
                fence_owner='same-owner', fence_token=token_a)

        token_b = store.acquire_tick_lock_token(
            'lego-vintage', 'same-owner', 600, now=successor_now)
        assert token_b
        successor_next = successor_now + timedelta(seconds=1200)
        store.finish_tick(
            'lego-vintage', 'olx', successor_now, successor_now, 'ok',
            {'successor': True}, successor_next, now=successor_now,
            fence_owner='same-owner', fence_token=token_b)

        attempts = [
            lambda: store.set_next_run(
                'lego-vintage', 'olx', old_when, now=successor_now,
                fence_owner='same-owner', fence_token=token_a),
            lambda: store.record_run(
                'lego-vintage', 'olx', NOW, NOW, 'ok', {'stale': True},
                now=successor_now, fence_owner='same-owner', fence_token=token_a),
            lambda: store.set_hold(
                'lego-vintage', 'olx', 'blocked_403', now=successor_now,
                fence_owner='same-owner', fence_token=token_a),
            lambda: store.set_backoff(
                'lego-vintage', 'olx', 'search', old_when, now=successor_now,
                fence_owner='same-owner', fence_token=token_a),
            lambda: store.finish_tick(
                'lego-vintage', 'olx', NOW, NOW, 'ok', {'stale': True},
                old_when, now=successor_now,
                fence_owner='same-owner', fence_token=token_a),
        ]
        for attempt in attempts:
            with pytest.raises(TickLockLost):
                attempt()
        assert store.get_next_run('lego-vintage', 'olx') == successor_next
        assert store.get_hold('lego-vintage', 'olx') is None
        assert store.get_backoff('lego-vintage', 'olx', now=successor_now) is None
        runs = snapshot(url)[2]
        assert len(runs) == 1
        assert json.loads(runs[0].summary) == {'successor': True}
        assert store.get_tick_lock('lego-vintage')['token'] == token_b
    finally:
        repo.engine.dispose()



