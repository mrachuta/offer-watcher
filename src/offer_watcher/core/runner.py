"""Role-based runner: web, reviewer, notifier and per-platform scraper threads.

FastAPI/uvicorn runs on the main thread; every scraper role gets its own
dedicated single worker thread because sync Playwright/Pillow/DB/LLM calls must
never block the web event loop.
"""
from datetime import datetime, timezone
import logging
from pathlib import Path
import threading
import time
import urllib.request

from .llm import LiteLLMClient
from .metrics import default_metrics
from .pipeline import run_notifier, run_review, run_triage
from ..domains import get_domain
from ..notifiers import build_notifier
from ..repository import Repository
from ..scheduler import run_tick
from ..state import RuntimeStore

_LOG = logging.getLogger('offer_watcher.runner')
ROLES = ('scraper:olx', 'scraper:vinted', 'reviewer', 'notifier', 'web')
CATALOG_FILES = ('sets.csv.gz', 'themes.csv.gz')
CATALOG_URL = 'https://cdn.rebrickable.com/media/downloads/'


def parse_roles(spec: str | None) -> list[str]:
    if spec is None or spec.strip() in ('', 'all'):
        return list(ROLES)
    roles = []
    for raw in spec.split(','):
        name = raw.strip()
        if not name:
            continue
        if name == 'all':
            return list(ROLES)
        if name not in ROLES:
            raise ValueError(f'unknown role: {name} (allowed: all, {", ".join(ROLES)})')
        if name not in roles:
            roles.append(name)
    if not roles:
        raise ValueError('at least one role is required')
    return roles


def _download_catalog(directory: Path, filename: str, timeout: float = 60,
                      base_url: str = CATALOG_URL):
    target = directory / filename
    tmp = directory / (filename + '.part')
    url = base_url.rstrip('/') + '/' + filename
    request = urllib.request.Request(url,
                                     headers={'User-Agent': 'Offer-Watcher/0.1'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            with tmp.open('wb') as handle:
                while chunk := response.read(1 << 16):
                    handle.write(chunk)
        tmp.replace(target)
        return True
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def ensure_catalog(data_dir, *, max_age_seconds: int = 86400, downloader=_download_catalog, now=None):
    """Load the Rebrickable CSV cache from data_dir, refreshing stale files daily.

    Returns a loaded catalog, or ``None`` when no complete cache can be obtained
    (the watcher then runs without catalog matching instead of failing).
    """
    if not data_dir:
        return None
    directory = Path(data_dir) / 'rebrickable'
    directory.mkdir(parents=True, exist_ok=True)
    current = now or time.time()
    for filename in CATALOG_FILES:
        target = directory / filename
        stale = (not target.is_file()
                 or current - target.stat().st_mtime > max_age_seconds)
        if stale and downloader is not None:
            downloader(directory, filename)
    if all((directory / name).is_file() for name in CATALOG_FILES):
        from ..catalog import load_catalog_dir
        try:
            return load_catalog_dir(directory)
        except ValueError:
            return None
    return None


def _load_fx(app_cfg):
    path = getattr(app_cfg.fx, 'file', None)
    if not path:
        return None
    try:
        from ..fx import load_nbp_table
        return load_nbp_table(Path(path))
    except Exception as exc:
        _LOG.warning('Unable to load configured NBP FX file %s: %s: %s; '
                     'non-PLN offers stay needs_detail',
                     path, type(exc).__name__, exc)
        return None


class RoleRunner:
    """Owns the worker threads for the selected roles."""

    def __init__(self, app_cfg, watchers, roles, *, repository=None, llm=None,
                 metrics=None, poll_seconds: float = 15.0, tick_sleep_seconds: float = 5.0,
                 downloader=_download_catalog, web_app_factory=None, fx_downloader=None):
        self.app_cfg = app_cfg
        self.watchers = list(watchers)
        self.roles = parse_roles(','.join(roles) if isinstance(roles, (list, tuple)) else roles)
        self.repository = repository or Repository(app_cfg.database_url)
        self.metrics = metrics or default_metrics()
        self.poll_seconds = poll_seconds
        self.tick_sleep_seconds = tick_sleep_seconds
        self.downloader = downloader
        self.fx_downloader = fx_downloader
        self.web_app_factory = web_app_factory
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._llm = llm
        self._server = None
        self._catalog = None
        self._catalog_checked_at = None
        self._fx = None
        self._fx_checked_at = None
        self._refresh_lock = threading.RLock()

    # -- helpers ----------------------------------------------------------
    @property
    def enabled_watchers(self):
        return [w for w in self.watchers if w.enabled]

    def _client(self):
        if self._llm is None:
            cfg = self.app_cfg.litellm
            if not cfg.api_key:
                return None
            self._llm = LiteLLMClient(cfg.base_url, cfg.api_key, timeout=cfg.timeout_seconds,
                                       ca_bundle_path=cfg.ca_bundle_path)
        return self._llm

    def _catalog_for(self):
        cfg = getattr(self.app_cfg, 'catalog', None)
        max_age = getattr(cfg, 'max_age_seconds', 86400)
        now = time.time()
        with self._refresh_lock:
            last = getattr(self, '_catalog_checked_at', None)
            if self._catalog is not None and last is not None and now - last < max_age:
                return self._catalog
            downloader = self.downloader
            if downloader is _download_catalog:
                base_url = getattr(cfg, 'url', CATALOG_URL)
                timeout = getattr(cfg, 'timeout_seconds', 60)

                def downloader(directory, filename, *, _base=base_url, _timeout=timeout):
                    return _download_catalog(directory, filename, timeout=_timeout,
                                             base_url=_base)
            self._catalog = ensure_catalog(
                self.app_cfg.data_dir or None, max_age_seconds=max_age,
                downloader=downloader, now=now)
            self._catalog_checked_at = now
            return self._catalog

    def _fx_for(self):
        """Configured NBP export file, else a 6-hour-refreshed cache under data_dir."""
        from ..fx import (DEFAULT_MAX_RATE_AGE_DAYS, DEFAULT_NBP_MAX_AGE_SECONDS,
                          WARSAW, ensure_nbp_table)
        now = datetime.now(timezone.utc)
        now_ts = now.timestamp()
        with self._refresh_lock:
            if (self._fx_checked_at is not None
                    and now_ts - self._fx_checked_at < DEFAULT_NBP_MAX_AGE_SECONDS):
                return self._fx
            configured = getattr(self.app_cfg.fx, 'file', None)
            if configured:
                self._fx = _load_fx(self.app_cfg)
            else:
                self._fx = ensure_nbp_table(self.app_cfg.data_dir or None,
                                            fetcher=self.fx_downloader, now=now_ts)
            self._fx_checked_at = now_ts
            max_days = getattr(self.app_cfg.fx, 'max_age_days', DEFAULT_MAX_RATE_AGE_DAYS)
            if self._fx is None:
                _LOG.warning('FX unavailable; non-PLN offers will stay needs_detail until an NBP table refresh succeeds')
            else:
                today = now.astimezone(WARSAW).date()
                age = (today - self._fx.effective_date).days
                if self._fx.effective_date > today:
                    _LOG.warning(
                        'FX table effective %s is after current date %s; non-PLN offers will stay needs_detail',
                        self._fx.effective_date.isoformat(), today.isoformat())
                elif age > max_days:
                    _LOG.warning(
                        'FX table effective %s is %s days old (limit %s); non-PLN offers will stay needs_detail '
                        'until an NBP table refresh succeeds',
                        self._fx.effective_date.isoformat(), age, max_days)
            return self._fx

    # -- thread bodies ----------------------------------------------------
    def _scraper_loop(self, watcher, platform):
        cfg = watcher.platforms[platform]
        store = RuntimeStore(self.repository)
        while not self._stop.is_set():
            started = time.monotonic()
            now = datetime.now(timezone.utc)
            domain = get_domain(watcher, self._catalog_for())
            try:
                result = run_tick(
                    self.repository, watcher, platform, now=now,
                    catalog=self._catalog_for(), fx=self._fx_for(), domain=domain,
                    max_rate_age_days=getattr(self.app_cfg.fx, 'max_age_days', 7),
                    owner=f'runner:{watcher.id}:{platform}', data_dir=self.app_cfg.data_dir)
            except Exception as exc:  # keep the loop alive; surface the error type
                _LOG.warning('scrape %s/%s raised %s: %s', watcher.id, platform,
                             type(exc).__name__, exc)
                self.metrics.scrape_errors.labels(watcher=watcher.id, platform=platform,
                                                  error_type=type(exc).__name__).inc()
                self._sleep(cfg.interval_seconds)
                continue
            summary = result.summary or {}
            _LOG.info('scrape %s/%s status=%s searched=%s parsed=%s queued=%s rejected=%s '
                      'details_fetched=%s failure=%s detail=%s', watcher.id, platform, result.status,
                      summary.get('searched'), summary.get('parsed'), summary.get('queued'),
                      summary.get('rejected'), summary.get('details_fetched'), summary.get('failure'),
                      summary.get('error_detail'))
            if result.status == 'overlapping_tick':
                self._sleep(max(30.0, self.tick_sleep_seconds))
                continue
            self.metrics.scrapes_total.labels(watcher=watcher.id, platform=platform,
                                              status=result.status).inc()
            self.metrics.scrape_duration.labels(watcher=watcher.id, platform=platform).observe(
                time.monotonic() - started)
            if summary.get('failure'):
                error_type = str(summary.get('failure'))[:40]
                self.metrics.scrape_errors.labels(watcher=watcher.id, platform=platform,
                                                  error_type=error_type).inc()
            parsed = int(summary.get('parsed') or 0)
            if parsed:
                self.metrics.listings_fetched.labels(watcher=watcher.id, platform=platform).inc(parsed)
            fetched = int(summary.get('details_fetched') or 0)
            if fetched:
                self.metrics.detail_fetches.labels(watcher=watcher.id, platform=platform).inc(fetched)
            rejected = int(summary.get('rejected') or 0)
            if rejected:
                self.metrics.offers_filtered.labels(watcher=watcher.id, platform=platform,
                                                    verdict='rejected').inc(rejected)
            queued = int(summary.get('queued') or 0)
            if queued:
                self.metrics.offers_filtered.labels(watcher=watcher.id, platform=platform,
                                                    verdict='queued').inc(queued)
            try:
                self.metrics.observe_queue(self.repository.queue_depths())
            except Exception:
                pass
            next_run = store.get_next_run(watcher.id, platform)
            wait = cfg.interval_seconds
            if next_run is not None:
                wait = max(self.tick_sleep_seconds, (next_run - datetime.now(timezone.utc)).total_seconds())
            self._sleep(min(wait, cfg.interval_seconds))

    def _reviewer_loop(self):
        while not self._stop.is_set():
            llm = self._client()
            if llm is not None:
                catalog = self._catalog_for()
                for watcher in self.enabled_watchers:
                    domain = get_domain(watcher, catalog)
                    try:
                        triage = run_triage(self.repository, watcher, llm, domain, metrics=self.metrics)
                        review = run_review(self.repository, watcher, llm, domain, metrics=self.metrics)
                        if triage.claimed or review.claimed:
                            _LOG.info('review %s triage=%s review=%s', watcher.id,
                                      triage.as_dict(), review.as_dict())
                        self.metrics.observe_queue(self.repository.queue_depths())
                    except Exception as exc:
                        _LOG.warning('review loop %s raised %s: %s', watcher.id,
                                     type(exc).__name__, exc)
            self._sleep(self.poll_seconds)

    def _notifier_loop(self):
        while not self._stop.is_set():
            catalog = self._catalog_for()
            for watcher in self.enabled_watchers:
                try:
                    notifier = build_notifier(watcher.notifier)
                    domain = get_domain(watcher, catalog)
                    delivered = run_notifier(self.repository, watcher, notifier, domain,
                                             metrics=self.metrics)
                    if delivered.claimed:
                        _LOG.info('notify %s %s', watcher.id, delivered.as_dict())
                    self.metrics.observe_queue(self.repository.queue_depths())
                except Exception as exc:
                    _LOG.warning('notifier loop %s raised %s: %s', watcher.id,
                                 type(exc).__name__, exc)
            self._sleep(self.poll_seconds)

    def _web_loop(self):
        import uvicorn
        from ..web import create_app
        factory = self.web_app_factory or (lambda: create_app(
            self.app_cfg.database_url, metrics=self.metrics, service=self))
        config = uvicorn.Config(factory(), host=self.app_cfg.web.host,
                                port=self.app_cfg.web.port, log_level='info')
        self._server = uvicorn.Server(config)
        self._server.run()

    def _sleep(self, seconds):
        self._stop.wait(max(0.0, float(seconds)))

    # -- lifecycle --------------------------------------------------------
    def start(self):
        """Spawn one thread per selected role (web role runs uvicorn)."""
        for role in self.roles:
            if role == 'web':
                target, name, args = self._web_loop, 'offer-watcher-web', ()
            elif role == 'reviewer':
                target, name, args = self._reviewer_loop, 'offer-watcher-reviewer', ()
            elif role == 'notifier':
                target, name, args = self._notifier_loop, 'offer-watcher-notifier', ()
            elif role.startswith('scraper:'):
                platform = role.split(':', 1)[1]
                if platform not in ('olx', 'vinted'):
                    raise ValueError(f'unknown scraper platform: {platform}')
                for watcher in self.enabled_watchers:
                    if platform not in watcher.platforms:
                        continue
                    thread = threading.Thread(
                        target=self._scraper_loop, args=(watcher, platform), daemon=True,
                        name=f'offer-watcher-{watcher.id}-{platform}')
                    thread.start()
                    self._threads.append(thread)
                continue
            else:
                raise ValueError(f'unknown role: {role}')
            thread = threading.Thread(target=target, args=args, daemon=True, name=name)
            thread.start()
            self._threads.append(thread)
        return self

    def _stop_timeout(self):
        """Grace window: at least one full LiteLLM timeout plus headroom."""
        return max(60.0, float(getattr(self.app_cfg.litellm, 'timeout_seconds', 120)) + 15.0)

    def stop(self, timeout=None):
        self._stop.set()
        if self._server is not None:
            self._server.should_exit = True
        join_timeout = self._stop_timeout() if timeout is None else timeout
        deadline = time.monotonic() + join_timeout
        alive = []
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                alive.append(thread.name)
        if alive:
            import logging
            logging.getLogger('offer_watcher.runner').warning(
                'workers still running after %ss: %s', join_timeout, alive)
        if self._llm is not None:
            try:
                self._llm.close()
            except Exception:
                pass
        try:
            self.repository.engine.dispose()
        except Exception:
            pass

    def run_forever(self, *, install_signals: bool = True):
        """Start all roles and block until SIGTERM/SIGINT (graceful stop)."""
        import signal
        if install_signals:
            def _handler(signum, _frame):
                self._stop.set()
            signal.signal(signal.SIGTERM, _handler)
            signal.signal(signal.SIGINT, _handler)
        self.start()
        try:
            while not self._stop.wait(0.5):
                pass
        finally:
            self.stop()
        return 0
