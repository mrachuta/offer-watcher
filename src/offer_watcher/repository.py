"""Durable ingestion and fenced review work; never delivers notifications."""
import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import case, create_engine, event, exists, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .sqlcompat import supports_returning
from .models import Offer, OfferEvent

STEPS = {
    'needs_triage': frozenset(('needs_detail', 'rejected')),
    'needs_detail': frozenset(('pending_review', 'rejected')),
    'pending_review': frozenset(('approved', 'rejected')),
}
VERDICTS = frozenset((*STEPS, 'rejected'))


@dataclass(frozen=True)
class Observation:
    watcher_id: str
    platform: str
    listing_id: str
    verdict: str
    reason: str
    title: str | None = None
    listing_url: str | None = None
    description: str | None = None
    original_price: Decimal | None = None
    original_currency: str | None = None
    price_pln: Decimal | None = None
    image_urls: tuple[str, ...] = ()
    domain_metadata: dict | None = None


@dataclass(frozen=True)
class OfferRecord:
    id: int
    watcher_id: str
    platform: str
    listing_id: str
    review_status: str
    delivery_status: str
    first_seen_at: datetime
    last_seen_at: datetime
    title: str | None
    reason: str | None
    image_urls: str | None = None
    defer_until: datetime | None = None
    listing_url: str | None = None
    description: str | None = None
    original_price: Decimal | None = None
    original_currency: str | None = None
    price_pln: Decimal | None = None
    stage: str | None = None
    confidence: float | None = None
    vision_checked: bool | None = None
    operator_verdict: str | None = None
    slack_ts: str | None = None
    domain_metadata_json: str | None = None
    processing_at: datetime | None = None
    lease_owner: str | None = None
    lease_token: str | None = None


@dataclass(frozen=True)
class Claim:
    offer_id: int
    stage: str
    owner: str
    token: str
    expires_at: datetime


class StaleClaim(RuntimeError):
    pass


_UNSET = object()


def _record(row):
    return OfferRecord(**{key: row[key] for key in OfferRecord.__dataclass_fields__})


def _now(conn):
    # Database clock, normalized to the schema's naive-UTC storage convention.
    clock = func.timezone('UTC', func.statement_timestamp()) if conn.dialect.name == 'postgresql' else func.current_timestamp()
    value = conn.scalar(select(clock))
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class Repository:
    def __init__(self, url: str):
        self.engine = create_engine(url)
        if self.engine.dialect.name not in ('sqlite', 'postgresql'):
            self.engine.dispose()
            raise ValueError('Only SQLite and PostgreSQL are supported')
        if self.engine.dialect.name == 'sqlite':
            @event.listens_for(self.engine, 'connect')
            def configure_sqlite(dbapi, _):
                cursor = dbapi.cursor()
                # Set the busy timeout before any PRAGMA that may take a schema lock.
                cursor.execute('PRAGMA busy_timeout=15000')
                cursor.execute('PRAGMA foreign_keys=ON')
                try:
                    # Switching the journal mode takes an exclusive lock and does not
                    # always honor busy_timeout; retry briefly when another connection
                    # is initializing the same SQLite file concurrently.
                    for attempt in range(40):
                        try:
                            cursor.execute('PRAGMA journal_mode=WAL')
                            break
                        except sqlite3.OperationalError as exc:
                            if 'locked' not in str(exc).lower() or attempt == 39:
                                raise
                            time.sleep(0.05)
                finally:
                    cursor.close()

    def now(self) -> datetime:
        """Database clock normalized to UTC, for consistent batch timestamps."""
        with self.engine.connect() as conn:
            return _now(conn)

    def ingest(self, observation: Observation, *, now: datetime | None = None):
        if not all(isinstance(v, str) and v.strip() for v in (observation.watcher_id, observation.platform, observation.listing_id, observation.reason)) or observation.verdict not in VERDICTS:
            raise ValueError('Identity, reason, and a valid prefilter verdict are required')
        with self.engine.begin() as conn:
            now = now or _now(conn)
            factory = sqlite_insert if conn.dialect.name == 'sqlite' else pg_insert
            images = None
            if observation.image_urls:
                if not isinstance(observation.image_urls, (list, tuple)) or len(observation.image_urls) > 10:
                    raise ValueError('Bounded image references are required')
                if any(not isinstance(url, str) or not url for url in observation.image_urls):
                    raise ValueError('Image references must be strings')
                images = json.dumps(list(observation.image_urls), ensure_ascii=True)
            stmt = factory(Offer).values(
                watcher_id=observation.watcher_id, platform=observation.platform,
                listing_id=observation.listing_id, first_seen_at=now, last_seen_at=now,
                review_status=observation.verdict, delivery_status='pending',
                stage='prefilter', reason=observation.reason, title=observation.title,
                listing_url=observation.listing_url, description=observation.description,
                original_price=observation.original_price, original_currency=observation.original_currency,
                price_pln=observation.price_pln, image_urls=images,
                domain_metadata_json=(json.dumps(observation.domain_metadata, ensure_ascii=True, sort_keys=True)
                                      if observation.domain_metadata else None),
            ).on_conflict_do_nothing(index_elements=['watcher_id', 'platform', 'listing_id'])
            identity = (Offer.watcher_id == observation.watcher_id, Offer.platform == observation.platform, Offer.listing_id == observation.listing_id)
            if supports_returning(conn):
                oid = conn.scalar(stmt.returning(Offer.id))
                created = oid is not None
            else:
                created = bool(conn.execute(stmt).rowcount)
                oid = conn.scalar(select(Offer.id).where(*identity))
            if created:
                conn.execute(insert(OfferEvent).values(offer_id=oid, event_type='ingested', occurred_at=now, stage='prefilter', action='ingest', reason=observation.reason))
            else:
                # Imported and terminal records are immutable, including their timestamps.
                imported = exists(select(OfferEvent.id).where(OfferEvent.offer_id == Offer.id, OfferEvent.event_type == 'legacy_snapshot'))
                conn.execute(update(Offer).where(*identity, Offer.review_status.in_(STEPS), Offer.delivery_status == 'pending', ~imported, Offer.last_seen_at < now).values(last_seen_at=now))
            return _record(conn.execute(select(Offer.__table__).where(*identity)).mappings().one()), created

    def claim(self, stage: str, owner: str, limit: int, lease_seconds: int, *,
              watcher_id: str | None = None, platform: str | None = None,
              newest_first: bool = False):
        if stage not in STEPS or not isinstance(owner, str) or not owner.strip() or limit < 1 or lease_seconds < 1:
            raise ValueError('Valid work stage, owner, positive limit and lease required')
        for name, value in (('watcher_id', watcher_id), ('platform', platform)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f'{name} must be non-empty when supplied')
        claims = []
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            eligible = [Offer.review_status == stage, Offer.delivery_status == 'pending',
                        or_(Offer.lease_expires_at.is_(None), Offer.lease_expires_at <= now),
                        or_(Offer.defer_until.is_(None), Offer.defer_until <= now),
                        ~exists(select(OfferEvent.id).where(OfferEvent.offer_id == Offer.id, OfferEvent.event_type == 'legacy_snapshot'))]
            if watcher_id is not None:
                eligible.append(Offer.watcher_id == watcher_id)
            if platform is not None:
                eligible.append(Offer.platform == platform)
            # Never-attempted rows outrank retried rows; among retried rows the
            # oldest deferral goes first so a fresh failure cannot retake the head.
            # Freshness-sensitive callers can ask for newest-first ordering.
            if newest_first:
                order = (Offer.first_seen_at.desc(), Offer.id.asc())
            else:
                order = (case((Offer.defer_until.is_(None), 0), else_=1),
                         Offer.defer_until, Offer.id)
            # PostgreSQL locks candidates; SQLite serializes the atomic UPDATE/RETURNING.
            for _ in range(limit):
                candidate = select(Offer.id).where(*eligible).order_by(*order).limit(1)
                if conn.dialect.name == 'postgresql':
                    candidate = candidate.with_for_update(skip_locked=True)
                token = str(uuid4())
                expiry = now + timedelta(seconds=lease_seconds)
                lease_values = dict(lease_owner=owner, lease_token=token,
                                    lease_expires_at=expiry, processing_at=now)
                if supports_returning(conn):
                    row = conn.execute(update(Offer).where(Offer.id == candidate.scalar_subquery(), *eligible)
                                       .values(**lease_values).returning(Offer.id)).first()
                    if row is None:
                        break
                    claims.append(Claim(row.id, stage, owner, token, expiry))
                else:
                    # SQLite < 3.35 has no RETURNING; the BEGIN IMMEDIATE write lock keeps this safe.
                    picked = conn.scalar(select(Offer.id).where(*eligible).order_by(*order).limit(1))
                    if picked is None:
                        break
                    result = conn.execute(update(Offer).where(Offer.id == picked, *eligible).values(**lease_values))
                    if not result.rowcount:
                        break
                    claims.append(Claim(picked, stage, owner, token, expiry))
        return claims

    def complete(self, claim: Claim, target: str, reason: str, *,
                 original_price=_UNSET, original_currency=_UNSET, price_pln=_UNSET,
                 model=None, confidence=None, vision_checked=None, action='transition',
                 metadata=None, domain_metadata=_UNSET):
        if claim.stage not in STEPS or target not in STEPS[claim.stage] or not isinstance(reason, str) or not reason.strip():
            raise ValueError('Illegal transition or empty reason')
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            # SQLite compares stored timestamp strings; bind the locked clock at matching precision.
            current_time = func.timezone('UTC', func.clock_timestamp()) if conn.dialect.name == 'postgresql' else now
            values: dict[str, object] = dict(review_status=target, stage=claim.stage, reason=reason,
                          lease_owner=None, lease_token=None, lease_expires_at=None,
                          processing_at=None, defer_until=None)
            if confidence is not None:
                values['confidence'] = float(confidence)
            if vision_checked is not None:
                values['vision_checked'] = bool(vision_checked)
            if domain_metadata is not _UNSET:
                values['domain_metadata_json'] = (json.dumps(domain_metadata, ensure_ascii=True, sort_keys=True)
                                                  if domain_metadata is not None else None)
            for column, value in (('original_price', original_price),
                                  ('original_currency', original_currency),
                                  ('price_pln', price_pln)):
                if value is not _UNSET:
                    values[column] = value
            conditions = (
                Offer.id == claim.offer_id, Offer.review_status == claim.stage,
                Offer.delivery_status == 'pending', Offer.lease_owner == claim.owner,
                Offer.lease_token == claim.token, Offer.lease_expires_at > current_time,
                ~exists(select(OfferEvent.id).where(OfferEvent.offer_id == Offer.id, OfferEvent.event_type == 'legacy_snapshot')),
            )
            if supports_returning(conn):
                row = conn.execute(update(Offer).where(*conditions).values(**values)
                                   .returning(Offer.__table__)).mappings().first()
            else:
                result = conn.execute(update(Offer).where(*conditions).values(**values))
                row = (conn.execute(select(Offer.__table__).where(Offer.id == claim.offer_id))
                       .mappings().first()) if result.rowcount else None
            if row is None:
                raise StaleClaim('Claim expired, replaced, or already completed')
            conn.execute(insert(OfferEvent).values(
                offer_id=claim.offer_id, event_type='transition', occurred_at=now,
                stage=claim.stage, action=action, reason=reason, details=target, model=model,
                confidence=float(confidence) if confidence is not None else None,
                metadata_json=json.dumps(metadata, ensure_ascii=True, sort_keys=True) if metadata else None))
            return _record(row)

    def claimed_offer(self, claim: Claim):
        if claim.stage not in STEPS or not isinstance(claim.owner, str) or not claim.owner.strip() or not isinstance(claim.token, str) or not claim.token:
            raise ValueError('A valid claim is required')
        with self.engine.connect() as conn:
            now = _now(conn)
            current_time = func.timezone('UTC', func.clock_timestamp()) if conn.dialect.name == 'postgresql' else now
            row = conn.execute(select(Offer.__table__).where(
                Offer.id == claim.offer_id, Offer.review_status == claim.stage,
                Offer.delivery_status == 'pending', Offer.lease_owner == claim.owner,
                Offer.lease_token == claim.token, Offer.lease_expires_at > current_time,
                ~exists(select(OfferEvent.id).where(OfferEvent.offer_id == Offer.id, OfferEvent.event_type == 'legacy_snapshot')),
            )).mappings().first()
            if row is None:
                raise StaleClaim('Claim expired, replaced, or already completed')
            return _record(row)

    def expire_aged_needs_detail(self, watcher_id: str, platform: str, cutoff, *,
                                 reason: str) -> int:
        """Archive fenced-stale needs_detail rows older than cutoff, with audit events."""
        if not isinstance(watcher_id, str) or not watcher_id.strip():
            raise ValueError('watcher_id must be non-empty')
        if not isinstance(platform, str) or not platform.strip():
            raise ValueError('platform must be non-empty')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('reason must be non-empty')
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            ids = conn.scalars(
                select(Offer.id).where(
                    Offer.review_status == 'needs_detail',
                    Offer.watcher_id == watcher_id,
                    Offer.platform == platform,
                    Offer.first_seen_at < cutoff)).all()
            if not ids:
                return 0
            ids = [int(value) for value in ids]
            conn.execute(update(Offer).where(Offer.id.in_(ids)).values(
                review_status='archived', stage='detail_expired', reason=reason,
                lease_owner=None, lease_token=None, lease_expires_at=None,
                processing_at=None, defer_until=None))
            conn.execute(insert(OfferEvent), [
                {'offer_id': offer_id, 'event_type': 'backlog_cleanup', 'occurred_at': now,
                 'stage': 'detail_expired', 'action': 'archive', 'reason': reason}
                for offer_id in ids])
            return len(ids)

    def release_reason_count(self, offer_id: int, reason_prefix: str) -> int:
        """Count prior releases with a matching reason prefix for bounded review deferrals."""
        with self.engine.connect() as conn:
            return int(conn.scalar(
                select(func.count()).select_from(OfferEvent).where(
                    OfferEvent.offer_id == offer_id,
                    OfferEvent.event_type == 'released',
                    OfferEvent.reason.like(reason_prefix + '%'))) or 0)

    def detail_evidence_attempts(self, offer_id: int) -> int:
        """Count policy-marked deterministic detail evidence attempts for one offer."""
        with self.engine.connect() as conn:
            return int(conn.scalar(
                select(func.count()).select_from(OfferEvent).where(
                    OfferEvent.offer_id == offer_id,
                    OfferEvent.event_type == 'detail_incomplete',
                    OfferEvent.action == 'detail_evidence')) or 0)

    def record_detail_incomplete(self, claim: Claim, reason: str, *, retry_after_seconds: int = 0,
                                 evidence_failure: bool = False):
        """Keep a fenced detail claim in needs_detail while releasing the lease.

        ``retry_after_seconds`` sets a durable deferral so an unresolved listing
        does not immediately reclaim the same lease on the next worker pass.
        """
        if claim.stage != 'needs_detail' or not isinstance(reason, str) or not reason.strip():
            raise ValueError('A needs_detail claim and non-empty reason are required')
        if not isinstance(retry_after_seconds, int) or isinstance(retry_after_seconds, bool) or retry_after_seconds < 0:
            raise ValueError('retry_after_seconds must be a non-negative integer')
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            current_time = func.timezone('UTC', func.clock_timestamp()) if conn.dialect.name == 'postgresql' else now
            defer = now + timedelta(seconds=retry_after_seconds) if retry_after_seconds else None
            conditions = (
                Offer.id == claim.offer_id, Offer.review_status == claim.stage,
                Offer.delivery_status == 'pending', Offer.lease_owner == claim.owner,
                Offer.lease_token == claim.token, Offer.lease_expires_at > current_time,
                ~exists(select(OfferEvent.id).where(OfferEvent.offer_id == Offer.id, OfferEvent.event_type == 'legacy_snapshot')),
            )
            incomplete_values = dict(review_status=claim.stage, stage=claim.stage, reason=reason,
                                     lease_owner=None, lease_token=None, lease_expires_at=None,
                                     processing_at=None, defer_until=defer)
            if supports_returning(conn):
                row = conn.execute(update(Offer).where(*conditions).values(**incomplete_values)
                                   .returning(Offer.__table__)).mappings().first()
            else:
                result = conn.execute(update(Offer).where(*conditions).values(**incomplete_values))
                row = (conn.execute(select(Offer.__table__).where(Offer.id == claim.offer_id))
                       .mappings().first()) if result.rowcount else None
            if row is None:
                raise StaleClaim('Claim expired, replaced, or already completed')
            conn.execute(insert(OfferEvent).values(
                offer_id=claim.offer_id, event_type='detail_incomplete', occurred_at=now,
                stage=claim.stage, reason=reason, details=claim.stage,
                action='detail_evidence' if evidence_failure else None))
            return _record(row)

    def release_claim(self, claim: Claim, reason: str | None = None, *, retry_after_seconds: int = 0):
        """Release a live fenced claim back to its stage without changing its reason.

        Used when a global acquisition failure (403, 429, session refresh) means
        the row was not evaluated.  The previous durable reason is preserved
        unless ``reason`` is explicitly supplied.
        """
        if claim.stage not in STEPS or not isinstance(claim.owner, str) or not claim.owner.strip() or not isinstance(claim.token, str) or not claim.token:
            raise ValueError('A valid claim is required')
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError('Release reason must be non-empty when supplied')
        if not isinstance(retry_after_seconds, int) or isinstance(retry_after_seconds, bool) or retry_after_seconds < 0:
            raise ValueError('retry_after_seconds must be a non-negative integer')
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            current_time = func.timezone('UTC', func.clock_timestamp()) if conn.dialect.name == 'postgresql' else now
            values = dict(lease_owner=None, lease_token=None, lease_expires_at=None,
                          processing_at=None,
                          defer_until=now + timedelta(seconds=retry_after_seconds) if retry_after_seconds else None)
            if reason is not None:
                values['reason'] = reason
            conditions = (
                Offer.id == claim.offer_id, Offer.review_status == claim.stage,
                Offer.delivery_status == 'pending', Offer.lease_owner == claim.owner,
                Offer.lease_token == claim.token, Offer.lease_expires_at > current_time,
                ~exists(select(OfferEvent.id).where(OfferEvent.offer_id == Offer.id, OfferEvent.event_type == 'legacy_snapshot')),
            )
            if supports_returning(conn):
                row = conn.execute(update(Offer).where(*conditions).values(**values)
                                   .returning(Offer.__table__)).mappings().first()
            else:
                result = conn.execute(update(Offer).where(*conditions).values(**values))
                row = (conn.execute(select(Offer.__table__).where(Offer.id == claim.offer_id))
                       .mappings().first()) if result.rowcount else None
            if row is None:
                raise StaleClaim('Claim expired, replaced, or already completed')
            conn.execute(insert(OfferEvent).values(
                offer_id=claim.offer_id, event_type='released', occurred_at=now,
                stage=claim.stage, reason=reason or 'claim released without decision',
                details=claim.stage))
            return _record(row)

    def record_event(self, offer_id: int, event_type: str, *, stage=None, action=None,
                     reason=None, model=None, confidence=None, metadata=None, details=None):
        """Append one audit event; the only way non-claim decisions are logged."""
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError('event_type is required')
        with self.engine.begin() as conn:
            now = _now(conn)
            conn.execute(insert(OfferEvent).values(
                offer_id=offer_id, event_type=event_type, occurred_at=now, stage=stage,
                action=action, reason=reason, model=model, details=details,
                confidence=float(confidence) if confidence is not None else None,
                metadata_json=json.dumps(metadata, ensure_ascii=True, sort_keys=True) if metadata else None))

    def get_offer(self, offer_id: int):
        with self.engine.connect() as conn:
            row = conn.execute(select(Offer.__table__).where(Offer.id == offer_id)).mappings().first()
        return _record(row) if row else None

    def set_operator_verdict(self, offer_id: int, verdict: str | None):
        if verdict not in ('true_positive', 'false_positive', None):
            raise ValueError('verdict must be true_positive, false_positive, or null')
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            result = conn.execute(update(Offer).where(Offer.id == offer_id)
                                  .values(operator_verdict=verdict))
            if not result.rowcount:
                return False
            conn.execute(insert(OfferEvent).values(
                offer_id=offer_id, event_type='operator_verdict', occurred_at=now,
                action=verdict or 'clear', reason=f'operator verdict: {verdict or "cleared"}'))
            return True

    def mark_delivery_inflight(self, offer_id: int) -> bool:
        """Tx 1 of the fail-closed delivery: pending -> review_inflight (approval committed already)."""
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            result = conn.execute(update(Offer).where(
                Offer.id == offer_id, Offer.review_status == 'approved',
                Offer.delivery_status == 'pending',
            ).values(delivery_status='review_inflight'))
            if not result.rowcount:
                return False
            conn.execute(insert(OfferEvent).values(
                offer_id=offer_id, event_type='delivery_inflight', occurred_at=now,
                stage='notify', action='deliver', reason='Slack delivery started'))
            return True

    def complete_delivery(self, offer_id: int, slack_ts: str) -> bool:
        """Tx 2 of the fail-closed delivery: review_inflight -> posted with Slack ts."""
        if not isinstance(slack_ts, str) or not slack_ts.strip():
            raise ValueError('slack_ts is required')
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            result = conn.execute(update(Offer).where(
                Offer.id == offer_id, Offer.delivery_status == 'review_inflight',
            ).values(delivery_status='posted', slack_ts=slack_ts))
            if not result.rowcount:
                return False
            conn.execute(insert(OfferEvent).values(
                offer_id=offer_id, event_type='delivered', occurred_at=now,
                stage='notify', action='deliver', reason='Slack post confirmed',
                details=slack_ts))
            return True

    def fail_delivery(self, offer_id: int, error: str) -> None:
        """Record a failed Slack attempt; the offer stays review_inflight (never double-posted)."""
        with self.engine.begin() as conn:
            now = _now(conn)
            conn.execute(insert(OfferEvent).values(
                offer_id=offer_id, event_type='delivery_failed', occurred_at=now,
                stage='notify', action='deliver', reason=error or 'delivery failed'))

    def pending_delivery(self, limit: int = 50, *, watcher_id: str | None = None):
        filters = [Offer.review_status == 'approved', Offer.delivery_status == 'pending',
                   ~exists(select(OfferEvent.id).where(OfferEvent.offer_id == Offer.id,
                                                       OfferEvent.event_type == 'legacy_snapshot'))]
        if watcher_id is not None:
            filters.append(Offer.watcher_id == watcher_id)
        with self.engine.connect() as conn:
            rows = conn.execute(select(Offer.__table__).where(*filters)
                                .order_by(Offer.id).limit(limit)).mappings().all()
        return [_record(row) for row in rows]

    def queue_depths(self):
        """Counts per (watcher_id, platform, queue status) for the Prometheus gauge.

        Offers mid-delivery are stored as review_status=approved with
        delivery_status=review_inflight; they are reported as review_inflight.
        """
        with self.engine.connect() as conn:
            rows = conn.execute(select(
                Offer.watcher_id, Offer.platform, Offer.review_status, Offer.delivery_status,
                func.count(Offer.id),
            ).group_by(Offer.watcher_id, Offer.platform, Offer.review_status,
                       Offer.delivery_status)).all()
        counts: dict[tuple[str, str, str], int] = {}
        for watcher, platform, status, delivery, count in rows:
            effective = 'review_inflight' if delivery == 'review_inflight' else status
            key = (watcher, platform, effective)
            counts[key] = counts.get(key, 0) + int(count)
        return [(watcher, platform, status, count)
                for (watcher, platform, status), count in sorted(counts.items())]

    def reconcile(self) -> dict:
        """Clear expired processing leases so stale claims can be reclaimed."""
        with self.engine.begin() as conn:
            if conn.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            now = _now(conn)
            result = conn.execute(update(Offer).where(
                Offer.lease_owner.is_not(None), Offer.lease_expires_at <= now,
                Offer.delivery_status == 'pending',
            ).values(lease_owner=None, lease_token=None, lease_expires_at=None,
                     processing_at=None))
            return {'leases_released': int(result.rowcount or 0)}
