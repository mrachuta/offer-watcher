"""Offline saved-HTML ingestion with explicit scratch SQLite validation."""
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from .ingestion import DEFAULT_MAX_PRICE, IngestSummary, ingest_listings, ingest_vinted_listings
from .olx import OlxHtmlAdapter
from .repository import Repository
from .vinted import VintedHtmlAdapter

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE_NAME = 'offer-watcher.db'


def parse_now(value):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            raise ValueError('--now must be a timezone-aware ISO-8601 timestamp') from None
    else:
        raise ValueError('--now must be a timezone-aware ISO-8601 timestamp')
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('--now must be a timezone-aware ISO-8601 timestamp')
    return parsed


def resolve_local_sqlite(value):
    """Accept an explicit local SQLite path/URL, refusing memory, aliases, and defaults."""
    if isinstance(value, Path):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError('An explicit local SQLite database file is required')
    raw = value.strip()
    if raw in (':memory:', '') or raw.startswith('file:'):
        raise ValueError('An explicit local SQLite file is required, not an in-memory or URI alias')
    if '://' in raw:
        if not raw.startswith('sqlite:///'):
            raise ValueError('Only a local SQLite file path or sqlite:/// URL is supported')
        try:
            url = make_url(raw)
        except ArgumentError as exc:
            raise ValueError('Invalid SQLite URL') from exc
        if (url.get_backend_name() != 'sqlite' or url.username or url.password
                or url.host or url.port or url.query
                or url.database in (None, '', ':memory:')):
            raise ValueError('Only a local SQLite file path or sqlite:/// URL is supported')
        path = Path(url.database)
    else:
        path = Path(raw)
    if path.name == ':memory:':
        raise ValueError('An explicit local SQLite file is required, not an in-memory database')
    if path.is_symlink():
        raise ValueError('Database must be a real file, not a symlink alias')
    resolved = path.expanduser().resolve(strict=False)
    defaults = (ROOT / DEFAULT_DATABASE_NAME, Path.cwd() / DEFAULT_DATABASE_NAME)
    for default in defaults:
        default_resolved = default.resolve(strict=False)
        if resolved == default_resolved:
            raise ValueError('Refusing default offer-watcher database; choose a separate local file')
        if resolved.exists() and default.exists() and os.path.samefile(resolved, default):
            raise ValueError('Refusing alias of default offer-watcher database')
    if not resolved.is_file():
        raise ValueError('Database must be an existing migrated local SQLite file')
    return resolved


def _heads():
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    return set(ScriptDirectory.from_config(cfg).get_heads())


def ensure_migrated_sqlite(path):
    path = Path(path).resolve(strict=False)
    try:
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if 'alembic_version' not in tables or not {'offers', 'offer_events'} <= tables:
                raise ValueError('Database must be migrated to the current schema')
            versions = {row[0] for row in db.execute('SELECT version_num FROM alembic_version')}
    except sqlite3.Error as exc:
        raise ValueError(f'Unable to read SQLite database: {exc}') from exc
    if versions != _heads():
        raise ValueError('Database must be migrated to the current schema')
    return path


def ingest_olx_saved_html(html_path, database, watcher_id, now=None,
                          max_price: Decimal = DEFAULT_MAX_PRICE, *,
                          catalog=None, catalog_dir=None, domain=None):
    if catalog is not None and catalog_dir is not None:
        raise ValueError('Supply either catalog or catalog_dir, not both')
    if catalog_dir is not None:
        from .catalog import load_catalog_dir
        catalog = load_catalog_dir(catalog_dir)
    path = resolve_local_sqlite(database)
    ensure_migrated_sqlite(path)
    now_dt = parse_now(now)
    html_path = Path(html_path)
    if not html_path.is_file():
        raise ValueError(f'Saved HTML file is not an existing file: {html_path}')
    try:
        text = html_path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f'Unable to read saved HTML file: {exc}') from exc
    parsed = OlxHtmlAdapter().parse_saved_page(text)
    repository = Repository(f'sqlite:///{path.as_posix()}')
    try:
        summary: IngestSummary = ingest_listings(
            repository, parsed.listings, watcher_id, now_dt, max_price,
            skipped_invalid_id=parsed.skipped_invalid_id,
            skipped_invalid_link=parsed.skipped_invalid_link,
            skipped_malformed=parsed.skipped_malformed,
            catalog=catalog,
            domain=domain,
        )
    finally:
        repository.engine.dispose()
    return parsed, summary


def ingest_vinted_saved_html(html_path, database, watcher_id):
    path = resolve_local_sqlite(database)
    ensure_migrated_sqlite(path)
    html_path = Path(html_path)
    if not html_path.is_file():
        raise ValueError(f'Saved HTML file is not an existing file: {html_path}')
    try:
        text = html_path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f'Unable to read saved HTML file: {exc}') from exc
    parsed = VintedHtmlAdapter().parse_saved_page(text)
    repository = Repository(f'sqlite:///{path.as_posix()}')
    try:
        summary = ingest_vinted_listings(
            repository, parsed.listings, watcher_id,
            skipped_invalid_id=parsed.skipped_invalid_id,
            skipped_invalid_link=parsed.skipped_invalid_link,
            skipped_malformed=parsed.skipped_malformed,
        )
    finally:
        repository.engine.dispose()
    return parsed, summary
