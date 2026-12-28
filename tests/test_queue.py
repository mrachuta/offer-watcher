from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, insert, select, update
from offer_watcher.models import Offer, OfferEvent
from offer_watcher.repository import Observation, Repository, StaleClaim

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture
def repo(tmp_path):
    url = f"sqlite:///{tmp_path / 'queue.db'}"
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    result = Repository(url)
    yield result
    result.engine.dispose()

def observation(i='1', verdict='needs_triage', **kw):
    return Observation('watch', 'market', i, verdict, 'prefilter', **kw)

def test_ingest_duplicate_and_transition_history(repo):
    first, created = repo.ingest(observation())
    assert created and first.review_status == 'needs_triage'
    duplicate, created = repo.ingest(observation(verdict='rejected', title='changed'))
    assert not created and duplicate.review_status == 'needs_triage' and duplicate.title is None
    claim = repo.claim('needs_triage', 'worker', 1, 60)[0]
    result = repo.complete(claim, 'needs_detail', 'inspect')
    assert result.review_status == 'needs_detail' and result.reason == 'inspect'
    with repo.engine.connect() as conn:
        events = conn.execute(select(OfferEvent.event_type).order_by(OfferEvent.id)).scalars().all()
    assert events == ['ingested', 'transition']
    with pytest.raises(StaleClaim):
        repo.complete(claim, 'rejected', 'late')
    with pytest.raises(ValueError):
        repo.complete(repo.claim('needs_detail', 'worker', 1, 60)[0], 'approved', 'invalid')

def test_parallel_claims_and_fencing(repo):
    for i in range(12):
        repo.ingest(observation(str(i)))
    def work(i):
        other = Repository(str(repo.engine.url))
        try:
            return other.claim('needs_triage', str(i), 12, 60)
        finally:
            other.engine.dispose()
    with ThreadPoolExecutor(max_workers=4) as executor:
        claims = sum(executor.map(work, range(4)), [])
    assert len(claims) == 12 and len({c.offer_id for c in claims}) == 12
    old = claims[0]
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update().where(Offer.id == old.offer_id).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    new = repo.claim('needs_triage', old.owner, 1, 60)[0]
    assert new.offer_id == old.offer_id and new.token != old.token
    with pytest.raises(StaleClaim):
        repo.complete(old, 'rejected', 'stale')
    assert repo.complete(new, 'rejected', 'done').review_status == 'rejected'

def test_terminal_and_imported_rows_untouched(repo):
    now = datetime.now(timezone.utc) - timedelta(days=1)
    with repo.engine.begin() as conn:
        for i, status, delivery in [('a', 'archived', 'posted'), ('b', 'approved', 'suppressed'), ('c', 'needs_triage', 'posted'), ('d', 'rejected', 'suppressed')]:
            oid = conn.execute(insert(Offer).values(watcher_id='watch', platform='market', listing_id=i, first_seen_at=now, last_seen_at=now, review_status=status, delivery_status=delivery).returning(Offer.id)).scalar_one()
            conn.execute(insert(OfferEvent).values(offer_id=oid, event_type='legacy_snapshot', occurred_at=now))
    for i in 'abcd':
        offer, created = repo.ingest(observation(i))
        assert not created and offer.last_seen_at == now
    assert repo.claim('needs_triage', 'worker', 10, 30) == []
    with repo.engine.connect() as conn:
        assert len(conn.execute(select(OfferEvent)).all()) == 4

def test_migration_from_previous_revision(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, '0002_history')
    engine = create_engine(url)
    with engine.begin() as c:
        c.exec_driver_sql("INSERT INTO offers (watcher_id, platform, listing_id, first_seen_at, last_seen_at, review_status, delivery_status) VALUES ('w','p','x','2020-01-01','2020-01-01','approved','posted')")
    command.upgrade(cfg, 'head')
    with engine.connect() as c:
        assert c.execute(select(Offer.review_status, Offer.delivery_status, Offer.lease_token)).one() == ('approved', 'posted', None)

@pytest.mark.parametrize('verdict', ['rejected', 'needs_triage', 'needs_detail', 'pending_review'])
def test_prefilter_verdicts_and_terminal_duplicates(repo, verdict):
    first, created = repo.ingest(observation(verdict=verdict))
    assert created and first.review_status == verdict
    again, created = repo.ingest(observation(verdict='pending_review'))
    assert not created and again.review_status == verdict and again.delivery_status == 'pending'
    assert first.first_seen_at.tzinfo == timezone.utc
    if verdict == 'rejected':
        assert again.last_seen_at == first.last_seen_at
        with pytest.raises(ValueError):
            repo.claim('rejected', 'worker', 1, 10)


def test_lease_expiry_blocks_completion(repo):
    repo.ingest(observation())
    claim = repo.claim('needs_triage', 'worker', 1, 60)[0]
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update().where(Offer.id == claim.offer_id).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    with pytest.raises(StaleClaim):
        repo.complete(claim, 'rejected', 'too late')
    with repo.engine.connect() as conn:
        assert conn.exec_driver_sql('PRAGMA foreign_keys').scalar_one() == 1
        assert conn.exec_driver_sql('PRAGMA journal_mode').scalar_one() == 'wal'
        assert conn.execute(select(OfferEvent.event_type)).scalars().all() == ['ingested']


def test_lease_is_expired_at_exact_sqlite_deadline(repo):
    with repo.engine.connect() as conn:
        raw = conn.connection.driver_connection
        raw.create_function('current_timestamp', 0, lambda: '2026-01-01 00:00:00')
    repo.ingest(observation())
    claim = repo.claim('needs_triage', 'worker', 1, 1)[0]
    raw.create_function('current_timestamp', 0, lambda: '2026-01-01 00:00:01')
    with pytest.raises(StaleClaim):
        repo.complete(claim, 'rejected', 'at deadline')
    assert repo.claim('needs_triage', 'worker', 1, 10)[0].offer_id == claim.offer_id


def test_invalid_claims_and_full_transition_chain(repo):
    repo.ingest(observation())
    for invalid in ('approved', 'rejected', 'archived', 'pending'):
        with pytest.raises(ValueError):
            repo.claim(invalid, 'worker', 1, 10)
    for stage, target in [('needs_triage', 'needs_detail'), ('needs_detail', 'pending_review'), ('pending_review', 'approved')]:
        record = repo.complete(repo.claim(stage, 'worker', 1, 60)[0], target, 'decision')
        assert record.review_status == target and record.delivery_status == 'pending'
    assert all(not repo.claim(stage, 'worker', 1, 10) for stage in ('needs_triage', 'needs_detail', 'pending_review'))


def test_ingest_and_transition_event_failures_roll_back(repo):
    from sqlalchemy import event
    def fail_event(conn, cursor, statement, parameters, context, executemany):
        if statement.lower().startswith('insert into offer_events'):
            raise RuntimeError('event failure')
    event.listen(repo.engine, 'before_cursor_execute', fail_event)
    with pytest.raises(RuntimeError, match='event failure'):
        repo.ingest(observation())
    event.remove(repo.engine, 'before_cursor_execute', fail_event)
    with repo.engine.connect() as conn:
        assert conn.execute(select(Offer.id)).all() == []
    repo.ingest(observation())
    claim = repo.claim('needs_triage', 'worker', 1, 60)[0]
    event.listen(repo.engine, 'before_cursor_execute', fail_event)
    with pytest.raises(RuntimeError, match='event failure'):
        repo.complete(claim, 'rejected', 'decision')
    event.remove(repo.engine, 'before_cursor_execute', fail_event)
    assert repo.complete(claim, 'needs_detail', 'retry').review_status == 'needs_detail'


def test_duplicate_advances_only_active_last_seen(repo):
    first, _ = repo.ingest(observation(title='original'))
    previous = datetime(2000, 1, 1, tzinfo=timezone.utc)
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update().where(Offer.id == first.id).values(last_seen_at=previous))
    result, created = repo.ingest(observation(verdict='rejected', title='replacement'))
    assert not created and result.last_seen_at > previous
    assert result.title == 'original' and result.reason == 'prefilter'
    assert result.review_status == 'needs_triage' and result.delivery_status == 'pending'


def test_claim_prefers_unattempted_rows_over_expired_deferrals(repo):
    expired = datetime(2000, 1, 1, tzinfo=timezone.utc)
    deferred = []
    for i in range(16):
        record, _ = repo.ingest(observation(f'deferred-{i}', verdict='needs_detail'))
        deferred.append(record)
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update().where(Offer.id.in_([o.id for o in deferred]))
                     .values(defer_until=expired))
    fresh = []
    for i in range(16):
        record, _ = repo.ingest(observation(f'fresh-{i}', verdict='needs_detail'))
        fresh.append(record)
    claims = repo.claim('needs_detail', 'worker', 16, 60)
    assert {claim.offer_id for claim in claims} == {offer.id for offer in fresh}


def test_claim_newest_first_orders_recent_offer_before_older(repo):
    old, _ = repo.ingest(observation('older-offer', verdict='needs_detail'))
    new, _ = repo.ingest(observation('newer-offer', verdict='needs_detail'))
    now = datetime.now(timezone.utc)
    with repo.engine.begin() as conn:
        conn.execute(update(Offer).where(Offer.id == old.id)
                     .values(first_seen_at=now - timedelta(hours=2)))
        conn.execute(update(Offer).where(Offer.id == new.id)
                     .values(first_seen_at=now - timedelta(minutes=5)))
    claims = repo.claim('needs_detail', 'worker', 1, 60, newest_first=True)
    assert claims and claims[0].offer_id == new.id


def test_claim_orders_expired_deferrals_oldest_first(repo):
    newer_deferral, _ = repo.ingest(observation('newer-deferral', verdict='needs_detail'))
    older_deferral, _ = repo.ingest(observation('older-deferral', verdict='needs_detail'))
    now = datetime.now(timezone.utc)
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update().where(Offer.id == newer_deferral.id)
                     .values(defer_until=now - timedelta(seconds=30)))
        conn.execute(Offer.__table__.update().where(Offer.id == older_deferral.id)
                     .values(defer_until=now - timedelta(minutes=5)))
    claims = repo.claim('needs_detail', 'worker', 1, 60)
    assert claims and claims[0].offer_id == older_deferral.id


def test_claim_rotates_after_retry_without_retaking_head(repo):
    first, _ = repo.ingest(observation('first-deferred', verdict='needs_detail'))
    second, _ = repo.ingest(observation('second-deferred', verdict='needs_detail'))
    now = datetime.now(timezone.utc)
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update().where(Offer.id.in_([first.id, second.id]))
                     .values(defer_until=now - timedelta(minutes=10)))
    claim = repo.claim('needs_detail', 'worker', 1, 60)[0]
    assert claim.offer_id == first.id
    repo.record_detail_incomplete(claim, 'detail evidence missing', retry_after_seconds=300)
    # Simulate the next tick after the 300 s retry delay has expired: both rows
    # are due again, but the just-retried row has a newer deferral timestamp.
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update().where(Offer.id == first.id)
                     .values(defer_until=now - timedelta(seconds=30)))
        conn.execute(Offer.__table__.update().where(Offer.id == second.id)
                     .values(defer_until=now - timedelta(minutes=5)))
    next_claim = repo.claim('needs_detail', 'worker', 1, 60)[0]
    assert next_claim.offer_id == second.id


def test_retried_detail_failure_does_not_starve_fresh_rows(repo):
    retried = []
    for i in range(16):
        record, _ = repo.ingest(observation(f'retried-{i}', verdict='needs_detail'))
        retried.append(record)
    claims = repo.claim('needs_detail', 'worker', 16, 60)
    assert {claim.offer_id for claim in claims} == {offer.id for offer in retried}
    for claim in claims:
        repo.record_detail_incomplete(claim, 'detail evidence missing', retry_after_seconds=300)
    with repo.engine.begin() as conn:
        conn.execute(Offer.__table__.update()
                     .where(Offer.id.in_([o.id for o in retried]))
                     .values(defer_until=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    fresh = []
    for i in range(16):
        record, _ = repo.ingest(observation(f'fresh-{i}', verdict='needs_detail'))
        fresh.append(record)
    next_claims = repo.claim('needs_detail', 'worker', 16, 60)
    assert {claim.offer_id for claim in next_claims} == {offer.id for offer in fresh}


def test_postgres_skip_locked_statement_compiles():
    from sqlalchemy import update
    from sqlalchemy.dialects import postgresql
    candidate = select(Offer.id).where(Offer.review_status == 'needs_triage').order_by(Offer.id).limit(1).with_for_update(skip_locked=True)
    statement = update(Offer).where(Offer.id == candidate.scalar_subquery()).values(lease_owner='worker').returning(Offer.id)
    assert 'FOR UPDATE SKIP LOCKED' in str(statement.compile(dialect=postgresql.dialect()))
