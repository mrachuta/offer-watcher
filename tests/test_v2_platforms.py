import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from offer_watcher.platforms.base import (
    Blocked403Error, HtmlDriftError, PLATFORM_HOSTS, PlatformAdapter,
    SessionHoldError, DetailPlatform,
)
from offer_watcher.platforms.olx import OlxPlatform
from offer_watcher.platforms.vinted import VintedCycleBrowser, VintedPlatform
from offer_watcher.transports import BlockedError, HttpResult, SessionRefreshError, UnrecognizedPageError

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)


class FakePage:
    def __init__(self, url):
        self.url = url
        self.routes = []
        self.handlers = []
        self.settled_ms = 0
        self.closed = False

    def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    def on(self, event, handler):
        self.handlers.append((event, handler))

    def goto(self, url, wait_until=None, timeout=None):
        return types.SimpleNamespace(status=200, headers={'content-type': 'text/html'})

    def wait_for_timeout(self, ms):
        self.settled_ms = ms

    def content(self):
        return '<html>vinted catalog</html>'

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, record):
        self.record = record
        self.pages = []

    def new_page(self):
        page = FakePage('https://www.vinted.pl/catalog?search_text=x')
        self.pages.append(page)
        return page

    def close(self):
        self.record['context_closed'] += 1


class FakeChromium:
    def __init__(self, record):
        self.record = record

    def launch_persistent_context(self, path, **options):
        self.record['persistent_paths'].append(path)
        return FakeContext(self.record)

    def launch(self, **options):
        self.record['launches'] += 1
        return types.SimpleNamespace(new_context=lambda **o: FakeContext(self.record),
                                     close=lambda: self.record.update(browser_closed=self.record['browser_closed'] + 1))


class FakePlaywright:
    def __init__(self, record):
        self.record = record
        self.chromium = FakeChromium(record)


def install_fake_playwright(monkeypatch):
    record = {'persistent_paths': [], 'context_closed': 0, 'launches': 0,
              'browser_closed': 0, 'stops': 0}

    class Starter:
        def start(self):
            playwright = FakePlaywright(record)

            class PlaywrightHandle:
                chromium = playwright.chromium

                def stop(self):
                    record['stops'] += 1

            return PlaywrightHandle()

    module = types.ModuleType('playwright.sync_api')
    module.sync_playwright = lambda: Starter()
    package = types.ModuleType('playwright')
    package.sync_api = module
    monkeypatch.setitem(sys.modules, 'playwright', package)
    monkeypatch.setitem(sys.modules, 'playwright.sync_api', module)
    return record


def test_cycle_browser_opens_and_closes_per_cycle_with_persistent_profile(tmp_path, monkeypatch):
    record = install_fake_playwright(monkeypatch)
    profile = tmp_path / 'vinted-profile'
    browser = VintedCycleBrowser(profile_dir=profile, allowed_hosts=PLATFORM_HOSTS['vinted'],
                                 settle_ms=1500)
    assert not browser.is_open
    with browser:
        assert browser.is_open
        result = browser.fetch('https://www.vinted.pl/catalog?search_text=x')
        assert result.status == 200 and 'vinted' in result.body
        page = browser._context.pages[-1]
        assert page.settled_ms == 1500 and page.closed is True
    assert not browser.is_open
    assert record['persistent_paths'] == [str(profile)]
    assert profile.is_dir()
    assert record['context_closed'] == 1 and record['stops'] >= 1
    # Second cycle reuses the same on-disk profile directory (cookies persist there).
    with browser:
        browser.fetch('https://www.vinted.pl/catalog?search_text=y')
    assert record['persistent_paths'] == [str(profile), str(profile)]
    assert record['context_closed'] == 2
    with pytest.raises(Exception):
        browser.fetch('https://www.olx.pl/oferty/q-x/')


def test_typed_error_aliases_and_protocols():
    assert Blocked403Error is BlockedError
    assert SessionHoldError is SessionRefreshError
    assert HtmlDriftError is UnrecognizedPageError
    platform = OlxPlatform()
    assert isinstance(platform, PlatformAdapter)
    assert platform.platform == 'olx' and platform.allowed_hosts == frozenset(('olx.pl', 'www.olx.pl'))
    assert OlxPlatform in (OlxPlatform,)
    assert isinstance(VintedPlatform(), DetailPlatform)
    assert isinstance(VintedPlatform(), PlatformAdapter)


def test_platform_cycle_closed_on_vinted_403_hold_and_isolation(tmp_path):
    """A 403 hold on one watcher's platform does not block another watcher."""
    db = tmp_path / 'iso.db'
    url = f'sqlite:///{db}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    from offer_watcher.config import WatcherConfig
    from offer_watcher.repository import Repository
    from offer_watcher.scheduler import run_tick
    from offer_watcher.transports import FixtureTransport

    repo = Repository(url)
    base = {'enabled': True, 'platforms': {'vinted': {'interval_seconds': 900,
                                                      'queries': ['vintage lego']}}}

    class CycleFakeTransport:
        def __init__(self, status):
            self.status = status
            self.opened = 0
            self.closed = 0

        def open(self):
            self.opened += 1

        def close(self):
            self.closed += 1

        def fetch(self, url, *, timeout=30, max_bytes=4_000_000):
            return HttpResult(status=self.status, headers={}, body='blocked', final_url=url)

    try:
        blocked_transport = CycleFakeTransport(403)
        adapter = VintedPlatform(transport=blocked_transport)
        blocked = WatcherConfig.model_validate({**base, 'id': 'watcher-a'})
        result = run_tick(repo, blocked, 'vinted', now=NOW, adapter=adapter)
        assert result.status == 'held'
        assert blocked_transport.opened == 1 and blocked_transport.closed == 1
        assert repo.get_offer(1) is None
        from offer_watcher.state import RuntimeStore
        store = RuntimeStore(repo)
        assert store.get_hold('watcher-a', 'vinted')['reason'] == 'blocked_403'
        # watcher-b is untouched by watcher-a's hold and scrapes normally
        other = WatcherConfig.model_validate({**base, 'id': 'watcher-b'})
        transport = FixtureTransport.from_manifest(ROOT / 'tests/fixtures/tick_fixtures.json')
        other_result = run_tick(repo, other, 'vinted', now=NOW, transport=transport,
                                adapter=VintedPlatform(transport=transport))
        assert other_result.status == 'ok'
        assert store.get_hold('watcher-b', 'vinted') is None
        assert other_result.summary['searched'] == 1
    finally:
        repo.engine.dispose()


def test_each_watcher_gets_its_own_vinted_profile_dir(tmp_path, monkeypatch):
    from offer_watcher.config import WatcherConfig
    from offer_watcher.repository import Repository
    from offer_watcher.scheduler import run_tick
    db = tmp_path / 'profiles.db'
    url = f'sqlite:///{db}'
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', url)
    command.upgrade(cfg, 'head')
    repo = Repository(url)
    captured = []

    import offer_watcher.platforms as platforms_pkg
    real = platforms_pkg.build_platform_adapter

    class OkTransport:
        def fetch(self, url, *, timeout=30, max_bytes=4_000_000):
            return HttpResult(status=200, headers={}, body='<html></html>', final_url=url)

    def capture(platform, platform_cfg, *, transport=None, data_dir=None):
        captured.append((platform, data_dir))
        return real(platform, platform_cfg, transport=OkTransport(), data_dir=data_dir)

    monkeypatch.setattr(platforms_pkg, 'build_platform_adapter', capture)
    try:
        for ident in ('watcher-a', 'watcher-b'):
            watcher = WatcherConfig.model_validate({
                'id': ident, 'enabled': True,
                'platforms': {'vinted': {'interval_seconds': 900, 'queries': ['vintage lego']}}})
            try:
                run_tick(repo, watcher, 'vinted', now=NOW, data_dir=tmp_path / 'data')
            except Exception:
                pass
        assert captured == [('vinted', tmp_path / 'data' / 'watcher-a'),
                            ('vinted', tmp_path / 'data' / 'watcher-b')]
        from offer_watcher.platforms.vinted import VintedPlatform
        a = VintedPlatform(data_dir=tmp_path / 'data' / 'watcher-a')
        b = VintedPlatform(data_dir=tmp_path / 'data' / 'watcher-b')
        assert a.transport.profile_dir != b.transport.profile_dir
        assert a.transport.profile_dir == tmp_path / 'data' / 'watcher-a' / 'vinted-profile'
    finally:
        repo.engine.dispose()


def test_vinted_page_size_bounds_match_legacy_catalog_pages():
    # Production Vinted catalog pages were observed at ~4.3 MB (672 cards);
    # the legacy bound was 8 MiB and must not reject valid catalog HTML.
    import inspect
    from offer_watcher.transports import HttpResult
    from offer_watcher.vinted import VintedBrowserAdapter
    from offer_watcher.platforms.vinted import VintedCycleBrowser

    class Recorder:
        def __init__(self):
            self.calls = []
        def fetch(self, url, *, timeout=30, max_bytes=0):
            self.calls.append(max_bytes)
            return HttpResult(status=200, body='<html></html>', final_url=url)

    recorder = Recorder()
    adapter = VintedBrowserAdapter(transport=recorder)
    try:
        adapter.fetch_search('lego zestaw')
    except Exception:
        pass
    assert recorder.calls and recorder.calls[0] >= 8 * 1024 * 1024
    default = inspect.signature(VintedCycleBrowser.fetch).parameters['max_bytes'].default
    assert default >= 8 * 1024 * 1024
