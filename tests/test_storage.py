from pathlib import Path
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from offer_watcher.models import Offer, OfferEvent

ROOT = Path(__file__).resolve().parents[1]

def test_migration_and_uniqueness(tmp_path):
    url = f"sqlite:///{tmp_path / 'test.db'}"
    config = Config(str(ROOT / 'alembic.ini'))
    config.set_main_option('script_location', str(ROOT / 'migrations'))
    config.set_main_option('sqlalchemy.url', url)
    command.upgrade(config, 'head')
    engine = create_engine(url)
    assert {'offers', 'offer_events', 'runtime_state', 'scrape_runs'} <= set(inspect(engine).get_table_names())
    with Session(engine) as session:
        session.add(Offer(watcher_id='w', platform='p', listing_id='1', first_seen_at=datetime.now(timezone.utc), last_seen_at=datetime.now(timezone.utc)))
        session.commit()
        session.add(Offer(watcher_id='w', platform='p', listing_id='1', first_seen_at=datetime.now(timezone.utc), last_seen_at=datetime.now(timezone.utc)))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        assert session.scalar(select(Offer)).first_seen_at.utcoffset().total_seconds() == 0


def test_naive_datetime_rejected(tmp_path):
    from offer_watcher.models import Base
    engine = create_engine(f"sqlite:///{tmp_path / 'naive.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Offer(watcher_id='w', platform='p', listing_id='1', first_seen_at=datetime.now(), last_seen_at=datetime.now()))
        with pytest.raises(Exception, match='aware datetime'):
            session.flush()


def test_postgres_migration_offline(tmp_path):
    import io
    output = io.StringIO()
    config = Config(str(ROOT / 'alembic.ini'), output_buffer=output)
    config.set_main_option('script_location', str(ROOT / 'migrations'))
    config.set_main_option('sqlalchemy.url', 'postgresql+psycopg://user:pass@localhost/db')
    command.upgrade(config, 'head', sql=True)
    assert 'CREATE TABLE offers' in output.getvalue()
    assert 'uq_offer_identity' in output.getvalue()
