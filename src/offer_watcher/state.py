"""Database-backed scheduler locks, holds, rate-limit backoffs, and run summaries."""
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .sqlcompat import supports_returning
from .models import RuntimeState, ScrapeRun
from .repository import Repository, _now


class TickLockLost(RuntimeError):
    """The tick no longer owns the current, unexpired acquisition lock."""


def _parse_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value):
    return value.astimezone(timezone.utc).isoformat()


class RuntimeStore:
    def __init__(self, repository: Repository):
        self.engine = repository.engine

    def _begin(self, conn):
        if conn.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')

    def _get(self, conn, key, *, lock=False):
        statement = select(RuntimeState.value).where(RuntimeState.key == key)
        if lock and conn.dialect.name == 'postgresql':
            statement = statement.with_for_update()
        raw = conn.execute(statement).scalar_one_or_none()
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def _set(self, conn, key, payload, now):
        value = json.dumps(payload, ensure_ascii=True)
        factory = sqlite_insert if conn.dialect.name == 'sqlite' else pg_insert
        conn.execute(factory(RuntimeState).values(key=key, value=value, updated_at=now)
                     .on_conflict_do_update(index_elements=['key'],
                                            set_={'value': value, 'updated_at': now}))

    def _assert_lock(self, conn, watcher_id, owner, token, clock):
        """Require the exact live acquisition token before a scheduler write."""
        if not isinstance(owner, str) or not owner.strip() or not isinstance(token, str) or not token:
            raise ValueError('A lock owner and unique token are required for a fenced write')
        current = self._get(conn, f'tick_lock:{watcher_id}', lock=True)
        if (current is None or current.get('owner') != owner
                or current.get('token') != token):
            raise TickLockLost('Tick lock is no longer owned by this acquisition')
        expires = current.get('expires_at')
        if isinstance(expires, str):
            expires = _parse_time(expires)
        if not isinstance(expires, datetime) or expires <= clock:
            raise TickLockLost('Tick lock expired before the fenced write')
        return current

    @staticmethod
    def _validate_fence(fence_owner, fence_token):
        if (fence_owner is None) != (fence_token is None):
            raise ValueError('fence_owner and fence_token must be supplied together')

    def acquire_tick_lock_token(self, watcher_id, owner, ttl_seconds, *, now=None):
        if not isinstance(watcher_id, str) or not watcher_id.strip():
            raise ValueError('watcher_id is required')
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError('owner is required')
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
            raise ValueError('ttl_seconds must be a positive integer')
        key = f'tick_lock:{watcher_id}'
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            if isinstance(clock, datetime) and clock.tzinfo is None:
                raise ValueError('now must be timezone-aware')
            factory = sqlite_insert if conn.dialect.name == 'sqlite' else pg_insert
            for _ in range(3):
                # Create the row if missing without racing another worker
                # (PostgreSQL concurrent INSERTs previously raised UniqueViolation),
                # then lock the row for the check-and-update below.
                conn.execute(factory(RuntimeState).values(
                    key=key, value='{}', updated_at=clock).on_conflict_do_nothing(index_elements=['key']))
                current = self._get(conn, key, lock=True)
                if current is None:
                    # Another worker released/deleted the row between insert and lock.
                    continue
                expires = current.get('expires_at')
                if isinstance(expires, str):
                    expires = _parse_time(expires)
                if expires is not None and expires > clock:
                    return None
                token = str(uuid4())
                payload = {'owner': owner, 'token': token,
                           'expires_at': _iso(clock + timedelta(seconds=ttl_seconds))}
                conn.execute(update(RuntimeState).where(RuntimeState.key == key).values(
                    value=json.dumps(payload, ensure_ascii=True), updated_at=clock))
                return token
            return None

    def acquire_tick_lock(self, watcher_id, owner, ttl_seconds, *, now=None) -> bool:
        return self.acquire_tick_lock_token(watcher_id, owner, ttl_seconds, now=now) is not None

    def renew_tick_lock(self, watcher_id, owner, token, ttl_seconds, *, now=None) -> bool:
        """Extend an unexpired lock owned by this exact token; never revive an expired lock."""
        if not isinstance(watcher_id, str) or not watcher_id.strip():
            raise ValueError('watcher_id is required')
        if not isinstance(owner, str) or not owner.strip() or not isinstance(token, str) or not token:
            raise ValueError('owner and token are required')
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
            raise ValueError('ttl_seconds must be a positive integer')
        key = f'tick_lock:{watcher_id}'
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            current = self._get(conn, key, lock=True)
            if (current is None or current.get('owner') != owner
                    or current.get('token') != token):
                return False
            expires = current.get('expires_at')
            if isinstance(expires, str):
                expires = _parse_time(expires)
            if not isinstance(expires, datetime) or expires <= clock:
                return False
            payload = dict(current)
            payload['expires_at'] = _iso(clock + timedelta(seconds=ttl_seconds))
            self._set(conn, key, payload, clock)
            return True

    def tick_lock_owned(self, watcher_id, owner, token, *, now=None) -> bool:
        with self.engine.connect() as conn:
            clock = now or _now(conn)
            current = self._get(conn, f'tick_lock:{watcher_id}')
        if (current is None or current.get('owner') != owner
                or current.get('token') != token):
            return False
        expires = current.get('expires_at')
        if isinstance(expires, str):
            expires = _parse_time(expires)
        return isinstance(expires, datetime) and expires > clock

    def get_tick_lock(self, watcher_id):
        with self.engine.connect() as conn:
            return self._get(conn, f'tick_lock:{watcher_id}')

    def release_tick_lock(self, watcher_id, owner, token):
        if not isinstance(watcher_id, str) or not watcher_id.strip():
            raise ValueError('watcher_id is required')
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError('owner is required')
        if not isinstance(token, str) or not token:
            raise ValueError('A unique lock token is required to release the tick lock')
        key = f'tick_lock:{watcher_id}'
        with self.engine.begin() as conn:
            self._begin(conn)
            current = self._get(conn, key, lock=True)
            if (current is None or current.get('owner') != owner
                    or current.get('token') != token):
                return False
            conn.execute(delete(RuntimeState).where(RuntimeState.key == key))
            return True

    def set_hold(self, watcher_id, platform, reason, *, phase='search', status=None,
                 route='', now=None, fence_owner=None, fence_token=None):
        self._validate_fence(fence_owner, fence_token)
        key = f'hold:{watcher_id}:{platform}'
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            if fence_owner is not None:
                self._assert_lock(conn, watcher_id, fence_owner, fence_token, clock)
            payload = {'reason': reason, 'phase': phase, 'status': status,
                       'route': route, 'set_at': _iso(clock)}
            self._set(conn, key, payload, clock)
            return payload

    def get_hold(self, watcher_id, platform):
        key = f'hold:{watcher_id}:{platform}'
        with self.engine.connect() as conn:
            return self._get(conn, key)

    def clear_hold(self, watcher_id, platform):
        key = f'hold:{watcher_id}:{platform}'
        with self.engine.begin() as conn:
            self._begin(conn)
            current = self._get(conn, key)
            conn.execute(delete(RuntimeState).where(RuntimeState.key == key))
            return current is not None

    def set_backoff(self, watcher_id, platform, phase, until, *, reason='rate_limited',
                    status=None, route='', now=None, fence_owner=None, fence_token=None):
        if not isinstance(until, datetime) or until.tzinfo is None or until.utcoffset() is None:
            raise ValueError('until must be timezone-aware')
        self._validate_fence(fence_owner, fence_token)
        key = f'backoff:{watcher_id}:{platform}'
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            if fence_owner is not None:
                self._assert_lock(conn, watcher_id, fence_owner, fence_token, clock)
            payload = {'phase': phase, 'reason': reason, 'status': status, 'route': route,
                       'until': _iso(until), 'set_at': _iso(clock)}
            self._set(conn, key, payload, clock)
            return payload

    def get_backoff(self, watcher_id, platform, *, now=None) -> dict | None:
        key = f'backoff:{watcher_id}:{platform}'
        with self.engine.connect() as conn:
            clock = now or _now(conn)
            payload = self._get(conn, key)
        if not payload:
            return None
        try:
            until = _parse_time(payload.get('until'))
        except (TypeError, ValueError):
            return payload
        return payload if until > clock else None

    def clear_backoff(self, watcher_id, platform):
        key = f'backoff:{watcher_id}:{platform}'
        with self.engine.begin() as conn:
            self._begin(conn)
            current = self._get(conn, key)
            conn.execute(delete(RuntimeState).where(RuntimeState.key == key))
            return current is not None

    def set_next_run(self, watcher_id, platform, when, *, now=None,
                     fence_owner=None, fence_token=None):
        if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
            raise ValueError('when must be timezone-aware')
        self._validate_fence(fence_owner, fence_token)
        key = f'next_run:{watcher_id}:{platform}'
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            if fence_owner is not None:
                self._assert_lock(conn, watcher_id, fence_owner, fence_token, clock)
            self._set(conn, key, {'at': _iso(when)}, clock)

    def get_next_run(self, watcher_id, platform):
        key = f'next_run:{watcher_id}:{platform}'
        with self.engine.connect() as conn:
            payload = self._get(conn, key)
        if not payload or not isinstance(payload.get('at'), str):
            return None
        return _parse_time(payload['at'])

    def record_run(self, watcher_id, platform, started_at, finished_at, status, summary,
                   *, now=None, fence_owner=None, fence_token=None):
        if not isinstance(status, str) or not status:
            raise ValueError('A run status is required')
        self._validate_fence(fence_owner, fence_token)
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            if fence_owner is not None:
                self._assert_lock(conn, watcher_id, fence_owner, fence_token, clock)
            stmt = insert(ScrapeRun).values(
                watcher_id=watcher_id, platform=platform,
                started_at=started_at, finished_at=finished_at,
                status=status, summary=json.dumps(summary, ensure_ascii=True, sort_keys=True),
            )
            if supports_returning(conn):
                return conn.execute(stmt.returning(ScrapeRun.id)).scalar_one()
            # SQLite < 3.35: the insert and lastrowid read share this transaction.
            return conn.execute(stmt).lastrowid

    def finish_tick(self, watcher_id, platform, started_at, finished_at, status, summary,
                    when, *, now=None, fence_owner=None, fence_token=None):
        """Atomically fence the tick, write its next run time, and append its summary."""
        if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
            raise ValueError('when must be timezone-aware')
        if not isinstance(status, str) or not status:
            raise ValueError('A run status is required')
        self._validate_fence(fence_owner, fence_token)
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            if fence_owner is not None:
                self._assert_lock(conn, watcher_id, fence_owner, fence_token, clock)
            self._set(conn, f'next_run:{watcher_id}:{platform}', {'at': _iso(when)}, clock)
            stmt = insert(ScrapeRun).values(
                watcher_id=watcher_id, platform=platform,
                started_at=started_at, finished_at=finished_at,
                status=status, summary=json.dumps(summary, ensure_ascii=True, sort_keys=True),
            )
            if supports_returning(conn):
                return conn.execute(stmt.returning(ScrapeRun.id)).scalar_one()
            # SQLite < 3.35: the insert and lastrowid read share this transaction.
            return conn.execute(stmt).lastrowid

    def set_llm_backoff(self, model, until, *, reason='rate_limited', now=None):
        if not isinstance(model, str) or not model.strip():
            raise ValueError('model is required')
        if not isinstance(until, datetime) or until.tzinfo is None or until.utcoffset() is None:
            raise ValueError('until must be timezone-aware')
        key = f'llm_backoff:{model}'
        with self.engine.begin() as conn:
            self._begin(conn)
            clock = now or _now(conn)
            payload = {'until': _iso(until), 'reason': reason, 'set_at': _iso(clock)}
            self._set(conn, key, payload, clock)
            return payload

    def get_llm_backoff(self, model, *, now=None):
        key = f'llm_backoff:{model}'
        with self.engine.connect() as conn:
            clock = now or _now(conn)
            payload = self._get(conn, key)
        if not payload:
            return None
        try:
            until = _parse_time(payload.get('until'))
        except (TypeError, ValueError):
            return payload
        return payload if until > clock else None

    def clear_llm_backoff(self, model):
        key = f'llm_backoff:{model}'
        with self.engine.begin() as conn:
            self._begin(conn)
            current = self._get(conn, key)
            conn.execute(delete(RuntimeState).where(RuntimeState.key == key))
            return current is not None

    def latest_run(self, watcher_id, platform):
        with self.engine.connect() as conn:
            row = conn.execute(select(ScrapeRun).where(
                ScrapeRun.watcher_id == watcher_id, ScrapeRun.platform == platform
            ).order_by(ScrapeRun.id.desc()).limit(1)).mappings().first()
        return dict(row) if row else None
