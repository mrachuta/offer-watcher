import io
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from offer_watcher.config import WatcherConfig, load_config
from offer_watcher.core.llm import LLMRateLimited, LLMResponse, pack_image_batches, resize_jpeg
from offer_watcher.core.pipeline import run_notifier, run_review, run_triage
from offer_watcher.domains import get_domain
from offer_watcher.models import Offer, OfferEvent
from offer_watcher.notifiers import DryRunNotifier, SlackNotifier, build_payload
from offer_watcher.repository import Observation, Repository
from offer_watcher.state import RuntimeStore

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)
TINY_JPEG = None


def tiny_jpeg():
    global TINY_JPEG
    if TINY_JPEG is None:
        from PIL import Image
        buffer = io.BytesIO()
        Image.new('RGB', (32, 32), (200, 30, 30)).save(buffer, format='JPEG')
        TINY_JPEG = buffer.getvalue()
    return TINY_JPEG


def make_repo(tmp_path):
    db = tmp_path / 'v2.db'
    url = f'sqlite:///{db}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    return Repository(url), url


def watcher_config(tmp_path, *, domain='lego_vintage', text_model='text-m', vision_model='vis-m',
                  triage_model='triage-m', max_images_per_request=8):
    text = f'''
id: w1
enabled: true
domain: {domain}
platforms:
  olx:
    interval_seconds: 900
    queries: [vintage lego]
  vinted:
    interval_seconds: 1800
    queries: [vintage lego]
rules:
  max_price: 60
  params:
    min_year: 1994
    max_year: 2002
ai:
  step1_triage:
    enabled: true
    model: "{triage_model}"
    batch_size: 8
    max_images_per_offer: 3
    max_images_per_request: {max_images_per_request}
  step2_review:
    enabled: true
    text_model: "{text_model}"
    vision_model: "{vision_model}"
    batch_size: 8
    max_images_per_offer: 3
    max_images_per_request: {max_images_per_request}
notifier:
  type: dry_run
'''
    return WatcherConfig.model_validate(__import__('yaml').safe_load(text))


class FakeLLM:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def chat(self, model, messages, **kwargs):
        self.calls.append((model, messages))
        return self.handler(model, messages)


def _images_in(messages):
    content = messages[0]['content']
    if isinstance(content, str):
        return 0
    return sum(1 for part in content if part.get('type') == 'image_url')


def _reply(**payload):
    import json
    return LLMResponse(text=json.dumps(payload), parsed=payload, prompt_tokens=10,
                       completion_tokens=5, model='x')


def test_triage_and_review_route_configured_models_and_audit(tmp_path):
    repo, url = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        a, _ = repo.ingest(Observation('w1', 'vinted', '10', 'needs_triage', 'triage me', title='lego klocki',
                                       image_urls=('https://images.vinted.net/a.jpg',)))
        b, _ = repo.ingest(Observation('w1', 'vinted', '11', 'pending_review', 'prefilter passed; catalog match 1001',
                                       title='LEGO 1001', price_pln=50, original_price=50, original_currency='PLN',
                                       domain_metadata={'catalog_status': 'eligible', 'catalog_reason': 'eligible', 'sets': [{'set_num': '1001-1', 'name': 'Start Castle', 'year': 1994}]}))
        c, _ = repo.ingest(Observation('w1', 'vinted', '12', 'pending_review', 'prefilter passed',
                                       title='stare klocki', image_urls=('https://images.vinted.net/b.jpg',)))
        seen = {}

        def handler(model, messages):
            ids = [ident for ident in ('10', '11', '12') if ident in str(messages)]
            if model == 'triage-m':
                return _reply(verdicts=[{'listing_id': '10', 'relevant': True, 'confidence': 0.91,
                                         'reason': 'vintage box photo'}])
            seen.setdefault(model, []).extend(ids)
            if model == 'text-m':
                return _reply(verdicts=[{'listing_id': '11', 'accepted': True, 'confidence': 0.8,
                                         'reason': 'numbered set'}])
            return _reply(verdicts=[{'listing_id': '12', 'accepted': False, 'confidence': 0.7,
                                     'reason': 'single minifigure'}])

        llm = FakeLLM(handler)
        triage = run_triage(repo, watcher, llm, domain, image_fetcher=lambda url: tiny_jpeg())
        assert triage.claimed == 1 and triage.promoted == 1
        review = run_review(repo, watcher, llm, domain, image_fetcher=lambda url: tiny_jpeg())
        assert review.claimed == 2 and review.approved == 1 and review.rejected == 1
        rows = {offer.id: offer for offer in repo.engine.connect().execute(select(Offer.__table__)).mappings()}
        # triage offer promoted, vision_checked recorded
        triaged = repo.get_offer(a.id)
        assert triaged.review_status == 'needs_detail' and triaged.vision_checked is True
        assert triaged.confidence == pytest.approx(0.91)
        approved = repo.get_offer(b.id)
        rejected = repo.get_offer(c.id)
        assert approved.review_status == 'approved' and approved.vision_checked is False
        assert approved.stage == 'pending_review' and approved.delivery_status == 'pending'
        assert rejected.review_status == 'rejected' and rejected.vision_checked is True
        # independent models were called per step
        models = [model for model, _ in llm.calls]
        assert models.count('triage-m') == 1 and models.count('text-m') == 1 and models.count('vis-m') == 1
        with Session(repo.engine) as session:
            events = session.scalars(select(OfferEvent).order_by(OfferEvent.id)).all()
        triage_event = next(e for e in events if e.event_type == 'transition' and e.stage == 'needs_triage')
        assert triage_event.model == 'triage-m' and triage_event.action == 'triage'
        review_models = {e.model for e in events if e.stage == 'pending_review'}
        assert review_models == {'text-m', 'vis-m'}
        # every non-imported offer has an audit trail from ingest to decision
        for offer_id in (a.id, b.id, c.id):
            history = [e for e in events if e.offer_id == offer_id]
            assert history[0].event_type == 'ingested' and history[-1].event_type == 'transition'
            assert all(e.reason for e in history)
    finally:
        repo.engine.dispose()


def test_dynamic_image_packing_stays_within_budget(tmp_path):
    repo, _ = make_repo(tmp_path)
    class Item:
        def __init__(self, ident):
            self.images = ['u1', 'u2', 'u3']
            self.record = type('R', (), {'listing_id': ident})()
    batches = pack_image_batches([Item('a'), Item('b'), Item('c')], 3, 8)
    assert [[item.record.listing_id for item in batch] for batch in batches] == [['a', 'b'], ['c']]
    assert [sum(min(len(i.images), 3) for i in b) for b in batches] == [6, 3]
    with pytest.raises(ValueError):
        pack_image_batches([], 0, 8)
    # through the worker: 3 vision offers x 3 images -> requests with 6 and 3 image parts
    watcher = watcher_config(tmp_path, max_images_per_request=8)
    domain = get_domain(watcher)
    try:
        for index in range(3):
            repo.ingest(Observation('w1', 'vinted', f'20{index}', 'pending_review', 'prefilter passed',
                                    title='stare klocki', image_urls=(
                                        'https://images.vinted.net/1.jpg',
                                        'https://images.vinted.net/2.jpg',
                                        'https://images.vinted.net/3.jpg')))
        llm = FakeLLM(lambda model, messages: _reply(verdicts=[
            {'listing_id': ident, 'accepted': False, 'confidence': 0.4, 'reason': 'no'}
            for ident in ('200', '201', '202') if ident in str(messages)]))
        report = run_review(repo, watcher, llm, domain, image_fetcher=lambda url: tiny_jpeg())
        assert report.claimed == 3 and report.rejected == 3
        assert [_images_in(messages) for _, messages in llm.calls] == [6, 3]
    finally:
        repo.engine.dispose()


def test_pillow_resizes_to_1024_jpeg():
    from PIL import Image
    source = io.BytesIO()
    Image.new('RGB', (2000, 1500), (10, 120, 200)).save(source, format='PNG')
    jpeg = resize_jpeg(source.getvalue())
    with Image.open(io.BytesIO(jpeg)) as out:
        assert out.format == 'JPEG'
        assert max(out.size) <= 1024
        assert out.mode == 'RGB'


def test_llm_429_requeues_claims_and_persists_backoff(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        offer, _ = repo.ingest(Observation('w1', 'vinted', '30', 'needs_triage', 'triage me',
                                           title='klocki', image_urls=('https://images.vinted.net/a.jpg',)))
        calls = {'n': 0}

        def rate_limited(model, messages):
            calls['n'] += 1
            raise LLMRateLimited('429', status=429, retry_after=120)

        llm = FakeLLM(rate_limited)
        report = run_triage(repo, watcher, llm, domain, image_fetcher=lambda url: tiny_jpeg(), now=NOW)
        assert report.rate_limited and report.released == 1
        current = repo.get_offer(offer.id)
        assert current.review_status == 'needs_triage'
        assert current.lease_token is None and current.lease_owner is None
        store = RuntimeStore(repo)
        backoff = store.get_llm_backoff('triage-m', now=NOW + __import__('datetime').timedelta(seconds=60))
        assert backoff and backoff['reason'] == 'rate_limited'
        again = run_triage(repo, watcher, FakeLLM(rate_limited), domain,
                           image_fetcher=lambda url: tiny_jpeg(), now=NOW + __import__('datetime').timedelta(seconds=60))
        assert again.claimed == 0 and calls['n'] == 1
        assert store.get_llm_backoff('triage-m', now=NOW + __import__('datetime').timedelta(seconds=121)) is None
    finally:
        repo.engine.dispose()


def test_slack_fail_closed_leaves_review_inflight_and_never_double_posts(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        offer, _ = repo.ingest(Observation('w1', 'olx', '40', 'pending_review', 'prefilter passed',
                                           title='LEGO 1001', listing_url='https://www.olx.pl/d/oferta/x-40.html'))
        claim = repo.claim('pending_review', 'review', 1, 60)[0]
        repo.complete(claim, 'approved', 'step2 review accepted: ok', model='text-m')

        attempts = {'n': 0, 'lock_free': False}

        def timeout_post(payload, token, timeout):
            attempts['n'] += 1
            # No DB transaction may be held while Slack HTTP is in flight.
            other = Repository(sqlite_url(repo))
            try:
                other.record_event(offer.id, 'concurrency_probe', reason='write during Slack call')
                attempts['lock_free'] = True
            finally:
                other.engine.dispose()
            raise TimeoutError('slack timed out')

        notifier = SlackNotifier('#offers', token='xoxb-test-token', post=timeout_post)
        report = run_notifier(repo, watcher, notifier, domain)
        assert report.errors == 1 and attempts['n'] == 1 and attempts['lock_free']
        current = repo.get_offer(offer.id)
        assert current.delivery_status == 'review_inflight' and current.slack_ts is None
        # Second pass never sees the offer: no double-post while review_inflight.
        second = run_notifier(repo, watcher, notifier, domain)
        assert second.claimed == 0 and attempts['n'] == 1
        with Session(repo.engine) as session:
            events = session.scalars(select(OfferEvent).where(OfferEvent.offer_id == offer.id)).all()
        assert any(e.event_type == 'delivery_failed' for e in events)
    finally:
        repo.engine.dispose()


def sqlite_url(repo):
    return repo.engine.url.render_as_string(hide_password=False)


def test_notifier_success_paths_and_payload_escaping(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        offer, _ = repo.ingest(Observation('w1', 'vinted', '50', 'pending_review', 'prefilter passed',
                                           title='<script>lego</script>', listing_url='javascript:alert(1)',
                                           price_pln=49))
        claim = repo.claim('pending_review', 'review', 1, 60)[0]
        repo.complete(claim, 'approved', 'accepted', model='vis-m')
        payload = build_payload(repo.get_offer(offer.id), '#offers')
        header = payload['blocks'][0]
        body = payload['blocks'][1]['text']['text']
        assert header['type'] == 'header' and header['text']['text'] == '<script>lego</script>'
        assert '<script>' not in body and 'javascript:' not in body
        assert 'No Vinted listing URL available' in body
        assert 'Platform' not in header['text']['text'] and 'Platform' not in body
        posted = {}

        def ok_post(payload, token, timeout):
            posted['channel'] = payload['channel']
            return {'ok': True, 'channel': '#offers', 'ts': '123.456'}

        notifier = SlackNotifier('#offers', token='xoxb-test-token', post=ok_post)
        report = run_notifier(repo, watcher, notifier, domain)
        assert report.decided == 1 and posted['channel'] == '#offers'
        current = repo.get_offer(offer.id)
        assert current.delivery_status == 'posted' and current.slack_ts == '123.456'
        bad = SlackNotifier('#offers', token='xoxb-test-token',
                            post=lambda p, t, s: {'ok': True, 'channel': '#wrong', 'ts': '1'})
        offer2, _ = repo.ingest(Observation('w1', 'olx', '51', 'pending_review', 'p', title='LEGO 1002'))
        claim = repo.claim('pending_review', 'review', 1, 60)[0]
        repo.complete(claim, 'approved', 'accepted', model='text-m')
        assert bad.send(repo.get_offer(offer2.id)).error == 'channel_mismatch'
        # dry_run posts without any Slack credentials
        offer3, _ = repo.ingest(Observation('w1', 'olx', '52', 'pending_review', 'p', title='LEGO 1003'))
        claim = repo.claim('pending_review', 'review', 1, 60)[0]
        repo.complete(claim, 'approved', 'accepted', model='text-m')
        dry = run_notifier(repo, watcher, DryRunNotifier('#offers'), domain)
        assert dry.decided == 2 and repo.get_offer(offer3.id).slack_ts == f'dry-run:{offer3.id}'
    finally:
        repo.engine.dispose()


def test_generic_watcher_yaml_runs_full_pipeline_without_code_changes(tmp_path):
    watchers_dir = tmp_path / 'watchers'
    watchers_dir.mkdir()
    (watchers_dir / 'books.yaml').write_text('''
id: books
enabled: true
domain: generic
max_price_pln: 60
max_age_hours: 24
rules:
  max_price: 60
  params:
    block_keywords: [ksiazka]
    min_confidence: 0.5
ai:
  step1_triage: {enabled: true, model: "triage-m"}
  step2_review: {enabled: true, text_model: "review-m", vision_model: "review-m"}
notifier: {type: dry_run, channel: "#books"}
platforms:
  olx:
    interval_seconds: 900
    queries: [vintage lego]
''', encoding='utf-8')
    app = tmp_path / 'app.yaml'
    app.write_text(f'database:\n  url: sqlite:///{tmp_path / "books.db"}\n', encoding='utf-8')
    from offer_watcher.cli import main
    import sys
    assert main(['migrate', '--app', str(app), '--watchers', str(watchers_dir)]) == 0
    _, watchers = load_config(app, watchers_dir)
    watcher = watchers[0]
    from offer_watcher.scheduler import run_tick
    from offer_watcher.transports import FixtureTransport
    transport = FixtureTransport.from_manifest(ROOT / 'tests/fixtures/tick_fixtures.json')
    repo = Repository(f'sqlite:///{tmp_path / "books.db"}')
    try:
        domain = get_domain(watcher, None)
        assert domain.name == 'generic'
        result = run_tick(repo, watcher, 'olx', now=NOW, transport=transport, domain=domain)
        assert result.status == 'ok', result.summary
        queued = repo.engine.connect().execute(select(Offer.id, Offer.listing_id).where(
            Offer.watcher_id == 'books')).all()
        assert queued, 'generic watcher queued no offers from the fixture page'
        # keyword/routing uses only YAML: a blocked keyword title is rejected by prefilter
        from offer_watcher.listings import ListingPrice, NormalizedListing
        blocked = NormalizedListing('olx', '999', 'LEGO ksiazka zestaw', 'https://www.olx.pl/d/oferta/x-999.html',
                                    ListingPrice('priced', 10, 'PLN'), NOW.isoformat(), None)
        decision = domain.prefilter_card(blocked, NOW, max_price=40)
        assert decision.verdict == 'rejected' and 'blocked keyword' in decision.reason
        llm = FakeLLM(lambda model, messages: _reply(verdicts=[
            {'listing_id': ident, 'accepted': True, 'confidence': 0.9, 'reason': 'matched'}
            for ident in {row.listing_id for row in queued}]))
        review = run_review(repo, watcher, llm, domain)
        assert review.approved >= 1
        notify = run_notifier(repo, watcher, DryRunNotifier('#books'), domain)
        assert notify.decided >= 1
        with Session(repo.engine) as session:
            approved = session.scalars(select(Offer).where(Offer.review_status == 'approved')).all()
            assert approved and all(o.delivery_status == 'posted' for o in approved)
    finally:
        repo.engine.dispose()


def test_slack_accepts_channel_id_when_configured_by_name():
    from types import SimpleNamespace
    offer = SimpleNamespace(id=1, title='t', platform='vinted', listing_url=None, price_pln=None,
                            reason='r', original_price=None, original_currency=None)
    notifier = SlackNotifier('#offers', token='xoxb-test-token',
                             post=lambda p, t, s: {'ok': True, 'channel': 'C01234567', 'ts': '9.9'})
    result = notifier.send(offer)
    assert result.ok and result.ts == '9.9'
    missing = SlackNotifier('#offers', token='xoxb-test-token',
                            post=lambda p, t, s: {'ok': True, 'channel': '', 'ts': '9.9'})
    assert missing.send(offer).error == 'missing_channel'


def test_pack_never_exceeds_request_budget_for_a_single_offer():
    class Item:
        images = ['a', 'b', 'c']
        record = type('R', (), {'listing_id': 'x'})()
    batches = pack_image_batches([Item()], 3, 2)
    assert len(batches) == 1 and len(batches[0][0].images) == 2


def test_triage_does_not_decide_when_vision_images_cannot_be_fetched(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        offer, _ = repo.ingest(Observation('w1', 'vinted', '60', 'needs_triage', 'triage me',
                                           title='klocki', image_urls=('https://images.vinted.net/x.jpg',)))

        def boom(url):
            raise OSError('network down')

        def never(model, messages):
            raise AssertionError('LLM must not be called without images')

        report = run_triage(repo, watcher, FakeLLM(never), domain, image_fetcher=boom, now=NOW)
        assert report.claimed == 1 and report.released == 1 and report.decided == 0
        current = repo.get_offer(offer.id)
        assert current.review_status == 'needs_triage' and current.vision_checked is None
        assert current.lease_owner is None and current.lease_token is None
    finally:
        repo.engine.dispose()


def test_pending_delivery_is_scoped_per_watcher(tmp_path):
    repo, _ = make_repo(tmp_path)
    try:
        for index in range(3):
            offer, _ = repo.ingest(Observation('busy', 'olx', f'8{index}', 'pending_review', 'p'))
            claim = repo.claim('pending_review', 'x', 1, 60, watcher_id='busy')[0]
            repo.complete(claim, 'approved', 'ok', model='m')
        other, _ = repo.ingest(Observation('quiet', 'olx', '90', 'pending_review', 'p'))
        claim = repo.claim('pending_review', 'x', 1, 60, watcher_id='quiet')[0]
        repo.complete(claim, 'approved', 'ok', model='m')
        scoped = repo.pending_delivery(1, watcher_id='quiet')
        assert [offer.id for offer in scoped] == [other.id]
        assert len(repo.pending_delivery(1)) == 1  # global limit would starve 'quiet'
        assert len(repo.pending_delivery(10, watcher_id='busy')) == 3
    finally:
        repo.engine.dispose()


def test_catalog_metadata_is_persisted_and_vetoes_accessory_acceptance(tmp_path):
    from offer_watcher.catalog import load_catalog_dir
    from offer_watcher.domains.base import ReviewVerdict
    from offer_watcher.listings import ListingPrice, NormalizedListing
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    catalog = load_catalog_dir(ROOT / 'tests/fixtures/rebrickable')
    domain = get_domain(watcher, catalog)
    try:
        eligible = NormalizedListing('vinted', '70', 'LEGO 1001 Start Castle', 'https://www.vinted.pl/items/70',
                                     ListingPrice('priced', 50, 'PLN'), None, None)
        decision = domain.prefilter_card(eligible, NOW, catalog=catalog)
        assert decision.verdict == 'needs_detail'
        assert decision.metadata['catalog_status'] == 'eligible'
        assert decision.metadata['sets'] == [{'set_num': '1001-1', 'name': 'Start Castle', 'year': 1994}]
        accessory = NormalizedListing('vinted', '71', 'LEGO 1001 tylko pudełko', 'https://www.vinted.pl/items/71',
                                      ListingPrice('priced', 50, 'PLN'), None, None)
        accessory_meta = domain.prefilter_card(accessory, NOW, catalog=catalog).metadata
        assert accessory_meta['catalog_status'] == 'accessory_only'
        # Acceptance contradicting the deterministic catalog decision is vetoed.
        offer = type('O', (), {'domain_metadata_json': __import__('json').dumps(accessory_meta)})()
        vetoed = domain.postcheck_verdict(offer, ReviewVerdict(True, 0.95, 'looks complete', False))
        assert vetoed.accepted is False and 'overridden' in vetoed.reason
        # Ingestion persists the catalog evidence on the offer row.
        olx = NormalizedListing('olx', '72', 'LEGO 1001 Start Castle', 'https://www.olx.pl/d/oferta/x-72.html',
                                ListingPrice('priced', 50, 'PLN'), NOW.isoformat(), None)
        from offer_watcher.ingestion import ingest_listings
        ingest_listings(repo, [olx], 'w1', NOW, watcher.price_cap(), catalog=catalog, domain=domain)
        from sqlalchemy import select
        from offer_watcher.models import Offer
        with Session(repo.engine) as session:
            row = session.scalar(select(Offer).where(Offer.listing_id == '72'))
            stored = __import__('json').loads(row.domain_metadata_json)
            assert stored['catalog_status'] == 'eligible' and stored['sets'][0]['set_num'] == '1001-1'
    finally:
        repo.engine.dispose()


def test_catalog_veto_rejects_out_of_policy_vinted_cards_at_ingestion():
    from offer_watcher.catalog import load_catalog_dir
    from offer_watcher.listings import ListingPrice, NormalizedListing
    from offer_watcher.config import WatcherConfig
    from offer_watcher.domains import get_domain
    config = WatcherConfig.model_validate({
        'id': 'w1', 'domain': 'lego_vintage',
        'platforms': {'olx': {'interval_seconds': 60, 'queries': ['q']}},
    })
    catalog = load_catalog_dir(ROOT / 'tests/fixtures/rebrickable')
    domain = get_domain(config, catalog)

    def card(listing_id, title):
        return NormalizedListing(
            'vinted', listing_id, title, f'https://www.vinted.pl/items/{listing_id}',
            ListingPrice('priced', 50, 'PLN'), None, None,
            ('https://images1.vinted.net/x.webp',))

    modern = domain.prefilter_card(card('401', 'LEGO 1004 Modern Castle'), NOW, catalog=catalog)
    assert modern.verdict == 'rejected' and modern.reason.startswith('catalog prefilter rejected')
    assert modern.metadata['catalog_status'] == 'rejected'
    accessory = domain.prefilter_card(card('402', 'LEGO 1001 tylko pudełko'), NOW, catalog=catalog)
    assert accessory.verdict == 'rejected' and accessory.reason == 'catalog listing is accessory-only'
    eligible = domain.prefilter_card(card('403', 'LEGO 1001 Start Castle'), NOW, catalog=catalog)
    assert eligible.verdict == 'needs_detail'
    assert eligible.metadata['catalog_status'] == 'eligible'


def test_ensure_nbp_table_refreshes_stale_cache_and_never_fabricates(tmp_path):
    import json as _json
    import time as _time
    from offer_watcher.fx import ensure_nbp_table
    payload = {'table': 'A', 'effectiveDate': '2026-01-15',
               'rates': [{'code': 'EUR', 'mid': 4.30}]}
    calls = []

    def fake_fetch(target):
        calls.append(str(target))
        target.write_text(_json.dumps(payload), encoding='utf-8')

    data_dir = tmp_path / 'data'
    base = _time.time()
    table = ensure_nbp_table(data_dir, fetcher=fake_fetch, now=base)
    assert table is not None and table.rate('EUR') == __import__('decimal').Decimal('4.30')
    assert len(calls) == 1
    ensure_nbp_table(data_dir, fetcher=fake_fetch, now=base + 5 * 3600)
    assert len(calls) == 1  # 6 h refresh interval: fresh cache is reused
    ensure_nbp_table(data_dir, fetcher=fake_fetch, now=base + 7 * 3600)
    assert len(calls) == 2  # stale Table A refreshed
    missing = ensure_nbp_table(tmp_path / 'other', fetcher=lambda target: None, now=base)
    assert missing is None


def test_ensure_nbp_table_outdated_cache_and_refresh_failures_warn(tmp_path, caplog):
    import json as _json
    import logging
    import os
    import time as _time
    from offer_watcher.fx import ensure_nbp_table
    payload = {'table': 'A', 'effectiveDate': '2026-01-15',
               'rates': [{'code': 'EUR', 'mid': 4.30}]}
    data_dir = tmp_path / 'data'
    target = data_dir / 'fx' / 'nbp_table_a.json'
    target.parent.mkdir(parents=True)
    target.write_text(_json.dumps(payload), encoding='utf-8')
    now = _time.time()
    old = now - 8 * 86400
    os.utime(target, (old, old))
    with caplog.at_level(logging.WARNING, logger='offer_watcher.fx'):
        result = ensure_nbp_table(data_dir, fetcher=lambda path: False, now=now)
    assert result is None  # last successful refresh > 7 days ago is outdated
    assert any('outdated' in record.getMessage() for record in caplog.records)

    caplog.clear()
    empty_dir = tmp_path / 'empty'
    with caplog.at_level(logging.WARNING, logger='offer_watcher.fx'):
        missing = ensure_nbp_table(empty_dir, fetcher=lambda path: False, now=now)
    assert missing is None
    messages = ' '.join(record.getMessage() for record in caplog.records)
    assert 'refresh did not succeed' in messages and 'cache is missing' in messages


def test_verdicts_use_platform_scoped_identity_for_colliding_listing_ids(tmp_path):
    from sqlalchemy import select as _select
    from offer_watcher.models import Offer as _Offer
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        olx, _ = repo.ingest(Observation('w1', 'olx', '1', 'pending_review', 'prefilter passed',
                                         title='LEGO 1001', price_pln=50, original_price=50,
                                         original_currency='PLN', domain_metadata={'catalog_status': 'eligible', 'catalog_reason': 'eligible', 'sets': [{'set_num': '1001-1', 'name': 'Start Castle', 'year': 1994}]}))
        vinted, _ = repo.ingest(Observation('w1', 'vinted', '1', 'pending_review', 'prefilter passed',
                                            title='LEGO 1001', price_pln=50, original_price=50,
                                            original_currency='PLN', domain_metadata={'catalog_status': 'eligible', 'catalog_reason': 'eligible', 'sets': [{'set_num': '1001-1', 'name': 'Start Castle', 'year': 1994}]}))
        seen = {}

        def handler(model, messages):
            seen['messages'] = messages
            return _reply(verdicts=[
                {'listing_id': 'vinted:1', 'accepted': False, 'confidence': 0.9, 'reason': 'vinted reject'},
                {'listing_id': 'olx:1', 'accepted': True, 'confidence': 0.8, 'reason': 'olx accept'},
            ])

        report = run_review(repo, watcher, FakeLLM(handler), domain)
        assert report.claimed == 2 and report.approved == 1 and report.rejected == 1
        assert repo.get_offer(olx.id).review_status == 'approved'
        assert repo.get_offer(vinted.id).review_status == 'rejected'
        assert repo.get_offer(olx.id).reason.endswith('olx accept')
        assert repo.get_offer(vinted.id).reason.endswith('vinted reject')
        assert 'olx:1' in str(seen['messages']) and 'vinted:1' in str(seen['messages'])
    finally:
        repo.engine.dispose()


def test_review_requeues_only_offer_whose_own_images_failed(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        broken, _ = repo.ingest(Observation('w1', 'vinted', '80', 'pending_review', 'prefilter passed',
                                            title='stare klocki',
                                            image_urls=('https://images.vinted.net/broken.jpg',)))
        ok, _ = repo.ingest(Observation('w1', 'vinted', '81', 'pending_review', 'prefilter passed',
                                        title='stare klocki 2',
                                        image_urls=('https://images.vinted.net/good.jpg',)))
        seen = {}

        def fetcher(url):
            if 'good' in url:
                return tiny_jpeg()
            raise OSError('image unavailable')

        def handler(model, messages):
            seen['messages'] = messages
            return _reply(verdicts=[{'listing_id': 'vinted:81', 'accepted': False,
                                     'confidence': 0.6, 'reason': 'partial lot'}])

        report = run_review(repo, watcher, FakeLLM(handler), domain, image_fetcher=fetcher)
        assert report.claimed == 2 and report.deferred == 1 and report.rejected == 1
        assert repo.get_offer(broken.id).review_status == 'pending_review'
        assert repo.get_offer(broken.id).lease_token is None
        assert repo.get_offer(broken.id).vision_checked is None
        assert repo.get_offer(ok.id).review_status == 'rejected'
        assert repo.get_offer(ok.id).vision_checked is True
        assert _images_in(seen['messages']) == 1
        assert 'broken.jpg' not in str(seen['messages'])
    finally:
        repo.engine.dispose()


def test_review_429_requeues_every_claimed_group(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        text_offer, _ = repo.ingest(Observation('w1', 'vinted', '90', 'pending_review', 'prefilter passed',
                                                title='LEGO 1001', price_pln=50,
                                                domain_metadata={'catalog_status': 'eligible', 'catalog_reason': 'eligible', 'sets': []}))
        vision_offer, _ = repo.ingest(Observation('w1', 'vinted', '91', 'pending_review', 'prefilter passed',
                                                 title='stare klocki',
                                                 image_urls=('https://images.vinted.net/v.jpg',)))

        def rate_limited(model, messages):
            raise LLMRateLimited('429', status=429, retry_after=60)

        report = run_review(repo, watcher, FakeLLM(rate_limited), domain,
                            image_fetcher=lambda url: tiny_jpeg(), now=NOW)
        assert report.rate_limited and report.released == 2
        for offer in (text_offer, vision_offer):
            current = repo.get_offer(offer.id)
            assert current.review_status == 'pending_review'
            assert current.lease_owner is None and current.lease_token is None
    finally:
        repo.engine.dispose()


def test_queue_depths_reports_review_inflight(tmp_path):
    repo, _ = make_repo(tmp_path)
    try:
        offer, _ = repo.ingest(Observation('w1', 'olx', '95', 'pending_review', 'p', title='LEGO 1005'))
        claim = repo.claim('pending_review', 'x', 1, 60)[0]
        repo.complete(claim, 'approved', 'ok', model='m')
        assert repo.queue_depths() == [('w1', 'olx', 'approved', 1)]
        assert repo.mark_delivery_inflight(offer.id)
        assert repo.queue_depths() == [('w1', 'olx', 'review_inflight', 1)]
        repo.complete_delivery(offer.id, '1.2')
        assert repo.queue_depths() == [('w1', 'olx', 'approved', 1)]
    finally:
        repo.engine.dispose()


def test_verify_option_uses_ca_file_only_when_present(tmp_path):
    from offer_watcher.core.llm import verify_option
    ca = tmp_path / 'ca.crt'
    ca.write_text('-----BEGIN CERTIFICATE-----\n', encoding='utf-8')
    assert verify_option(str(ca)) == str(ca)
    assert verify_option(str(tmp_path / 'missing.crt')) is True
    assert verify_option(None) is True


def test_vision_routing_covers_suspicious_and_short_description_offers(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        suspicious, _ = repo.ingest(Observation(
            'w1', 'vinted', '300', 'pending_review', 'prefilter passed',
            title='LEGO 1001 tylko pudełko bez kompletu',
            image_urls=('https://images.vinted.net/s.jpg',)))
        short, _ = repo.ingest(Observation(
            'w1', 'vinted', '301', 'pending_review', 'prefilter passed',
            title='LEGO 1002', description='stan bdb',
            image_urls=('https://images.vinted.net/t.jpg',)))
        no_images, _ = repo.ingest(Observation(
            'w1', 'vinted', '302', 'pending_review', 'prefilter passed',
            title='stare klocki bez zdjec', description='długi opis oferty sprzedawcy o klockach'))
        seen = []

        def handler(model, messages):
            seen.append(model)
            return _reply(verdicts=[
                {'listing_id': ident, 'accepted': False, 'confidence': 0.5, 'reason': 'no'}
                for ident in ('300', '301') if ident in str(messages)])

        report = run_review(repo, watcher, FakeLLM(handler), domain,
                            image_fetcher=lambda url: tiny_jpeg(), now=NOW)
        assert report.claimed == 3 and report.deferred == 1 and report.rejected == 2
        assert seen == ['vis-m']
        assert repo.get_offer(suspicious.id).vision_checked is True
        assert repo.get_offer(short.id).vision_checked is True
        assert repo.get_offer(short.id).review_status == 'rejected'
        # Vision-required offer without images is requeued, never text-reviewed.
        assert repo.get_offer(no_images.id).review_status == 'pending_review'
        assert repo.get_offer(no_images.id).lease_token is None
        assert repo.get_offer(no_images.id).vision_checked is None
        assert 'text-m' not in seen
    finally:
        repo.engine.dispose()


def test_vision_offer_without_images_is_rejected_after_bounded_deferrals(tmp_path):
    repo, _ = make_repo(tmp_path)
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    try:
        offer, _ = repo.ingest(Observation(
            'w1', 'olx', '303', 'pending_review', 'prefilter passed',
            title='zestawy lego bez set number'))
        seen = []

        def handler(model, messages):
            seen.append(model)
            return _reply(verdicts=[])

        for attempt in range(1, 4):
            with repo.engine.begin() as conn:
                conn.execute(update(Offer).where(Offer.id == offer.id).values(defer_until=None))
            report = run_review(repo, watcher, FakeLLM(handler), domain,
                                image_fetcher=lambda url: tiny_jpeg(), now=NOW)
            assert report.claimed == 1
            current = repo.get_offer(offer.id)
            if attempt < 3:
                assert report.deferred == 1 and report.released == 1
                assert current.review_status == 'pending_review'
            else:
                assert report.rejected == 1 and report.decided == 1
                assert current.review_status == 'rejected'
                assert 'after 3 attempts' in current.reason
                assert current.vision_checked is False
        assert seen == []
    finally:
        repo.engine.dispose()


def test_generic_domain_uses_watcher_ai_prompt_overrides(tmp_path):
    from offer_watcher.domains import get_domain
    config = WatcherConfig.model_validate({
        'id': 'g', 'domain': 'generic', 'max_price_pln': 30,
        'platforms': {'olx': {'interval_seconds': 60, 'queries': ['q']}},
        'rules': {'max_price': 30, 'params': {'triage_prompt': 'from params', 'review_prompt': 'from params'}},
        'ai': {'step1_triage': {'enabled': True, 'model': 'm', 'prompt': 'ai triage prompt'},
               'step2_review': {'enabled': True, 'text_model': 'm', 'vision_model': 'm',
                                'prompt': 'ai review prompt'}},
    })
    domain = get_domain(config)
    assert domain.build_triage_prompt().system == 'ai triage prompt'
    assert domain.build_review_prompt(vision=False).system == 'ai review prompt'
    config.rules.params = {}
    domain = get_domain(config)
    assert domain.build_triage_prompt().system == 'ai triage prompt'


def test_redirect_handler_rejects_offhost_image_redirects():
    from offer_watcher.core.pipeline import _SafeImageRedirect, _validate_image_url
    import urllib.request as _u
    request = _u.Request('https://images.vinted.net/a.jpg')
    handler = _SafeImageRedirect()
    with pytest.raises(ValueError):
        handler.redirect_request(request, None, 302, 'Found', {}, 'https://evil.example/x.jpg')
    with pytest.raises(ValueError):
        _validate_image_url('http://images.vinted.net/a.jpg')
    with pytest.raises(ValueError):
        _validate_image_url('https://user:pass@images.vinted.net/a.jpg')
    with pytest.raises(ValueError):
        _validate_image_url('https://images.vinted.net.evil.example/a.jpg')
    assert _validate_image_url('https://images.vinted.net/a.jpg') == 'https://images.vinted.net/a.jpg'


def test_slack_payload_uses_catalog_image_never_listing_photo():
    from types import SimpleNamespace
    offer = SimpleNamespace(id=7, title='LEGO 6514', platform='olx', listing_url='https://www.olx.pl/d/oferta/x-7.html',
                            price_pln=40, reason='ok', original_price=None, original_currency=None,
                            image_urls='["https://ireland.apollo.olxcdn.com:443/v1/files/a/image;s=1500x2000"]')
    catalog = {'catalog_image': 'https://cdn.rebrickable.com/media/sets/6514-1/12165.jpg'}
    payload = build_payload(offer, 'C00000000000', catalog)
    header, text = payload['blocks'][0], payload['blocks'][1]
    assert header == {'type': 'header', 'text': {'type': 'plain_text', 'text': 'LEGO 6514'}}
    assert text['accessory']['image_url'] == catalog['catalog_image']
    assert text['accessory']['alt_text'] == 'Catalog image, not listing photo'
    assert 'Catalog image, not listing photo' in text['text']['text']
    assert 'Platform' not in text['text']['text']
    assert 'View OLX offer' in text['text']['text']
    assert payload['text'].startswith('OLX offer: ')
    # No catalog image -> no thumbnail at all (listing photo is never used in Slack).
    assert 'accessory' not in build_payload(offer, 'C00000000000')['blocks'][1]
    evil = {'catalog_image': 'https://evil.example/x.jpg'}
    assert 'accessory' not in build_payload(offer, 'C00000000000', evil)['blocks'][1]


def test_catalog_img_url_propagates_to_enrichment_and_metadata():
    from offer_watcher.catalog import SetRecord, _set_rows, _theme_rows
    themes = {'1': ('1', 'Castle', 0)}
    sets = _set_rows([{'set_num': '6000-1', 'name': 'Royal Knight', 'year': '1995', 'theme_id': '1',
                       'img_url': 'https://cdn.rebrickable.com/media/sets/6000-1/1.jpg'}], themes)
    assert sets[0].img_url == 'https://cdn.rebrickable.com/media/sets/6000-1/1.jpg'
    bad = _set_rows([{'set_num': '6001-1', 'name': 'Royal Knight 2', 'year': '1995', 'theme_id': '1',
                      'img_url': 'https://evil.example/x.jpg'}], themes)
    assert bad[0].img_url == ''
    domain = get_domain(watcher_config(Path('/tmp')))
    offer = type('O', (), {'domain_metadata_json': __import__('json').dumps({'sets': [
        {'set_num': '6000-1', 'name': 'Royal Knight', 'year': 1995,
         'img_url': 'https://cdn.rebrickable.com/media/sets/6000-1/1.jpg'}]})})()
    assert domain.enrich_notification(offer)['catalog_image'].startswith('https://cdn.rebrickable.com/')
    from offer_watcher.catalog import Catalog, ThemeRecord
    catalog = Catalog(sets, [ThemeRecord('1', 'Castle', '')])
    history_domain = get_domain(watcher_config(Path('/tmp')), catalog)
    legacy_offer = type('O', (), {'domain_metadata_json': __import__('json').dumps(
        {'sets': [{'set_num': '6000-1', 'name': 'Royal Knight', 'year': 1995}]})})()
    assert history_domain.enrich_notification(legacy_offer)['catalog_image'] == (
        'https://cdn.rebrickable.com/media/sets/6000-1/1.jpg')


def test_lego_apparel_and_suspicious_title_lists_come_from_config():
    watcher = WatcherConfig.model_validate({
        'id': 'w', 'domain': 'lego_vintage',
        'platforms': {'olx': {'interval_seconds': 60, 'queries': ['x']}},
        'rules': {'params': {'apparel_brands': ['custombrand'],
                             'suspicious_title_tokens': ['customtoken']}},
    })
    domain = get_domain(watcher)
    vinted = type('L', (), {
        'platform': 'vinted', 'title': 'Custombrand LEGO 1001', 'listing_id': '1',
        'listing_url': 'https://www.vinted.pl/items/1', 'price': None,
        'posted_at': None, 'refreshed_at': None, 'image_urls': (), 'description': '',
    })()
    rejected = domain.prefilter_card(vinted, NOW)
    assert rejected.verdict == 'rejected' and rejected.reason == 'apparel brand listing outside domain'
    offer = type('O', (), {'title': 'LEGO 1001 customtoken', 'description': 'dlugi opis ponizej progu',
                           'domain_metadata_json': None})()
    assert domain.needs_vision(offer) is True


def test_unconfirmed_catalogue_requires_high_confidence_and_modern_prompt_guards(tmp_path):
    from offer_watcher.domains.base import ReviewVerdict
    watcher = watcher_config(tmp_path)
    domain = get_domain(watcher)
    missing = type('O', (), {'title': 'Lego City Policja', 'description': 'dlugi opis ponizej progu',
                             'domain_metadata_json': __import__('json').dumps(
                                 {'catalog_status': 'missing', 'catalog_reason': 'missing', 'sets': []})})()
    assert domain.needs_vision(missing) is True
    vetoed = domain.postcheck_verdict(missing, ReviewVerdict(True, 0.84, 'vintage style', True))
    assert vetoed.accepted is False and 'unconfirmed' in vetoed.reason
    confident = domain.postcheck_verdict(missing, ReviewVerdict(True, 0.95, 'clear vintage photos', True))
    assert confident.accepted is True
    prompt = domain.build_review_prompt(vision=True).system
    assert '6-wide' in prompt and '4-wide' in prompt and '2003+' in prompt
    assert 'never invent a year' in prompt
    tprompt = domain.build_triage_prompt().system
    assert 'modern' in tprompt.lower() and '6-wide' in tprompt


def test_vinted_search_pacing_and_per_platform_active_ticks(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import offer_watcher.scheduler as scheduler_mod
    from offer_watcher.listings import ParseResult
    from offer_watcher.scheduler import run_tick
    repo, _ = make_repo(tmp_path)
    cfg = WatcherConfig.model_validate({
        'id': 'w1', 'enabled': True, 'domain': 'generic',
        'platforms': {
            'vinted': {'interval_seconds': 1800, 'queries': ['lego a', 'lego b'], 'max_detail_fetches': 0,
                       'search_interval_seconds': 2},
            'olx': {'interval_seconds': 900, 'queries': ['lego a']},
        },
    })
    sleeps = []
    monkeypatch.setattr(scheduler_mod.time, 'sleep', lambda seconds: sleeps.append(seconds))

    class FakeVinted:
        platform = 'vinted'
        allowed_hosts = frozenset(('vinted.pl', 'www.vinted.pl'))

        def fetch_search(self, query, page=1, *, now=None):
            return ParseResult(())

    class FakeOlx:
        platform = 'olx'
        allowed_hosts = frozenset(('olx.pl', 'www.olx.pl'))

        def fetch_search(self, query, page=1, *, now=None):
            return ParseResult(())

    now = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)
    try:
        result = run_tick(repo, cfg, 'vinted', now=now, adapter=FakeVinted())
        assert result.status == 'ok' and sleeps == [2]
        assert result.summary['searched'] == 2
        # an active Vinted tick must not block the OLX tick of the same watcher
        with scheduler_mod._ACTIVE_TICKS_GUARD:
            scheduler_mod._ACTIVE_TICKS.add('w1:vinted')
        try:
            olx = run_tick(repo, cfg, 'olx', now=now, adapter=FakeOlx())
            assert olx.status == 'ok'
            with scheduler_mod._ACTIVE_TICKS_GUARD:
                scheduler_mod._ACTIVE_TICKS.discard('w1:vinted')

            class FailingVinted(FakeVinted):
                def fetch_search(self, query, page=1, *, now=None):
                    from offer_watcher.transports import TransportError
                    raise TransportError('simulated browser timeout')

            failed = run_tick(repo, cfg, 'vinted', now=now, adapter=FailingVinted(), force=True)
            assert failed.status == 'failed'
            assert failed.summary['failure'] == 'transport_error'
            assert 'simulated browser timeout' in failed.summary['error_detail']
        finally:
            with scheduler_mod._ACTIVE_TICKS_GUARD:
                scheduler_mod._ACTIVE_TICKS.discard('w1:vinted')
                scheduler_mod._ACTIVE_TICKS.discard('w1:olx')
    finally:
        repo.engine.dispose()


def test_tick_lock_acquisition_is_race_safe(tmp_path):
    import threading
    repo, url = make_repo(tmp_path)
    barrier = threading.Barrier(3)
    results = []
    errors = []

    def worker(owner):
        local = Repository(url)
        try:
            store = RuntimeStore(local)
            barrier.wait()
            results.append((owner, store.acquire_tick_lock_token('w1', owner, 60, now=NOW)))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            local.engine.dispose()

    threads = [threading.Thread(target=worker, args=(f'owner-{i}',)) for i in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()
    repo.engine.dispose()
    assert not errors
    winners = [(owner, token) for owner, token in results if token is not None]
    assert len(winners) == 1
    store = RuntimeStore(Repository(url))
    assert store.acquire_tick_lock_token('w1', 'third', 60, now=NOW) is None
    owner, token = winners[0]
    assert store.release_tick_lock('w1', owner, token)
    third = store.acquire_tick_lock_token('w1', 'third', 60, now=NOW)
    assert third is not None
    assert store.release_tick_lock('w1', 'third', third)
