from datetime import datetime, timezone
import json

import pytest

from offer_watcher.transports import (
    FixtureMissingError, FixtureTransport, HttpResult, PlaywrightBrowserTransport,
    TransportError, UnexpectedHostError, UrllibHttpTransport, _BoundedRedirectHandler,
    parse_retry_after, sanitize_route,
)


def test_fixture_transport_reads_manifest_and_body_files(tmp_path):
    body = tmp_path / 'page.html'
    body.write_text('<html>fixture</html>', encoding='utf-8')
    manifest = tmp_path / 'fixtures.json'
    manifest.write_text(json.dumps({'responses': {
        'https://www.olx.pl/oferty/q-a/?x=1': {'status': 200, 'body_file': 'page.html',
                                               'headers': {'Retry-After': '5'}},
        'https://www.vinted.pl/catalog?search_text=a': {'status': 429, 'body': 'slow down'},
    }}), encoding='utf-8')
    transport = FixtureTransport.from_manifest(manifest)
    first = transport.fetch('https://www.olx.pl/oferty/q-a/?x=1')
    assert first == HttpResult(200, {'retry-after': '5'}, '<html>fixture</html>',
                               'https://www.olx.pl/oferty/q-a/?x=1')
    second = transport.fetch('https://www.vinted.pl/catalog?search_text=a')
    assert second.status == 429 and second.body == 'slow down'
    with pytest.raises(FixtureMissingError):
        transport.fetch('https://example.test/missing')
    with pytest.raises(TransportError):
        transport.fetch('https://www.olx.pl/oferty/q-a/?x=1', max_bytes=2)


def test_retry_after_accepts_seconds_and_http_date():
    now = datetime(2026, 1, 15, 11, 0, tzinfo=timezone.utc)
    assert parse_retry_after('120', now) == 120
    assert parse_retry_after('Thu, 15 Jan 2026 11:02:00 GMT', now) == 120
    assert parse_retry_after('bad', now) is None
    assert parse_retry_after('', now) is None
    assert parse_retry_after('Thu, 15 Jan 2026 10:00:00 GMT', now) == 0


def test_sanitize_route_drops_query_and_slug():
    route = sanitize_route('https://www.vinted.pl/items/12345-secret-slug?token=x')
    assert route == 'https://www.vinted.pl/items/{item_id}'
    assert sanitize_route('not-a-url') == ''


def test_offhost_initial_request_and_redirect_are_blocked_before_network():
    from urllib.request import Request

    transport = UrllibHttpTransport(allowed_hosts=('www.olx.pl', 'olx.pl'))
    with pytest.raises(UnexpectedHostError):
        transport.fetch('https://evil.example/redirect-target')
    with pytest.raises(UnexpectedHostError):
        PlaywrightBrowserTransport(allowed_hosts=('www.vinted.pl',)).fetch(
            'https://evil.example/redirect-target')

    handler = _BoundedRedirectHandler(('www.olx.pl',))
    with pytest.raises(UnexpectedHostError):
        handler.redirect_request(
            Request('https://www.olx.pl/oferty/q-a/'), None, 302, 'Found', {},
            'https://evil.example/steal')
    same_host = handler.redirect_request(
        Request('https://www.olx.pl/oferty/q-a/'), None, 302, 'Found', {},
        'https://www.olx.pl/session-refresh')
    assert same_host.full_url == 'https://www.olx.pl/session-refresh'
