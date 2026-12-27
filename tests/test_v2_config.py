from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import inspect

from offer_watcher.config import ConfigError, load_config

ROOT = Path(__file__).resolve().parents[1]
WATCHER = (ROOT / 'configs/watchers/lego-vintage.yaml').read_text(encoding='utf-8')


def _app(tmp_path, extra=''):
    path = tmp_path / 'app.yaml'
    path.write_text(
        'database:\n  url: sqlite:///./data/watcher.sqlite3\n'
        'litellm:\n  base_url: https://litellm.example.test/v1\n  timeout_seconds: 30\n'
        'web:\n  host: 127.0.0.1\n  port: 8111\n'
        'fx:\n  max_age_days: 3\ndata_dir: /tmp/watcher-data\n' + extra, encoding='utf-8')
    return path


def test_app_schema_defaults_and_env_override(tmp_path, monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    app, watchers = load_config(_app(tmp_path), ROOT / 'configs/watchers')
    assert app.database.url == 'sqlite:///./data/watcher.sqlite3'
    assert app.database_url == app.database.url
    assert app.litellm.base_url.startswith('https://')
    assert app.web.port == 8111 and app.data_dir == '/tmp/watcher-data'
    assert watchers[0].ai.step1_triage.max_images_per_request == 8
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///override.db')
    app, _ = load_config(_app(tmp_path), ROOT / 'configs/watchers')
    assert app.database_url == 'sqlite:///override.db'


def test_invalid_yaml_fails_fast(tmp_path):
    watchers = tmp_path / 'watchers'
    watchers.mkdir()
    # missing required field: platform without interval_seconds
    (watchers / 'a.yaml').write_text('id: a\nplatforms:\n  olx:\n    queries: [x]\n', encoding='utf-8')
    with pytest.raises(ValidationError):
        load_config(_app(tmp_path), watchers)
    (watchers / 'a.yaml').write_text(WATCHER.replace('max_price_pln: 60', 'max_price_pln: -5'), encoding='utf-8')
    with pytest.raises(ValidationError):
        load_config(_app(tmp_path), watchers)
    (watchers / 'a.yaml').write_text(
        WATCHER.replace('min_year: 1994', 'min_year: 2010').replace('max_year: 2002', 'max_year: 1990'),
        encoding='utf-8')
    with pytest.raises(ValidationError, match='min_year/max_year'):
        load_config(_app(tmp_path), watchers)
    (watchers / 'a.yaml').write_text(
        WATCHER.replace('excluded_themes: [Technic, DUPLO, "Alpha Team", "Jack Stone"]',
                        'excluded_theme: [Typo]'),
        encoding='utf-8')
    with pytest.raises(ValidationError):
        load_config(_app(tmp_path), watchers)
    (watchers / 'a.yaml').write_text(
        WATCHER.replace('excluded_themes: [Technic, DUPLO, "Alpha Team", "Jack Stone"]',
                        'excluded_themes: Alpha Team'),
        encoding='utf-8')
    with pytest.raises(ValidationError):
        load_config(_app(tmp_path), watchers)
    (watchers / 'a.yaml').write_text(
        WATCHER.replace('currency: PLN', 'currency: USD'),
        encoding='utf-8')
    with pytest.raises(ValidationError):
        load_config(_app(tmp_path), watchers)
    (watchers / 'a.yaml').write_text(
        WATCHER.replace('  olx:\n    query:', '  olx:\n    max_detail_fetches: 1\n    query:'),
        encoding='utf-8')
    with pytest.raises(ValidationError):
        load_config(_app(tmp_path), watchers)


def test_lego_policy_params_are_loaded_from_watcher_yaml(tmp_path):
    app, watchers = load_config(_app(tmp_path), ROOT / 'configs/watchers')
    params = watchers[0].lego_params()
    assert params.min_year == 1994 and params.max_year == 2002
    assert params.excluded_themes == ['Technic', 'DUPLO', 'Alpha Team', 'Jack Stone']
    assert params.apparel_brands and params.suspicious_title_tokens
    assert app.catalog.url.startswith('https://cdn.rebrickable.com/')
    assert app.catalog.max_age_seconds == 86400 and app.fx.max_age_days == 3


def test_legacy_watcher_keys_still_validate_for_compatibility(tmp_path):
    watchers = tmp_path / 'watchers'
    watchers.mkdir()
    legacy = (WATCHER
              .replace('max_age_hours: 2\n', 'max_age_hours: 2\ntier2_max_age_hours: 24\nrepost_dedupe: true\n')
              .replace('rules:\n', 'rules:\n  keywords: [lego, klocki]\n  include: [lego]\n  exclude: []\n')
              .replace('  params:\n', '  params:\n    region: pan_eu\n')
              .replace('    request_timeout_seconds: 30\n  vinted:', '    request_timeout_seconds: 30\n    price_buffer_pln: 0\n  vinted:'))
    (watchers / 'a.yaml').write_text(legacy, encoding='utf-8')
    _, loaded = load_config(_app(tmp_path), watchers)
    watcher = loaded[0]
    assert watcher.tier2_max_age_hours == 24 and watcher.repost_dedupe is True
    assert watcher.rules.keywords == ['lego', 'klocki']
    assert watcher.platforms['olx'].price_buffer_pln == 0
    assert watcher.lego_params().region == 'pan_eu'


def test_legacy_ai_and_slack_shapes_map_to_v2(tmp_path):
    watchers = tmp_path / 'watchers'
    watchers.mkdir()
    legacy = (
        'id: legacy\nplatforms:\n  olx:\n    interval_seconds: 60\n    queries: [x]\n'
        'rules: {}\n'
        'ai:\n  step1: {enabled: true, model: m1, prompt: p1}\n'
        '  step2: {enabled: true, model: m2, prompt: p2}\n'
        'slack:\n  channel: "#c"\n')
    (watchers / 'legacy.yaml').write_text(legacy, encoding='utf-8')
    _, loaded = load_config(_app(tmp_path), watchers)
    watcher = loaded[0]
    assert watcher.ai.step1_triage.enabled and watcher.ai.step1_triage.model == 'm1'
    assert watcher.ai.step2_review.text_model == 'm2' and watcher.ai.step2_review.vision_model == 'm2'
    assert watcher.notifier.type == 'slack' and watcher.notifier.channel == '#c'
    assert watcher.price_cap() == 60
    assert watcher.domain == 'lego_vintage'


def test_default_sqlite_wal_database_initializes(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from offer_watcher.models import Offer
    from offer_watcher.repository import Observation, Repository
    monkeypatch.delenv('DATABASE_URL', raising=False)
    db = tmp_path / 'watcher.sqlite3'
    app_file = tmp_path / 'app.yaml'
    app_file.write_text(f'database:\n  url: sqlite:///{db}\n', encoding='utf-8')
    app, _ = load_config(app_file, tmp_path / 'none')
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', app.database_url)
    command.upgrade(cfg, 'head')
    tables = set(inspect(create_engine_for(app.database_url)).get_table_names())
    assert {'offers', 'offer_events', 'runtime_state', 'scrape_runs'} <= tables
    columns = {col['name'] for col in inspect(create_engine_for(app.database_url)).get_columns('offers')}
    assert {'domain_metadata_json', 'confidence', 'vision_checked', 'operator_verdict',
            'slack_ts', 'processing_at'} <= columns
    event_columns = {col['name'] for col in inspect(create_engine_for(app.database_url)).get_columns('offer_events')}
    assert {'action', 'confidence', 'metadata_json'} <= event_columns
    repo = Repository(app.database_url)
    try:
        with repo.engine.connect() as conn:
            assert conn.exec_driver_sql('PRAGMA journal_mode').scalar() == 'wal'
            assert conn.exec_driver_sql('PRAGMA foreign_keys').scalar() == 1
        assert repo.ingest(Observation('w', 'olx', '1', 'rejected', 'r')) [1] is True
    finally:
        repo.engine.dispose()


def create_engine_for(url):
    from sqlalchemy import create_engine
    return create_engine(url)


def test_bare_postgres_url_is_mapped_to_psycopg(tmp_path, monkeypatch):
    from offer_watcher.config import normalize_database_url
    assert normalize_database_url('postgresql://u:p@h/db?sslmode=require') == (
        'postgresql+psycopg://u:p@h/db?sslmode=require')
    assert normalize_database_url('postgres://u:p@h/db') == 'postgresql+psycopg://u:p@h/db'
    assert normalize_database_url('postgresql+psycopg://u:p@h/db') == 'postgresql+psycopg://u:p@h/db'
    monkeypatch.setenv('DATABASE_URL', 'postgresql://u:p@neon.example/db?sslmode=require')
    app, _ = load_config(_app(tmp_path), tmp_path / 'no-watchers')
    assert app.database_url == 'postgresql+psycopg://u:p@neon.example/db?sslmode=require'
