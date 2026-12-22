import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from offer_watcher.models import Offer, OfferEvent
from offer_watcher.legacy import import_legacy_sqlite

ROOT = Path(__file__).resolve().parents[1]


def migrate(path):
    url = f'sqlite:///{path}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    return url


def source(path):
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE offers (id INTEGER, marketplace TEXT, listing_id TEXT,
            url TEXT, title TEXT, description TEXT, price_raw TEXT, currency TEXT,
            price_pln REAL, first_seen_at REAL, updated_at REAL, status TEXT,
            stage TEXT, reason TEXT, slack_ts TEXT)''')
        for i, status in enumerate(['posted', 'rejected', 'error', 'pending', 'future']):
            db.execute('INSERT INTO offers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (i, 'olx', str(i), 'https://example.test', 'title', 'description',
                        ['12.50', '', 'bad', '13,25', '1 234,50'][i], 'PLN', None,
                        1700000000, 1700000100, status, 'stage', 'reason', None))


def test_import_idempotent_and_safe(tmp_path):
    src, dst = tmp_path / 'old.db', tmp_path / 'new.db'
    source(src)
    before = src.read_bytes()
    url = migrate(dst)
    engine = create_engine(url)
    with Session(engine) as session:
        session.add(Offer(watcher_id='lego-vintage', platform='olx', listing_id='0',
                          first_seen_at=datetime.now(timezone.utc), last_seen_at=datetime.now(timezone.utc),
                          review_status='approved', delivery_status='posted', title='existing'))
        session.commit()
    assert import_legacy_sqlite(src, url) == 4
    assert import_legacy_sqlite(src, url) == 0
    assert src.read_bytes() == before
    with Session(engine) as session:
        offers = {o.listing_id: o for o in session.scalars(select(Offer))}
        events = list(session.scalars(select(OfferEvent)))
        assert len(offers) == 5 and len(events) == 4
        assert offers['0'].title == 'existing'
        assert [offers[str(i)].review_status for i in range(1, 5)] == ['rejected', 'archived', 'archived', 'archived']
        assert all(o.delivery_status != 'pending' for o in offers.values())
        assert all(e.event_type == 'legacy_snapshot' and e.model is None and e.stage == 'stage' and e.reason == 'reason' for e in events)
        assert {json.loads(e.details)['legacy_status'] for e in events} == {'rejected', 'error', 'pending', 'future'}
        assert all(e.occurred_at.timestamp() == 1700000100 for e in events)
        assert offers['1'].original_price is None and offers['2'].original_price is None


def test_bad_source_and_same_file(tmp_path):
    dst = tmp_path / 'db.sqlite'
    url = migrate(dst)
    with pytest.raises(ValueError):
        import_legacy_sqlite(tmp_path / 'missing', url)
    assert not (tmp_path / 'missing').exists()
    alias = tmp_path / 'alias'
    alias.symlink_to(dst)
    with pytest.raises(ValueError):
        import_legacy_sqlite(alias, url)
    bad = tmp_path / 'bad'
    sqlite3.connect(bad).close()
    with pytest.raises(ValueError, match='schema'):
        import_legacy_sqlite(bad, url)


def test_cli_import_and_history(tmp_path, monkeypatch, capsys):
    from offer_watcher.cli import main
    from offer_watcher.web import create_app
    from fastapi.testclient import TestClient
    import sys

    src, dst = tmp_path / 'old.db', tmp_path / 'new.db'
    source(src)
    url = migrate(dst)
    app_config = tmp_path / 'app.yaml'
    app_config.write_text(f'database_url: "{url}"\n')
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.setattr(sys, 'argv', ['watcher', 'import-legacy-sqlite', str(src), '--app', str(app_config), '--watchers', str(tmp_path / 'watchers'), '--watcher-id', 'custom'])
    assert main() == 0
    assert 'Imported 5' in capsys.readouterr().out
    assert main() == 0
    assert 'Imported 0' in capsys.readouterr().out
    with Session(create_engine(url)) as session:
        offers = {o.listing_id: o for o in session.scalars(select(Offer))}
        assert offers['0'].review_status == 'approved' and offers['0'].delivery_status == 'posted'
        assert float(offers['0'].original_price) == 12.5
        assert float(offers['3'].original_price) == 13.25
        assert offers['4'].original_price is None
        assert all(o.watcher_id == 'custom' for o in offers.values())
    client = TestClient(create_app(url))
    assert 'title' in client.get('/').text
    assert 'legacy_snapshot' in client.get('/offers/1').text


def test_invalid_row_rolls_back(tmp_path):
    src, dst = tmp_path / 'old.db', tmp_path / 'new.db'
    source(src)
    with sqlite3.connect(src) as db:
        db.execute("UPDATE offers SET updated_at='invalid' WHERE id=4")
    url = migrate(dst)
    with pytest.raises(ValueError, match='Invalid legacy offer'):
        import_legacy_sqlite(src, url, batch_size=2)
    with Session(create_engine(url)) as session:
        assert list(session.scalars(select(Offer))) == []
        assert list(session.scalars(select(OfferEvent))) == []
