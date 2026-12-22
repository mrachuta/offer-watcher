import sqlite3
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import offer_watcher.offline as offline
from offer_watcher.ingestion import VINTED_DETAIL_REASON
from offer_watcher.models import Offer, OfferEvent
from offer_watcher.offline import ingest_vinted_saved_html
from offer_watcher.repository import Repository
from offer_watcher.vinted import VintedInterstitialError, VintedMalformedError

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures'
CATALOG = FIXTURES / 'vinted_catalog_synthetic.html'
INTERSTITIAL = FIXTURES / 'vinted_interstitial_synthetic.html'
VALID_IDS = {'111', '222', '333', '444', '555', '556'}


def migrate(path):
    url = f'sqlite:///{path}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    return url


def snapshot(db):
    engine = create_engine(f'sqlite:///{db}')
    try:
        with Session(engine) as session:
            offers = {row.listing_id: row for row in session.scalars(select(Offer))}
            events = list(session.scalars(select(OfferEvent).order_by(OfferEvent.id)))
        return offers, events
    finally:
        engine.dispose()


def test_vinted_cards_persist_needs_detail_and_are_claimable(tmp_path):
    db = tmp_path / 'scratch.db'
    url = migrate(db)
    parsed, summary = ingest_vinted_saved_html(CATALOG, db, 'lego-vintage')

    assert [item.listing_id for item in parsed.listings] == [
        '111', '222', '333', '444', '555', '556',
    ]
    assert (parsed.skipped_invalid_id, parsed.skipped_invalid_link,
            parsed.skipped_malformed) == (2, 3, 0)
    assert (summary.parsed, summary.queued, summary.duplicates) == (6, 6, 0)
    assert all(item.posted_at is None and item.refreshed_at is None
               for item in parsed.listings)

    offers, events = snapshot(db)
    assert set(offers) == VALID_IDS
    assert len(events) == 6
    for offer in offers.values():
        assert offer.review_status == 'needs_detail'
        assert offer.reason == VINTED_DETAIL_REASON == 'detail must verify price and freshness'
        assert offer.delivery_status == 'pending'
        assert offer.description is None
        assert offer.original_price is None
        assert offer.original_currency is None
        assert offer.price_pln is None
        assert offer.lease_owner is None and offer.lease_token is None
        assert offer.lease_expires_at is None
        assert offer.first_seen_at.tzinfo is not None
    assert offers['111'].title == 'LEGO Synthetic Castle 1001'
    assert offers['111'].listing_url == 'https://www.vinted.pl/items/111'
    assert offers['333'].listing_url == 'https://www.vinted.pl/items/333'
    assert all(event.event_type == 'ingested' and event.reason == VINTED_DETAIL_REASON
               for event in events)

    repository = Repository(url)
    try:
        claims = repository.claim('needs_detail', 'detail-worker', 10, 60)
    finally:
        repository.engine.dispose()
    assert len(claims) == 6 and len({claim.offer_id for claim in claims}) == 6
    assert all(claim.stage == 'needs_detail' and claim.owner == 'detail-worker'
               and claim.expires_at.tzinfo is not None for claim in claims)
    claimed, _ = snapshot(db)
    assert all(offer.lease_owner == 'detail-worker' and offer.lease_token
               and offer.lease_expires_at is not None for offer in claimed.values())


def test_vinted_above_cap_non_pln_and_unknown_display_prices_are_still_queued(tmp_path):
    db = tmp_path / 'scratch.db'
    migrate(db)
    ingest_vinted_saved_html(CATALOG, db, 'lego-vintage')

    offers, _ = snapshot(db)
    # 333 is above the 60 PLN OLX cap, 444 is EUR, 555 is DKK, 556 has unknown text.
    for listing_id in ('333', '444', '555', '556'):
        offer = offers[listing_id]
        assert offer.review_status == 'needs_detail'
        assert offer.reason == VINTED_DETAIL_REASON
        assert offer.original_price is None
        assert offer.original_currency is None
        assert offer.price_pln is None
    assert all(offer.review_status != 'rejected' and offer.review_status != 'approved'
               for offer in offers.values())


def test_vinted_replay_dedupes_without_new_events_or_changed_reason(tmp_path):
    db = tmp_path / 'scratch.db'
    migrate(db)
    ingest_vinted_saved_html(CATALOG, db, 'lego-vintage')

    parsed, summary = ingest_vinted_saved_html(CATALOG, db, 'lego-vintage')
    assert len(parsed.listings) == 6
    assert (summary.parsed, summary.queued, summary.duplicates) == (6, 0, 6)
    offers, events = snapshot(db)
    assert set(offers) == VALID_IDS and len(events) == 6
    assert all(offer.review_status == 'needs_detail'
               and offer.reason == VINTED_DETAIL_REASON for offer in offers.values())


def test_vinted_interstitial_and_malformed_leave_no_records(tmp_path):
    db = tmp_path / 'scratch.db'
    migrate(db)
    with pytest.raises(VintedInterstitialError, match='session-refresh'):
        ingest_vinted_saved_html(INTERSTITIAL, db, 'lego-vintage')
    offers, events = snapshot(db)
    assert offers == {} and events == []

    bad = tmp_path / 'bad.html'
    bad.write_text('<html><body>no product cards</body></html>', encoding='utf-8')
    with pytest.raises(VintedMalformedError):
        ingest_vinted_saved_html(bad, db, 'lego-vintage')
    offers, events = snapshot(db)
    assert offers == {} and events == []


def run_cli(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, 'argv', ['watcher', *argv])
    from offer_watcher.cli import main
    code = main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_vinted_ingest_replay_and_interstitial_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / 'scratch.db'
    migrate(db)
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-vinted-html', str(CATALOG), '--db', str(db),
        '--watcher-id', 'custom',
    ])
    assert code == 0 and err == ''
    assert 'Parsed 6 listing(s); skipped 5 (invalid id: 2, invalid link: 3, malformed: 0).' in out
    assert 'Queued 6 needs_detail; duplicates: 0.' in out

    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-vinted-html', str(CATALOG), '--db', f'sqlite:///{db}',
        '--watcher-id', 'custom',
    ])
    assert code == 0 and err == ''
    assert 'Queued 0 needs_detail; duplicates: 6.' in out

    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-vinted-html', str(INTERSTITIAL), '--db', str(db),
        '--watcher-id', 'custom',
    ])
    assert code == 1 and 'Offline ingestion failed' in err
    offers, events = snapshot(db)
    assert len(offers) == 6 and len(events) == 6


def test_cli_vinted_refuses_default_database_and_requires_explicit_db(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    project = tmp_path / 'project'
    project.mkdir()
    default = project / 'offer-watcher.db'
    default.write_bytes(b'user default data')
    monkeypatch.setattr(offline, 'ROOT', project)
    monkeypatch.chdir(project)
    before = default.stat()

    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-vinted-html', str(CATALOG), '--db', str(default),
    ])
    assert code == 1 and 'Refusing default' in err
    after = default.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert default.read_bytes() == b'user default data'

    monkeypatch.setattr(sys, 'argv', ['watcher', 'ingest-vinted-html', str(CATALOG)])
    from offer_watcher.cli import main
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2

    empty = tmp_path / 'empty.db'
    sqlite3.connect(empty).close()
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-vinted-html', str(CATALOG), '--db', str(empty),
    ])
    assert code == 1 and 'migrated' in err
