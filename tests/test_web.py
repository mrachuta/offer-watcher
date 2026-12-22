from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from offer_watcher.models import Offer, OfferEvent
from offer_watcher.web import create_app

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture
def client(tmp_path):
    url = f"sqlite:///{tmp_path / 'history.db'}"
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, '0001_initial')
    command.upgrade(cfg, 'head')
    engine = create_engine(url)
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    with Session(engine) as s:
        a = Offer(watcher_id='lego', platform='olx', listing_id='1', first_seen_at=now, last_seen_at=now, review_status='approved', title='<script>alert(1)</script>', listing_url='javascript:alert(1)', stage='ai', reason='Final reason')
        b = Offer(watcher_id='books', platform='vinted', listing_id='2', first_seen_at=now, last_seen_at=now, review_status='rejected', title='Book', stage='rules')
        c = Offer(watcher_id='lego', platform='olx', listing_id='3', first_seen_at=now, last_seen_at=now, review_status='pending', title='Unprocessed')
        s.add_all([a,b,c]); s.flush()
        s.add_all([OfferEvent(offer_id=a.id, event_type='review', occurred_at=now + timedelta(seconds=1), stage='ai', reason='Second reason', model='model-b', details='SECRET RAW'), OfferEvent(offer_id=a.id, event_type='review', occurred_at=now, stage='rules', reason='First reason', model='model-a')])
        s.commit()
    with TestClient(create_app(url)) as c:
        yield c
    engine.dispose()

def test_history_and_safety(client):
    r = client.get('/')
    assert r.status_code == 200
    assert 'Book' in r.text and 'Unprocessed' not in r.text
    assert '&lt;script&gt;' in r.text and '<script>' not in r.text
    r = client.get('/offers/1')
    assert r.status_code == 200 and 'Final reason' in r.text
    assert r.text.index('First reason') < r.text.index('Second reason')
    assert 'model-a' in r.text and 'model-b' in r.text
    assert 'SECRET RAW' not in r.text and 'javascript:' not in r.text
    assert client.get('/offers/999').status_code == 404
    assert client.post('/offers/1').status_code in (404, 405)
    assert client.post('/').status_code in (404, 405)
    assert client.get('/metrics').status_code == 200
    assert 'watcher_scrapes_total' in client.get('/metrics').text

def test_filters(client):
    for query in ('watcher=lego', 'platform=olx', 'status=approved', 'stage=ai', 'q=script', 'date_from=2026-01-02&date_to=2026-01-02'):
        text = client.get('/?' + query).text
        assert '&lt;script&gt;' in text
        if not query.startswith('date_'):
            assert 'Book' not in text
    assert 'Unprocessed' in client.get('/?status=pending').text
    assert 'Book' not in client.get('/?date_from=2026-01-03').text
    assert client.get('/?page=0').status_code == 422


def test_pagination_and_safe_links(client):
    from offer_watcher.web import safe_url
    assert safe_url('https://example.com/item') == 'https://example.com/item'
    for value in ('javascript:alert(1)', '//example.com', 'https://user:pass@example.com', 'https://example.com\\@evil.com', 'https://example.com\n.evil.com'):
        assert safe_url(value) is None
    assert client.get('/?page=2').status_code == 200
    assert 'No offers match' in client.get('/?page=2').text
    assert client.get('/openapi.json').status_code == 404


def test_cli_migrate_uses_database_url(tmp_path, monkeypatch):
    from offer_watcher.cli import main
    from sqlalchemy import inspect
    db = tmp_path / 'cli.db'
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{db}')
    monkeypatch.setattr('sys.argv', ['watcher', 'migrate', '--app', str(ROOT / 'configs/app.yaml'), '--watchers', str(ROOT / 'configs/watchers')])
    assert main() == 0
    assert 'title' in {c['name'] for c in inspect(create_engine(f'sqlite:///{db}')).get_columns('offers')}
