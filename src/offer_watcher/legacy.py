"""Import a read-only legacy offers snapshot without scheduling any work."""
import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url

from .sqlcompat import supports_returning
from .models import Offer, OfferEvent

COLUMNS = ('id', 'marketplace', 'listing_id', 'url', 'title', 'description',
           'price_raw', 'currency', 'price_pln', 'first_seen_at', 'updated_at',
           'status', 'stage', 'reason', 'slack_ts')


def _price(value):
    if value is None or not str(value).strip():
        return None
    try:
        result = Decimal(str(value).strip().replace(',', '.'))
        return result if result.is_finite() and abs(result) < Decimal('1000000000000') else None
    except InvalidOperation:
        return None


def import_legacy_sqlite(source, destination_url, watcher_id='lego-vintage', batch_size=200):
    source = Path(source).resolve(strict=False)
    if not source.is_file():
        raise ValueError(f'Legacy source is not an existing file: {source}')
    if not watcher_id or batch_size < 1:
        raise ValueError('A watcher ID and positive batch size are required')
    url = make_url(destination_url)
    if url.get_backend_name() not in ('sqlite', 'postgresql'):
        raise ValueError('Destination must be SQLite or PostgreSQL')
    if url.get_backend_name() == 'sqlite':
        if not url.database or url.database == ':memory:' or not Path(url.database).is_file():
            raise ValueError('Destination must be an existing migrated SQLite file')
        if source.samefile(url.database):
            raise ValueError('Source and destination must be different files')
    engine = create_engine(destination_url)
    legacy = None
    try:
        legacy = sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)
        legacy.row_factory = sqlite3.Row
        legacy.execute('BEGIN')
        cols = {row['name'] for row in legacy.execute('PRAGMA table_info(offers)')}
        missing = set(COLUMNS) - cols
        if missing:
            raise ValueError('Invalid legacy schema; missing offers columns: ' + ', '.join(sorted(missing)))
        with engine.begin() as conn:
            root = Path(__file__).resolve().parents[2]
            cfg = Config(str(root / 'alembic.ini'))
            cfg.set_main_option('script_location', str(root / 'migrations'))
            heads = set(ScriptDirectory.from_config(cfg).get_heads())
            if 'alembic_version' not in inspect(conn).get_table_names() or set(conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalars()) != heads:
                raise ValueError('Destination must be migrated to the current schema')
            cursor = legacy.execute('SELECT ' + ', '.join(COLUMNS) + ' FROM offers')
            imported = 0
            while rows := cursor.fetchmany(batch_size):
                values = []
                for row in rows:
                    try:
                        if row['marketplace'] is None or row['listing_id'] is None or row['status'] is None:
                            raise ValueError('missing identity or status')
                        first = datetime.fromtimestamp(float(row['first_seen_at']), timezone.utc)
                        updated = datetime.fromtimestamp(float(row['updated_at']), timezone.utc)
                        values.append(dict(watcher_id=watcher_id, platform=row['marketplace'], listing_id=row['listing_id'],
                            first_seen_at=first, last_seen_at=updated,
                            review_status={'posted': 'approved', 'rejected': 'rejected'}.get(row['status'], 'archived'),
                            delivery_status='posted' if row['status'] == 'posted' else 'suppressed',
                            title=row['title'], listing_url=row['url'], description=row['description'],
                            original_price=_price(row['price_raw']), original_currency=row['currency'],
                            price_pln=_price(row['price_pln']), stage=row['stage'], reason=row['reason']))
                    except (ValueError, TypeError, OverflowError, OSError) as exc:
                        raise ValueError(f"Invalid legacy offer id {row['id']!r}: {exc}") from exc
                factory = sqlite_insert if conn.dialect.name == 'sqlite' else pg_insert
                stmt = factory(Offer).values(values).on_conflict_do_nothing(index_elements=['watcher_id', 'platform', 'listing_id'])
                # Match returned identities to the first source row, including duplicates in a batch.
                snapshots = {}
                for row, value in zip(rows, values):
                    snapshots.setdefault((value['platform'], value['listing_id']), (row, value))
                if supports_returning(conn):
                    inserted = conn.execute(stmt.returning(Offer.id, Offer.platform, Offer.listing_id)).all()
                else:
                    before = set(conn.execute(select(Offer.platform, Offer.listing_id)
                                              .where(Offer.watcher_id == watcher_id)).all())
                    conn.execute(stmt)
                    after = conn.execute(select(Offer.id, Offer.platform, Offer.listing_id)
                                         .where(Offer.watcher_id == watcher_id)).all()
                    inserted = [(offer_id, platform, listing_id)
                                for offer_id, platform, listing_id in after
                                if (platform, listing_id) not in before]
                events = []
                for offer_id, platform, listing_id in inserted:
                    row, value = snapshots[(platform, listing_id)]
                    events.append(dict(offer_id=offer_id, event_type='legacy_snapshot', occurred_at=value['last_seen_at'],
                                       details=json.dumps({'legacy_status': row['status']}, ensure_ascii=True),
                                       stage=row['stage'], reason=row['reason'], model=None))
                if events:
                    conn.execute(insert(OfferEvent), events)
                imported += len(inserted)
            return imported
    except sqlite3.Error as exc:
        raise ValueError(f'Unable to read legacy SQLite source: {exc}') from exc
    finally:
        if legacy is not None:
            legacy.close()
        engine.dispose()
