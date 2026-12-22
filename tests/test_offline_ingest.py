import sqlite3
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import offer_watcher.offline as offline
from offer_watcher.models import Offer, OfferEvent
from offer_watcher.offline import ingest_olx_saved_html, resolve_local_sqlite

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests' / 'fixtures' / 'olx_saved.html'
NOW = '2026-01-15T11:00:00Z'

REASONS = {
    '104': 'swap-only offer',
    '105': 'above asking-price cap',
    '106': 'invalid asking price',
    '107': 'no verified PLN asking price',
    '108': 'invalid original posting timestamp',
    '109': 'invalid original posting timestamp',
    '110': 'outside posting window; refresh timestamp missing or invalid',
    '111': 'outside posting window; refresh timestamp missing or invalid',
    '112': 'outside posting and refresh window',
}


def migrate(path):
    url = f'sqlite:///{path}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    return url


def test_fixture_ingests_to_sqlite_and_replays_without_duplicates(tmp_path):
    db = tmp_path / 'scratch.db'
    migrate(db)
    parsed, summary = ingest_olx_saved_html(FIXTURE, db, 'lego-vintage', NOW)
    assert parsed.skipped_invalid_id == 1 and parsed.skipped_invalid_link == 1
    assert parsed.skipped_malformed == 1
    assert (summary.parsed, summary.queued, summary.rejected, summary.duplicates) == (12, 3, 9, 0)

    engine = create_engine(f'sqlite:///{db}')
    with Session(engine) as session:
        offers = {row.listing_id: row for row in session.scalars(select(Offer))}
        events = list(session.scalars(select(OfferEvent)))
        assert set(offers) == {str(i) for i in range(101, 113)}
        assert len(events) == 12
        assert all(e.event_type == 'ingested' and e.stage == 'prefilter' for e in events)
        assert all(e.reason for e in events)
        assert all(o.delivery_status == 'pending' and o.stage == 'prefilter' for o in offers.values())
        assert all(o.lease_owner is None and o.lease_token is None and o.lease_expires_at is None
                   for o in offers.values())
        assert not any(o.review_status == 'approved' for o in offers.values())
        for listing_id in ('101', '102', '103'):
            offer = offers[listing_id]
            assert offer.review_status == 'pending_review' and offer.reason == 'prefilter passed'
            assert offer.original_currency == 'PLN'
        assert float(offers['101'].price_pln) == 60.0
        assert float(offers['102'].price_pln) == 12.5
        assert float(offers['103'].price_pln) == 0.0
        for listing_id, reason in REASONS.items():
            assert offers[listing_id].review_status == 'rejected'
            assert offers[listing_id].reason == reason
            assert offers[listing_id].price_pln is None
        assert offers['101'].title == 'Posted within window'
        assert offers['101'].description and 'SECRET-DESC' in offers['101'].description
        assert offers['102'].description is None
        assert offers['101'].listing_url == 'https://www.olx.pl/d/oferta/101.html'
        assert offers['102'].title == 'Refreshed listing'
        assert offers['101'].first_seen_at.tzinfo is not None
        with sqlite3.connect(db) as raw:
            dumped = repr(list(raw.execute('SELECT * FROM offers')))
            dumped += repr(list(raw.execute('SELECT * FROM offer_events')))
        for secret in ('SECRET CONTACT', 'SECRET USER', 'SECRET-PHONE', 'SECRET-EMAIL',
                       'secret@example.test', '600 111 222', '600 333 444'):
            assert secret not in dumped

    parsed_again, summary_again = ingest_olx_saved_html(FIXTURE, db, 'lego-vintage', NOW)
    assert len(parsed_again.listings) == 12
    assert (summary_again.queued, summary_again.rejected, summary_again.duplicates) == (0, 0, 12)
    with Session(create_engine(f'sqlite:///{db}')) as session:
        assert session.query(Offer).count() == 12
        assert session.query(OfferEvent).count() == 12
        replay = {row.listing_id: row for row in session.scalars(select(Offer))}
        assert replay['104'].review_status == 'rejected' and replay['104'].reason == 'swap-only offer'
        assert replay['101'].review_status == 'pending_review'
    engine.dispose()


def test_explicit_database_rejects_memory_non_sqlite_missing_and_aliases(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match='in-memory'):
        resolve_local_sqlite(':memory:')
    with pytest.raises(ValueError, match='Only a local SQLite'):
        resolve_local_sqlite('postgresql://user:***@localhost/db')
    with pytest.raises(ValueError, match='Only a local SQLite'):
        resolve_local_sqlite('sqlite+pysqlite:///x.db')
    with pytest.raises(ValueError, match='existing migrated'):
        resolve_local_sqlite(tmp_path / 'missing.db')
    assert not (tmp_path / 'missing.db').exists()

    project = tmp_path / 'project'
    project.mkdir()
    default = project / 'offer-watcher.db'
    default.write_bytes(b'user default data')
    alias = tmp_path / 'alias.db'
    alias.symlink_to(default)
    hardlink = tmp_path / 'hardlink.db'
    hardlink.hardlink_to(default)
    monkeypatch.setattr(offline, 'ROOT', project)
    monkeypatch.chdir(project)
    for target in (default, f'sqlite:///{default}', project / 'sub' / '..' / 'offer-watcher.db',
                   'offer-watcher.db'):
        with pytest.raises(ValueError, match='Refusing default'):
            resolve_local_sqlite(target)
    with pytest.raises(ValueError, match='symlink alias'):
        resolve_local_sqlite(alias)
    with pytest.raises(ValueError, match='alias of default'):
        resolve_local_sqlite(hardlink)
    assert default.read_bytes() == b'user default data'


def test_ingest_rejects_unmigrated_sqlite(tmp_path):
    unmigrated = tmp_path / 'empty.db'
    sqlite3.connect(unmigrated).close()
    with pytest.raises(ValueError, match='migrated'):
        ingest_olx_saved_html(FIXTURE, unmigrated, 'w', NOW)


def run_cli(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, 'argv', ['watcher', *argv])
    from offer_watcher.cli import main
    code = main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_offline_ingest_replay_and_time_override(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / 'scratch.db'
    migrate(db)
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(FIXTURE), '--database', str(db),
        '--watcher-id', 'custom', '--now', NOW,
    ])
    assert code == 0 and err == ''
    assert 'Parsed 12 listing(s); skipped 3 (invalid id: 1, invalid link: 1, malformed: 1).' in out
    assert 'Queued 3 pending_review; recorded 9 rejection(s); duplicates: 0.' in out

    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(FIXTURE), '--database', f'sqlite:///{db}',
        '--watcher-id', 'custom', '--now', NOW,
    ])
    assert code == 0 and err == ''
    assert 'Queued 0 pending_review; recorded 0 rejection(s); duplicates: 12.' in out

    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(FIXTURE), '--database', str(db),
        '--now', '2026-01-15T12:00:00',
    ])
    assert code == 1 and 'timezone-aware' in err
    with Session(create_engine(f'sqlite:///{db}')) as session:
        assert session.query(Offer).count() == 12
        assert session.query(OfferEvent).count() == 12


def test_cli_refuses_default_database_and_requires_database_argument(tmp_path, monkeypatch, capsys):
    db = tmp_path / 'scratch.db'
    migrate(db)
    project = tmp_path / 'project'
    project.mkdir()
    default = project / 'offer-watcher.db'
    default.write_bytes(b'user default data')
    alias = tmp_path / 'default-alias.db'
    alias.symlink_to(default)
    hardlink = tmp_path / 'default-hardlink.db'
    hardlink.hardlink_to(default)
    monkeypatch.setattr(offline, 'ROOT', project)
    monkeypatch.chdir(project)
    before = default.stat()
    targets = [
        str(default), f'sqlite:///{default}',
        str(project / 'sub' / '..' / 'offer-watcher.db'), 'offer-watcher.db',
    ]
    for target in targets:
        code, out, err = run_cli(monkeypatch, capsys, [
            'ingest-olx-html', str(FIXTURE), '--database', target, '--now', NOW,
        ])
        assert code == 1 and 'Refusing default' in err
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(FIXTURE), '--database', str(alias), '--now', NOW,
    ])
    assert code == 1 and 'symlink alias' in err
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(FIXTURE), '--database', str(hardlink), '--now', NOW,
    ])
    assert code == 1 and 'alias of default' in err
    after = default.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert default.read_bytes() == b'user default data'

    monkeypatch.setattr(sys, 'argv', ['watcher', 'ingest-olx-html', str(FIXTURE), '--now', NOW])
    from offer_watcher.cli import main
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


def test_cli_bad_html_and_bad_database_leave_scratch_empty(tmp_path, monkeypatch, capsys):
    db = tmp_path / 'scratch.db'
    migrate(db)
    bad_html = tmp_path / 'bad.html'
    bad_html.write_text('<html><body>no state</body></html>', encoding='utf-8')
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(bad_html), '--database', str(db), '--now', NOW,
    ])
    assert code == 1 and 'missing prerendered state' in err

    missing = tmp_path / 'missing.db'
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(FIXTURE), '--database', str(missing), '--now', NOW,
    ])
    assert code == 1 and 'existing migrated' in err
    assert not missing.exists()

    empty = tmp_path / 'empty.db'
    sqlite3.connect(empty).close()
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(FIXTURE), '--database', str(empty), '--now', NOW,
    ])
    assert code == 1 and 'migrated' in err

    with Session(create_engine(f'sqlite:///{db}')) as session:
        assert session.query(Offer).count() == 0
        assert session.query(OfferEvent).count() == 0
