import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from offer_watcher.core.metrics import Metrics
from offer_watcher.models import Offer, OfferEvent
from offer_watcher.web import create_app

ROOT = Path(__file__).resolve().parents[1]


def migrated(tmp_path):
    url = f"sqlite:///{tmp_path / 'web.db'}"
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    engine = create_engine(url)
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        a = Offer(watcher_id='lego-vintage', platform='olx', listing_id='1', first_seen_at=now,
                  last_seen_at=now, review_status='approved', title='LEGO 1001 <b>x</b>',
                  listing_url='https://www.olx.pl/d/oferta/x-1.html', stage='pending_review',
                  reason='step2 review accepted: ok', confidence=0.87, vision_checked=True,
                  price_pln=50, original_price=50, original_currency='PLN', delivery_status='posted',
                  slack_ts='170.1', image_urls='["https://images.vinted.net/a.jpg","javascript:alert(1)"]',
                  domain_metadata_json='{"sets":[{"set_num":"1001"}]}')
        b = Offer(watcher_id='lego-vintage', platform='vinted', listing_id='2',
                  first_seen_at=now - timedelta(days=10), last_seen_at=now,
                  review_status='rejected', title='Old rejected', stage='needs_triage',
                  reason='step1 triage rejected: not lego')
        session.add_all([a, b])
        session.flush()
        session.add_all([
            OfferEvent(offer_id=a.id, event_type='ingested', occurred_at=now - timedelta(seconds=3),
                       stage='prefilter', action='ingest', reason='prefilter passed'),
            OfferEvent(offer_id=a.id, event_type='transition', occurred_at=now - timedelta(seconds=2),
                       stage='needs_triage', action='triage', reason='step1 triage relevant: box',
                       model='triage-m', confidence=0.91,
                       metadata_json='{"step":"step1_triage"}'),
            OfferEvent(offer_id=a.id, event_type='transition', occurred_at=now - timedelta(seconds=1),
                       stage='pending_review', action='review', reason='step2 review accepted: ok',
                       model='text-m', confidence=0.87),
        ])
        session.commit()
    engine.dispose()
    return url


@pytest.fixture
def client(tmp_path):
    url = migrated(tmp_path)
    metrics = Metrics(CollectorRegistry())
    with TestClient(create_app(url, metrics=metrics)) as c:
        c.metrics = metrics
        yield c


def test_health_probes_and_metrics(client):
    assert client.get('/healthz').json() == {'status': 'ok'}
    assert client.get('/readyz').json() == {'status': 'ready'}
    client.metrics.scrapes_total.labels(watcher='lego-vintage', platform='olx', status='ok').inc()
    client.metrics.scrape_errors.labels(watcher='lego-vintage', platform='vinted', error_type='blocked_403').inc()
    client.metrics.llm_requests.labels(watcher='lego-vintage', step='step2_review', model='text-m', status='ok').inc()
    client.metrics.llm_tokens.labels(watcher='lego-vintage', step='step2_review', model='text-m', kind='prompt').inc(42)
    client.metrics.triage_verdicts.labels(watcher='lego-vintage', verdict='relevant').inc()
    client.metrics.review_verdicts.labels(watcher='lego-vintage', verdict='accepted').inc()
    client.metrics.notifications.labels(watcher='lego-vintage', result='posted').inc()
    client.metrics.scrape_duration.labels(watcher='lego-vintage', platform='olx').observe(1.5)
    client.metrics.detail_fetches.labels(watcher='lego-vintage', platform='vinted').inc()
    client.metrics.listings_fetched.labels(watcher='lego-vintage', platform='olx').inc(4)
    client.metrics.offers_filtered.labels(watcher='lego-vintage', platform='olx', verdict='rejected').inc()
    client.metrics.observe_queue([('lego-vintage', 'olx', 'needs_triage', 3),
                                  ('lego-vintage', 'vinted', 'pending_review', 2)])
    response = client.get('/metrics')
    assert response.status_code == 200
    body = response.text
    for name in ('watcher_scrapes_total', 'watcher_scrape_duration_seconds',
                 'watcher_scrape_errors_total', 'watcher_listings_fetched_total',
                 'watcher_detail_fetches_total', 'watcher_offers_filtered_total',
                 'watcher_queue_depth', 'watcher_llm_requests_total',
                 'watcher_llm_duration_seconds', 'watcher_llm_tokens_total',
                 'watcher_triage_verdicts_total', 'watcher_review_verdicts_total',
                 'watcher_notifications_total'):
        assert name in body, name
    assert 'watcher_queue_depth{platform="olx",status="needs_triage",watcher="lego-vintage"} 3.0' in body
    assert '# TYPE watcher_scrapes_total counter' in body


def test_history_filters_and_badges(client):
    page = client.get('/?status=approved').text
    assert 'LEGO 1001' in page and 'Old rejected' not in page
    assert 'confidence 0.87' in page and 'vision checked' in page
    assert '&lt;b&gt;x&lt;/b&gt;' in page and '<b>x</b>' not in page
    recent = client.get('/?window=24h').text
    assert 'LEGO 1001' in recent and 'Old rejected' not in recent
    old = client.get('/?window=30d&status=rejected').text
    assert 'Old rejected' in old and 'LEGO 1001' not in old
    assert 'Old rejected' not in client.get('/?window=7d').text
    assert 'Old rejected' in client.get('/').text


def test_detail_shows_thumbnails_events_and_htmx_verdict(client):
    response = client.get('/offers/1')
    assert response.status_code == 200
    text = response.text
    assert 'https://images.vinted.net/a.jpg' in text
    assert 'javascript:alert(1)' not in text
    assert '1001' in text and 'Domain metadata' in text
    assert 'triage-m' in text and 'text-m' in text and 'confidence 0.91' in text
    assert 'hx-post="/offers/1/verdict?verdict=true_positive"' in text
    fragment = client.post('/offers/1/verdict?verdict=true_positive')
    assert fragment.status_code == 200 and 'true_positive' in fragment.text
    assert client.get('/offers/1').text.count('true_positive') >= 1
    assert client.post('/offers/1/verdict?verdict=bogus').status_code == 422
    assert client.post('/offers/999/verdict?verdict=clear').status_code == 404


def test_json_api_and_verdict_persistence(client):
    data = client.get('/api/offers?platform=olx').json()
    assert data['total'] == 1 and data['offers'][0]['listing_id'] == '1'
    assert data['offers'][0]['domain_metadata'] == {'sets': [{'set_num': '1001'}]}
    detail = client.get('/api/offers/1').json()
    assert [e['action'] for e in detail['events']] == ['ingest', 'triage', 'review']
    assert detail['events'][1]['model'] == 'triage-m' and detail['events'][1]['confidence'] == 0.91
    assert detail['events'][2]['metadata'] == {}
    stats = client.get('/api/stats').json()
    assert stats['by_status'] == {'approved': 1, 'rejected': 1}
    assert {'watcher': 'lego-vintage', 'platform': 'olx', 'status': 'approved', 'count': 1} in stats['queue_depths']
    verdict = client.post('/api/offers/1/verdict?verdict=false_positive')
    assert verdict.json() == {'ok': True, 'offer_id': 1, 'operator_verdict': 'false_positive'}
    assert client.get('/api/offers/1').json()['operator_verdict'] == 'false_positive'
    assert client.get('/api/offers/1').json()['events'][-1]['event_type'] == 'operator_verdict'
    assert client.post('/api/offers/1/verdict?verdict=clear').json()['operator_verdict'] is None
    assert client.get('/api/offers/999').status_code == 404
    assert client.get('/openapi.json').status_code == 404


def test_web_stays_responsive_during_active_scrape(tmp_path):
    """While a scrape tick is in flight, /healthz, /metrics and / are < 200ms."""
    from offer_watcher.config import WatcherConfig
    from offer_watcher.listings import ParseResult
    from offer_watcher.repository import Repository
    from offer_watcher.scheduler import run_tick
    from offer_watcher.transports import BlockedError

    url = migrated(tmp_path)
    metrics = Metrics(CollectorRegistry())
    watcher = WatcherConfig.model_validate({
        'id': 'slow', 'enabled': True,
        'platforms': {'olx': {'interval_seconds': 60, 'queries': ['slow query']}},
    })
    started = threading.Event()

    class SlowAdapter:
        platform = 'olx'
        allowed_hosts = frozenset(('olx.pl', 'www.olx.pl'))

        def fetch_search(self, query, page=1, *, now=None):
            started.set()
            time.sleep(1.2)
            return ParseResult(())

    errors = []

    def slow_tick():
        repo = Repository(url)
        try:
            run_tick(repo, watcher, 'olx', now=datetime.now(timezone.utc), adapter=SlowAdapter())
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            repo.engine.dispose()

    thread = threading.Thread(target=slow_tick, daemon=True)
    with TestClient(create_app(url, metrics=metrics)) as client:
        thread.start()
        assert started.wait(2.0)
        latencies = {'/healthz': [], '/metrics': [], '/': []}
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and thread.is_alive():
            for path in latencies:
                begin = time.perf_counter()
                response = client.get(path)
                latencies[path].append(time.perf_counter() - begin)
                assert response.status_code == 200
        thread.join(timeout=3)
        assert not errors
    for path, values in latencies.items():
        assert values, f'no samples for {path}'
        assert max(values) < 0.2, f'{path} blocked: {max(values):.3f}s'
