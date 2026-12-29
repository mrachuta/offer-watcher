"""Bounded, fixture-injectable scheduler tick for OLX and Vinted acquisition."""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import threading
import time

from .config import PlatformConfig, WatcherConfig
from .fx import DEFAULT_MAX_RATE_AGE_DAYS
from .ingestion import ingest_listings, ingest_vinted_cards
from .olx import OlxHttpAdapter
from .repository import Repository, StaleClaim
from .state import RuntimeStore, TickLockLost
from .transports import (
    AcquisitionError, BlockedError, ListingGoneError, RateLimitedError, SessionRefreshError,
    UnrecognizedPageError, UrllibHttpTransport, sanitize_route,
)
from .vinted import VintedBrowserAdapter
from .vinted_detail import VintedDetailInterstitialError, complete_vinted_detail

PLATFORMS = ('olx', 'vinted')
_ACTIVE_TICKS_GUARD = threading.Lock()
_ACTIVE_TICKS = set()


class TickLockGuard:
    """Renew/ownership helper for one acquisition; maps a caller clock to elapsed time."""

    def __init__(self, store, watcher_id, owner, token, ttl_seconds, now, real_start):
        self.store = store
        self.watcher_id = watcher_id
        self.owner = owner
        self.token = token
        self.ttl_seconds = ttl_seconds
        self.base_now = now
        self.real_start = real_start

    def clock(self):
        elapsed = datetime.now(timezone.utc) - self.real_start
        if elapsed < timedelta(0):
            elapsed = timedelta(0)
        return self.base_now + elapsed

    def renew(self):
        if not self.store.renew_tick_lock(
                self.watcher_id, self.owner, self.token, self.ttl_seconds, now=self.clock()):
            raise TickLockLost('Tick lock was lost or expired')
        return True

    def ensure(self):
        if not self.store.tick_lock_owned(
                self.watcher_id, self.owner, self.token, now=self.clock()):
            raise TickLockLost('Tick lock was lost or expired')
        return True


class _TickHeartbeat:
    """Renew the tick lock in the background so a blocked fetch cannot expire it."""

    def __init__(self, guard, ttl_seconds):
        self.guard = guard
        self.interval = max(0.1, ttl_seconds / 3.0)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name='offer-watcher-tick-heartbeat')

    def _loop(self):
        while not self._stop.wait(self.interval):
            try:
                self.guard.renew()
            except Exception:
                return

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=max(1.0, self.interval + 1.0))


@dataclass(frozen=True)
class TickResult:
    watcher_id: str
    platform: str
    status: str
    started_at: datetime
    finished_at: datetime
    summary: dict

    def as_dict(self):
        return {
            'watcher_id': self.watcher_id,
            'platform': self.platform,
            'status': self.status,
            'started_at': self.started_at.astimezone(timezone.utc).isoformat(),
            'finished_at': self.finished_at.astimezone(timezone.utc).isoformat(),
            'summary': self.summary,
        }


def _aware(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be a timezone-aware datetime')
    return now.astimezone(timezone.utc)


def _base_summary(watcher: WatcherConfig, platform_cfg: PlatformConfig, platform: str) -> dict:
    return {
        'watcher_id': watcher.id,
        'platform': platform,
        'searches_configured': len(platform_cfg.queries),
        'pages_per_search': platform_cfg.max_search_pages,
        'searched': 0,
        'parsed': 0,
        'skipped_invalid_id': 0,
        'skipped_invalid_link': 0,
        'skipped_malformed': 0,
        'queued': 0,
        'queued_triage': 0,
        'queued_detail': 0,
        'rejected': 0,
        'duplicates': 0,
        'details_claimed': 0,
        'details_fetched': 0,
        'details_pending_review': 0,
        'details_rejected': 0,
        'details_deferred': 0,
        'details_released': 0,
        'details_expired': 0,
        'failure': None,
        'phase': None,
        'http_status': None,
        'route': None,
        'hold_reason': None,
        'backoff_until': None,
    }


def _set_failure(summary, exc):
    summary['failure'] = exc.reason
    summary['phase'] = 'search'
    summary['http_status'] = exc.status if hasattr(exc, 'status') else None
    summary['route'] = exc.route if hasattr(exc, 'route') else ''
    summary['error_detail'] = str(exc)[:200]


def _rate_limit(store, watcher_id, platform, exc, platform_cfg, now, *, phase, summary, guard):
    default = (platform_cfg.detail_retry_after_default_seconds if phase == 'detail'
               else platform_cfg.retry_after_default_seconds)
    delay = exc.retry_after if exc.retry_after and exc.retry_after > 0 else default
    until = now + timedelta(seconds=delay)
    store.set_backoff(watcher_id, platform, phase, until, reason='rate_limited',
                      status=exc.status, route=exc.route, now=guard.clock(),
                      fence_owner=guard.owner, fence_token=guard.token)
    summary['failure'] = exc.reason
    summary['phase'] = phase
    summary['http_status'] = exc.status
    summary['route'] = exc.route
    summary['backoff_until'] = until.isoformat()
    return until


def _hold(store, watcher_id, platform, exc, now, *, phase, summary, guard):
    reason = exc.reason if isinstance(exc, (BlockedError, SessionRefreshError)) else getattr(exc, 'reason', 'blocked')
    payload = store.set_hold(watcher_id, platform, reason, phase=phase,
                             status=getattr(exc, 'status', None),
                             route=getattr(exc, 'route', ''), now=guard.clock(),
                             fence_owner=guard.owner, fence_token=guard.token)
    summary['failure'] = reason
    summary['phase'] = phase
    summary['http_status'] = getattr(exc, 'status', None)
    summary['route'] = getattr(exc, 'route', '')
    summary['hold_reason'] = reason
    return payload


def _price_cap(watcher, platform_cfg) -> Decimal:
    buffer = Decimal(str(getattr(platform_cfg, 'price_buffer_pln', 0) or 0))
    return watcher.price_cap() + buffer


def _collect_olx(adapter, watcher, platform_cfg, now, summary, guard):
    listings = []
    pause = float(getattr(platform_cfg, 'search_interval_seconds', 0) or 0)
    position = 0
    for query in platform_cfg.queries:
        for page in range(1, platform_cfg.max_search_pages + 1):
            if position and pause > 0:
                time.sleep(pause)
            position += 1
            guard.renew()
            parsed = adapter.fetch_search(query, page, now=now)
            summary['searched'] += 1
            summary['parsed'] += len(parsed.listings)
            summary['skipped_invalid_id'] += parsed.skipped_invalid_id
            summary['skipped_invalid_link'] += parsed.skipped_invalid_link
            summary['skipped_malformed'] += parsed.skipped_malformed
            listings.extend(parsed.listings)
    return listings


def _collect_vinted(adapter, watcher, platform_cfg, now, summary, guard):
    listings = []
    pause = float(getattr(platform_cfg, 'search_interval_seconds', 0) or 0)
    position = 0
    for query in platform_cfg.queries:
        for page in range(1, platform_cfg.max_search_pages + 1):
            if position and pause > 0:
                time.sleep(pause)  # legacy Vinted pacing between search queries (anti-bot)
            position += 1
            guard.renew()
            parsed = adapter.fetch_search(query, page, now=now)
            summary['searched'] += 1
            summary['parsed'] += len(parsed.listings)
            summary['skipped_invalid_id'] += parsed.skipped_invalid_id
            summary['skipped_invalid_link'] += parsed.skipped_invalid_link
            summary['skipped_malformed'] += parsed.skipped_malformed
            listings.extend(parsed.listings)
    return listings


def _run_olx(repository, store, watcher, platform_cfg, adapter, now, catalog, summary, guard,
             domain=None):
    try:
        listings = _collect_olx(adapter, watcher, platform_cfg, now, summary, guard)
    except BlockedError as exc:
        _hold(store, watcher.id, 'olx', exc, now, phase='search', summary=summary, guard=guard)
        return 'held'
    except SessionRefreshError as exc:
        _hold(store, watcher.id, 'olx', exc, now, phase='search', summary=summary, guard=guard)
        return 'held'
    except RateLimitedError as exc:
        _rate_limit(store, watcher.id, 'olx', exc, platform_cfg, now, phase='search',
                    summary=summary, guard=guard)
        return 'rate_limited'
    except AcquisitionError as exc:
        _set_failure(summary, exc)
        return 'failed'
    guard.renew()
    ingested = ingest_listings(
        repository, listings, watcher.id, now, _price_cap(watcher, platform_cfg),
        skipped_invalid_id=summary['skipped_invalid_id'],
        skipped_invalid_link=summary['skipped_invalid_link'],
        skipped_malformed=summary['skipped_malformed'],
        catalog=catalog,
        day_hours=watcher.day_window_hours(),
        night_hours=watcher.night_window_hours(),
        domain=domain,
    )
    summary['queued'] = ingested.queued
    summary['rejected'] = ingested.rejected
    summary['duplicates'] = ingested.duplicates
    summary['parsed'] = ingested.parsed
    return 'ok'


def _safe_release(repository, claim) -> bool:
    try:
        repository.release_claim(claim)
        return True
    except StaleClaim:
        return False


def _run_vinted(repository, store, watcher, platform_cfg, adapter, now, catalog,
                fx, summary, guard, domain=None, max_rate_age_days=None):
    """Open one Chromium context per scrape cycle and always close it afterwards."""
    opener = getattr(adapter, 'open_cycle', None)
    closer = getattr(adapter, 'close_cycle', None)
    if callable(opener):
        try:
            opener()
        except AcquisitionError as exc:
            _set_failure(summary, exc)
            return 'failed'
    try:
        return _run_vinted_body(repository, store, watcher, platform_cfg, adapter, now,
                                catalog, fx, summary, guard, domain=domain,
                                max_rate_age_days=max_rate_age_days)
    finally:
        if callable(closer):
            try:
                closer()
            except Exception:
                pass


def _run_vinted_body(repository, store, watcher, platform_cfg, adapter, now, catalog,
                     fx, summary, guard, domain=None, max_rate_age_days=None):
    try:
        listings = _collect_vinted(adapter, watcher, platform_cfg, now, summary, guard)
    except BlockedError as exc:
        _hold(store, watcher.id, 'vinted', exc, now, phase='search', summary=summary, guard=guard)
        return 'held'
    except SessionRefreshError as exc:
        _hold(store, watcher.id, 'vinted', exc, now, phase='search', summary=summary, guard=guard)
        return 'held'
    except RateLimitedError as exc:
        _rate_limit(store, watcher.id, 'vinted', exc, platform_cfg, now, phase='search',
                    summary=summary, guard=guard)
        return 'rate_limited'
    except AcquisitionError as exc:
        _set_failure(summary, exc)
        return 'failed'
    guard.renew()
    cards = ingest_vinted_cards(
        repository, listings, watcher.id,
        skipped_invalid_id=summary['skipped_invalid_id'],
        skipped_invalid_link=summary['skipped_invalid_link'],
        skipped_malformed=summary['skipped_malformed'],
        domain=domain, now=now,
    )
    summary['parsed'] = cards.parsed
    summary['queued_detail'] = cards.queued_detail
    summary['queued_triage'] = cards.queued_triage
    summary['queued'] = cards.queued
    summary['duplicates'] = cards.duplicates
    summary['rejected'] = cards.rejected

    max_age_hours = getattr(platform_cfg, 'detail_max_age_hours', 24)
    cutoff = now - timedelta(hours=max_age_hours)
    summary['details_expired'] = repository.expire_aged_needs_detail(
        watcher.id, 'vinted', cutoff,
        reason=f'detail verification skipped: older than {max_age_hours}h; freshness expired')
    if platform_cfg.max_detail_fetches <= 0:
        return 'ok'
    owner = f'scheduler:{watcher.id}:vinted:detail'
    lease_seconds = max(60, math.ceil(platform_cfg.request_timeout_seconds) + 30)
    for _ in range(platform_cfg.max_detail_fetches):
        guard.renew()
        claims = repository.claim(
            'needs_detail', owner, 1, lease_seconds,
            watcher_id=watcher.id, platform='vinted', newest_first=True)
        if not claims:
            break
        claim = claims[0]
        summary['details_claimed'] += 1
        try:
            try:
                record = repository.claimed_offer(claim)
                if record.watcher_id != watcher.id or record.platform != 'vinted':
                    if _safe_release(repository, claim):
                        summary['details_released'] += 1
                    continue
                guard.renew()
                response = adapter.fetch_detail(record.listing_id, now=now)
            except StaleClaim:
                # An expired/replaced lease is never allowed to fetch or decide.
                summary['details_released'] += 1
                continue
            except BlockedError as exc:
                if _safe_release(repository, claim):
                    summary['details_released'] += 1
                _hold(store, watcher.id, 'vinted', exc, now, phase='detail', summary=summary, guard=guard)
                return 'held'
            except SessionRefreshError as exc:
                if _safe_release(repository, claim):
                    summary['details_released'] += 1
                _hold(store, watcher.id, 'vinted', exc, now, phase='detail', summary=summary, guard=guard)
                return 'held'
            except RateLimitedError as exc:
                if _safe_release(repository, claim):
                    summary['details_released'] += 1
                _rate_limit(store, watcher.id, 'vinted', exc, platform_cfg, now, phase='detail',
                            summary=summary, guard=guard)
                return 'rate_limited'
            except ListingGoneError as exc:
                try:
                    repository.complete(
                        claim, 'rejected',
                        f'detail verification failed: Vinted listing is gone (HTTP {exc.status})',
                        action='detail',
                        metadata={'detail_fetch': {'status': exc.status, 'route': exc.route}})
                except StaleClaim:
                    summary['details_released'] += 1
                    continue
                summary['details_rejected'] += 1
                continue
            except AcquisitionError as exc:
                status_suffix = f', HTTP {exc.status}' if exc.status else ''
                try:
                    repository.record_detail_incomplete(
                        claim, f'detail fetch failed ({exc.reason}{status_suffix})',
                        retry_after_seconds=platform_cfg.detail_retry_delay_seconds)
                except StaleClaim:
                    summary['details_released'] += 1
                    continue
                summary['details_deferred'] += 1
                summary['failure'] = exc.reason
                summary['phase'] = 'detail'
                summary['http_status'] = exc.status
                summary['route'] = exc.route
                continue
            summary['details_fetched'] += 1
            try:
                detail_catalog = catalog
                resolver = getattr(domain, 'catalog_view', None)
                if callable(resolver):
                    detail_catalog = resolver(catalog)
                result = complete_vinted_detail(
                    repository, claim, response.body, now, _price_cap(watcher, platform_cfg),
                    catalog=detail_catalog, fx=fx,
                    max_rate_age_days=max_rate_age_days or DEFAULT_MAX_RATE_AGE_DAYS,
                    day_hours=watcher.day_window_hours(),
                    night_hours=watcher.night_window_hours(),
                    retry_after_seconds=platform_cfg.detail_retry_delay_seconds,
                    raise_interstitial=True,
                    max_attempts=getattr(platform_cfg, 'detail_max_attempts', 3),
                )
            except VintedDetailInterstitialError as exc:
                if _safe_release(repository, claim):
                    summary['details_released'] += 1
                error = SessionRefreshError(
                    'Vinted detail returned the session-refresh interstitial',
                    status=response.status, route=sanitize_route(response.final_url))
                _hold(store, watcher.id, 'vinted', error, now, phase='detail', summary=summary, guard=guard)
                return 'held'
            except StaleClaim:
                summary['details_released'] += 1
                continue
            if result.verdict == 'pending_review':
                summary['details_pending_review'] += 1
            elif result.verdict == 'rejected':
                summary['details_rejected'] += 1
            else:
                summary['details_deferred'] += 1
        finally:
            # A claim is only held for one fetch.  If anything unexpected happens,
            # release the current claim; already completed/released claims are no-ops.
            _safe_release(repository, claim)
    return 'ok'


def _default_lock_ttl(platform_cfg):
    """Lease length derived from the per-request timeout, with a safety margin."""
    return max(60, math.ceil(float(platform_cfg.request_timeout_seconds) * 2) + 30)


def run_tick(repository: Repository, watcher: WatcherConfig, platform: str, *, now: datetime,
             adapter=None, transport=None, catalog=None, fx=None, owner='scheduler',
             force=False, tick_lock_seconds: int | None = None, domain=None,
             data_dir=None, max_rate_age_days=None) -> TickResult:
    """Run one bounded tick for one configured platform.

    The tick lock is renewed by a background heartbeat while work is in flight,
    checked before every external fetch, and required by every scheduling-state
    write in its own transaction.  Holds and rate-limit backoffs always stop the
    tick, including ``force``; ``force`` bypasses only the configured interval.
    """
    if platform not in PLATFORMS:
        raise ValueError('platform must be olx or vinted')
    if platform not in watcher.platforms:
        raise ValueError(f'platform {platform!r} is not configured for watcher {watcher.id!r}')
    now = _aware(now)
    platform_cfg = watcher.platforms[platform]
    store = RuntimeStore(repository)
    summary = _base_summary(watcher, platform_cfg, platform)
    lock_ttl = _default_lock_ttl(platform_cfg) if tick_lock_seconds is None else tick_lock_seconds

    active_key = f'{watcher.id}:{platform}'
    with _ACTIVE_TICKS_GUARD:
        if active_key in _ACTIVE_TICKS:
            return TickResult(watcher.id, platform, 'overlapping_tick', now, now,
                              {'reason': 'overlapping_tick'})
        _ACTIVE_TICKS.add(active_key)
    lock_token = None
    heartbeat = None
    try:
        real_start = datetime.now(timezone.utc)
        lock_token = store.acquire_tick_lock_token(watcher.id, owner, lock_ttl, now=now)
        if not lock_token:
            return TickResult(watcher.id, platform, 'overlapping_tick', now, now,
                              {'reason': 'overlapping_tick'})
        guard = TickLockGuard(store, watcher.id, owner, lock_token, lock_ttl, now, real_start)
        heartbeat = _TickHeartbeat(guard, lock_ttl)
        heartbeat.start()
        try:
            try:
                hold = store.get_hold(watcher.id, platform)
                if hold is not None:
                    summary['failure'] = hold.get('reason')
                    summary['phase'] = hold.get('phase')
                    summary['route'] = hold.get('route')
                    summary['hold_reason'] = hold.get('reason')
                    store.record_run(watcher.id, platform, now, now, 'held', summary,
                                     now=guard.clock(), fence_owner=owner, fence_token=lock_token)
                    return TickResult(watcher.id, platform, 'held', now, now, summary)
                backoff = store.get_backoff(watcher.id, platform, now=now)
                if backoff is not None:
                    summary['failure'] = backoff.get('reason')
                    summary['phase'] = backoff.get('phase')
                    summary['route'] = backoff.get('route')
                    summary['backoff_until'] = backoff.get('until')
                    store.record_run(watcher.id, platform, now, now, 'rate_limited', summary,
                                     now=guard.clock(), fence_owner=owner, fence_token=lock_token)
                    return TickResult(watcher.id, platform, 'rate_limited', now, now, summary)
                next_run = store.get_next_run(watcher.id, platform)
                if next_run is not None and now < next_run and not force:
                    return TickResult(watcher.id, platform, 'not_due', now, now,
                                      {'next_run': next_run.isoformat()})
                if adapter is None:
                    from .platforms import build_platform_adapter
                    adapter_data = Path(data_dir) / watcher.id if data_dir else None
                    adapter = build_platform_adapter(platform, platform_cfg, transport=transport,
                                                     data_dir=adapter_data)
                if platform == 'olx':
                    status = _run_olx(repository, store, watcher, platform_cfg,
                                      adapter, now, catalog, summary, guard, domain=domain)
                else:
                    status = _run_vinted(repository, store, watcher, platform_cfg,
                                         adapter, now, catalog, fx, summary, guard, domain=domain,
                                         max_rate_age_days=max_rate_age_days)
                store.finish_tick(
                    watcher.id, platform, now, now, status, summary,
                    now + timedelta(seconds=platform_cfg.interval_seconds),
                    now=guard.clock(), fence_owner=owner, fence_token=lock_token)
                return TickResult(watcher.id, platform, status, now, now, summary)
            except TickLockLost:
                summary['failure'] = 'lock_lost'
                summary['phase'] = 'lock'
                return TickResult(watcher.id, platform, 'lock_lost', now, now, summary)
        finally:
            heartbeat.stop()
    finally:
        if lock_token:
            store.release_tick_lock(watcher.id, owner, lock_token)
        with _ACTIVE_TICKS_GUARD:
            _ACTIVE_TICKS.discard(active_key)
