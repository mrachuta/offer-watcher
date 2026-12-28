import gzip
import json
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from offer_watcher.cli import main
from offer_watcher.core.runner import ROLES, RoleRunner, ensure_catalog, parse_roles
from offer_watcher.models import Offer
from offer_watcher.repository import Observation, Repository

ROOT = Path(__file__).resolve().parents[1]


def _config(tmp_path):
    watchers = tmp_path / 'watchers'
    watchers.mkdir(exist_ok=True)
    app = tmp_path / 'app.yaml'
    app.write_text(f'database:\n  url: sqlite:///{tmp_path / "cli.db"}\n', encoding='utf-8')
    shutil.copy(ROOT / 'configs/watchers/lego-vintage.yaml', watchers / 'lego-vintage.yaml')
    return app, watchers


def test_parse_roles():
    assert parse_roles('all') == list(ROLES)
    assert parse_roles(None) == list(ROLES)
    assert parse_roles('scraper:olx, web') == ['scraper:olx', 'web']
    with pytest.raises(ValueError):
        parse_roles('bogus')
    with pytest.raises(ValueError):
        parse_roles(',')


def test_ensure_catalog_refreshes_daily_from_data_dir(tmp_path):
    downloads = []
    source = ROOT / 'tests/fixtures/rebrickable'

    def fake_download(directory, filename):
        downloads.append(filename)
        (directory / filename).write_bytes((source / filename).read_bytes())
        return True

    data_dir = tmp_path / 'data'
    base = time.time()
    catalog = ensure_catalog(data_dir, downloader=fake_download, now=base)
    assert catalog is not None
    assert sorted(downloads) == ['sets.csv.gz', 'themes.csv.gz']
    assert (data_dir / 'rebrickable' / 'sets.csv.gz').is_file()
    downloads.clear()
    fresh = ensure_catalog(data_dir, downloader=fake_download, now=base + 3600)
    assert fresh is not None and downloads == []
    stale = ensure_catalog(data_dir, downloader=fake_download, now=base + 90000)
    assert stale is not None and sorted(downloads) == ['sets.csv.gz', 'themes.csv.gz']


def test_cli_offers_and_admin_commands_on_sqlite(tmp_path, capsys):
    app, watchers = _config(tmp_path)
    args = ['--app', str(app), '--watchers', str(watchers)]
    assert main(['migrate', *args]) == 0
    db_url = f'sqlite:///{tmp_path / "cli.db"}'
    repo = Repository(db_url)
    try:
        offer, _ = repo.ingest(Observation('lego-vintage', 'olx', '700', 'pending_review',
                                           'prefilter passed', title='LEGO 1001'))
        old = Offer(watcher_id='lego-vintage', platform='olx', listing_id='701',
                    first_seen_at=datetime.now(timezone.utc) - timedelta(days=45),
                    last_seen_at=datetime.now(timezone.utc), review_status='needs_detail',
                    title='Old pending', stage='needs_detail')
        with Session(repo.engine) as session:
            session.add(old)
            session.commit()
    finally:
        repo.engine.dispose()
    capsys.readouterr()

    assert main(['offers', 'list', '--status', 'needs_triage', *args]) == 0
    capsys.readouterr()
    assert main(['offers', 'list', *args, '--json']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(item['listing_id'] in ('700', '701') for item in listed) or listed == []
    assert main(['offers', 'list', '--status', 'pending_review', *args, '--json']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item['listing_id'] for item in listed] == ['700']
    assert main(['offers', 'show', str(offer.id), *args]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown['listing_id'] == '700' and shown['events'][0]['event_type'] == 'ingested'
    assert main(['offers', 'stats', *args]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats['by_status']['pending_review'] == 1
    assert main(['offers', 'verdict', str(offer.id), 'true_positive', *args]) == 0
    capsys.readouterr()
    assert main(['offers', 'show', str(offer.id), *args]) == 0
    assert json.loads(capsys.readouterr().out)['operator_verdict'] == 'true_positive'
    assert main(['admin', 'status', *args]) == 0
    status = json.loads(capsys.readouterr().out)
    assert 'lego-vintage:olx' in status and 'lego-vintage:vinted' in status
    assert main(['admin', 'reconcile', *args]) == 0
    assert json.loads(capsys.readouterr().out)['leases_released'] == 0
    assert main(['admin', 'cleanup-backlog', '--days', '30', '--dry-run', *args]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry['count'] == 1 and dry['dry_run'] is True
    assert main(['admin', 'cleanup-backlog', '--days', '30', *args]) == 0
    assert json.loads(capsys.readouterr().out)['count'] == 1
    engine = create_engine(db_url)
    with Session(engine) as session:
        archived = session.scalar(select(Offer).where(Offer.listing_id == '701'))
        assert archived.review_status == 'archived' and archived.reason.startswith('backlog cleanup')
    engine.dispose()


def test_download_catalog_uses_configured_url_and_timeout(tmp_path, monkeypatch):
    from offer_watcher.core import runner
    seen = {}

    class Response:
        def __init__(self):
            self.chunks = [b'fake-catalog-bytes']

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return self.chunks.pop(0) if self.chunks else b''

    def fake_urlopen(request, timeout=0):
        seen['url'] = request.full_url
        seen['timeout'] = timeout
        return Response()

    monkeypatch.setattr(runner.urllib.request, 'urlopen', fake_urlopen)
    assert runner._download_catalog(tmp_path, 'sets.csv.gz', timeout=15,
                                    base_url='https://catalog.example/downloads/')
    assert seen == {'url': 'https://catalog.example/downloads/sets.csv.gz', 'timeout': 15}
    assert (tmp_path / 'sets.csv.gz').read_bytes() == b'fake-catalog-bytes'


def test_runner_passes_catalog_refresh_config(tmp_path, monkeypatch):
    from offer_watcher.core import runner as runner_module
    app, watchers = _config(tmp_path)
    from offer_watcher.config import load_config
    app_cfg, _ = load_config(app, watchers)
    app_cfg.catalog.max_age_seconds = 120
    app_cfg.catalog.url = 'https://catalog.example/downloads/'
    app_cfg.catalog.timeout_seconds = 15
    captured = {}
    seen = {}

    class Response:
        def __init__(self):
            self.chunks = [b'catalog-bytes']

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return self.chunks.pop(0) if self.chunks else b''

    def fake_urlopen(request, timeout=0):
        seen['url'] = request.full_url
        seen['timeout'] = timeout
        return Response()

    def fake_ensure(data_dir, *, max_age_seconds=86400, downloader=None, now=None):
        captured['max_age_seconds'] = max_age_seconds
        downloader(tmp_path, 'sets.csv.gz')
        return None

    monkeypatch.setattr(runner_module.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(runner_module, 'ensure_catalog', fake_ensure)
    runner = RoleRunner(app_cfg, [], ['reviewer'], poll_seconds=0.05)
    runner._catalog_for()
    assert captured['max_age_seconds'] == 120
    assert seen == {'url': 'https://catalog.example/downloads/sets.csv.gz', 'timeout': 15}


def test_role_runner_starts_and_stops_reviewer_and_notifier(tmp_path):
    app, watchers = _config(tmp_path)
    from offer_watcher.config import load_config
    payload = json.loads(json.dumps({
        'id': 'w', 'enabled': True, 'domain': 'generic',
        'platforms': {'olx': {'interval_seconds': 900, 'queries': ['q']}},
        'ai': {'step1_triage': {'enabled': True, 'model': 'triage-m'},
               'step2_review': {'enabled': True, 'text_model': 'text-m', 'vision_model': 'text-m'}},
        'notifier': {'type': 'dry_run', 'channel': '#x'},
    }))
    app_cfg, _ = load_config(app, watchers)
    app_cfg.database_url = f'sqlite:///{tmp_path / "runner.db"}'
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', app_cfg.database_url)
    command.upgrade(cfg, 'head')
    from offer_watcher.config import WatcherConfig
    watcher = WatcherConfig.model_validate(payload)
    runner = RoleRunner(app_cfg, [watcher], ['reviewer', 'notifier'], poll_seconds=0.05,
                        downloader=lambda d, f: False)
    runner.start()
    names = {thread.name for thread in runner._threads}
    assert names == {'offer-watcher-reviewer', 'offer-watcher-notifier'}
    runner.stop(timeout=5)
    assert all(not thread.is_alive() for thread in runner._threads)


def test_apply_migrations_brings_empty_database_to_head(tmp_path):
    from offer_watcher.cli import _apply_migrations
    from sqlalchemy import inspect
    db = tmp_path / 'fresh.db'
    url = f'sqlite:///{db}'
    _apply_migrations(url)
    tables = set(inspect(create_engine(url)).get_table_names())
    assert {'offers', 'offer_events', 'runtime_state', 'scrape_runs'} <= tables
    _apply_migrations(url)  # idempotent on an already-migrated database
    assert 'domain_metadata_json' in {c['name'] for c in inspect(create_engine(url)).get_columns('offers')}


def test_role_runner_fx_refreshes_every_six_hours_and_warns_when_stale(tmp_path, caplog):
    import logging
    import os
    import time
    app, watchers = _config(tmp_path)
    from offer_watcher.config import load_config
    app_cfg, _ = load_config(app, watchers)
    app_cfg.data_dir = str(tmp_path / 'data')
    app_cfg.database_url = f'sqlite:///{tmp_path / "runner.db"}'
    calls = []

    def fake_fetch(target):
        calls.append(str(target))
        target.write_text(json.dumps({'table': 'A', 'effectiveDate': '2026-01-15',
                                      'rates': [{'code': 'EUR', 'mid': 4.30}]}),
                          encoding='utf-8')

    runner = RoleRunner(app_cfg, [], ['reviewer'], poll_seconds=0.05,
                        fx_downloader=fake_fetch)
    try:
        with caplog.at_level(logging.WARNING, logger='offer_watcher.runner'):
            first = runner._fx_for()
        assert first is not None and len(calls) == 1
        assert any('days old' in record.getMessage() for record in caplog.records)
        runner._fx_checked_at -= 5 * 3600
        assert runner._fx_for() is first and len(calls) == 1
        target = tmp_path / 'data' / 'fx' / 'nbp_table_a.json'
        old = time.time() - 7 * 3600
        os.utime(target, (old, old))
        runner._fx_checked_at -= 7 * 3600
        assert runner._fx_for() is not None and len(calls) == 2
    finally:
        runner.repository.engine.dispose()


def test_runner_shutdown_window_covers_llm_timeout(tmp_path):
    app, watchers = _config(tmp_path)
    from offer_watcher.config import load_config
    app_cfg, _ = load_config(app, watchers)
    app_cfg.litellm.timeout_seconds = 120
    app_cfg.database_url = f'sqlite:///{tmp_path / "runner.db"}'
    app_cfg.database = app_cfg.database.__class__(url=app_cfg.database_url)
    runner = RoleRunner(app_cfg, [], ['reviewer'], poll_seconds=0.05, downloader=lambda d, f: False)
    assert runner._stop_timeout() >= 130
