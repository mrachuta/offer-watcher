import sqlite3
from datetime import datetime, timezone

from alembic import command
from alembic.config import Config
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from offer_watcher.models import Offer, OfferEvent
from offer_watcher.repository import Observation, Repository
from offer_watcher.state import RuntimeStore

ROOT = __import__('pathlib').Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)


def test_legacy_sqlite_without_returning_support(tmp_path, monkeypatch):
    """SQLite < 3.35 has no RETURNING; every workflow must fall back cleanly."""
    db = tmp_path / 'old-sqlite.db'
    url = f'sqlite:///{db}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    repo = Repository(url)
    statements = []

    @event.listens_for(repo.engine, 'before_cursor_execute')
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    monkeypatch.setattr(sqlite3, 'sqlite_version_info', (3, 31, 0))
    try:
        offer, created = repo.ingest(Observation('w1', 'vinted', '1', 'needs_detail', 'detail needed'))
        assert created is True
        duplicate, created_again = repo.ingest(Observation('w1', 'vinted', '1', 'needs_detail', 'detail needed'))
        assert created_again is False and duplicate.id == offer.id
        claims = repo.claim('needs_detail', 'worker', 5, 60, watcher_id='w1')
        assert len(claims) == 1
        repo.release_claim(claims[0], 'retry later', retry_after_seconds=0)
        claims = repo.claim('needs_detail', 'worker', 5, 60, watcher_id='w1')
        record = repo.complete(claims[0], 'pending_review', 'prefilter passed')
        assert record.review_status == 'pending_review'
        claims = repo.claim('pending_review', 'reviewer', 5, 60, watcher_id='w1')
        repo.complete(claims[0], 'approved', 'accepted', model='m', confidence=0.9)
        assert repo.set_operator_verdict(offer.id, 'true_positive') is True
        assert repo.set_operator_verdict(999999, 'true_positive') is False
        assert repo.mark_delivery_inflight(offer.id) is True
        assert repo.complete_delivery(offer.id, '1.2') is True
        assert repo.complete_delivery(offer.id, '1.2') is False
        store = RuntimeStore(repo)
        run_id = store.record_run('w1', 'vinted', NOW, NOW, 'ok', {'parsed': 1})
        assert isinstance(run_id, int) and run_id > 0
        store.finish_tick('w1', 'vinted', NOW, NOW, 'ok', {'parsed': 1},
                          NOW.replace(second=30))
        assert all('RETURNING' not in sql.upper() for sql in statements), [
            sql for sql in statements if 'RETURNING' in sql.upper()]
        with Session(repo.engine) as session:
            events = session.scalars(select(OfferEvent).where(OfferEvent.offer_id == offer.id)).all()
        assert events and events[-1].event_type == 'delivered'
    finally:
        repo.engine.dispose()


def test_legacy_import_without_returning_support(tmp_path, monkeypatch):
    from offer_watcher.legacy import import_legacy_sqlite
    destination = tmp_path / 'new.db'
    url = f'sqlite:///{destination}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    source = tmp_path / 'old.db'
    with sqlite3.connect(source) as db:
        db.execute('''CREATE TABLE offers (id INTEGER, marketplace TEXT, listing_id TEXT,
            url TEXT, title TEXT, description TEXT, price_raw TEXT, currency TEXT,
            price_pln REAL, first_seen_at REAL, updated_at REAL, status TEXT,
            stage TEXT, reason TEXT, slack_ts TEXT)''')
        for i, status in enumerate(['posted', 'rejected']):
            db.execute('INSERT INTO offers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (i, 'olx', str(i), 'https://www.olx.pl/d/oferta/x-1.html', 'title', 'desc',
                        '12,00', 'PLN', 12.0, 1700000000, 1700000100, status, 'stage', 'reason', None))
    monkeypatch.setattr(sqlite3, 'sqlite_version_info', (3, 31, 0))
    assert import_legacy_sqlite(source, url, 'lego-vintage') == 2
    assert import_legacy_sqlite(source, url, 'lego-vintage') == 0
    engine = __import__('sqlalchemy').create_engine(url)
    with Session(engine) as session:
        assert session.query(Offer).count() == 2
        assert session.query(OfferEvent).filter(OfferEvent.event_type == 'legacy_snapshot').count() == 2
    engine.dispose()
