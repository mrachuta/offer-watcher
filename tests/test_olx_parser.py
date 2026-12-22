import json
from pathlib import Path

import pytest

from offer_watcher.olx import OlxHtmlAdapter, parse_olx_saved_page

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests' / 'fixtures' / 'olx_saved.html'


def saved_page(state):
    encoded = json.dumps(state)
    return f'<html><script>window.__PRERENDERED_STATE__ = {json.dumps(encoded)};</script></html>'


def test_fixture_double_encoded_listing_parse_and_contact_exclusion():
    result = parse_olx_saved_page(FIXTURE.read_text(encoding='utf-8'))
    assert len(result.listings) == 12
    assert result.skipped_invalid_id == 1
    assert result.skipped_invalid_link == 1
    assert result.skipped_malformed == 1
    assert result.skipped == 3
    by_id = {listing.listing_id: listing for listing in result.listings}
    assert set(by_id) == {str(i) for i in range(101, 113)}
    assert by_id['101'].title == 'Posted within window'
    assert by_id['101'].price.kind == 'priced'
    assert by_id['101'].price.amount == 60
    assert by_id['101'].price.currency == 'PLN'
    assert by_id['102'].price.amount == '12.50'
    assert by_id['103'].price.kind == 'free'
    assert by_id['104'].price.kind == 'swap'
    assert all(listing.platform == 'olx' for listing in result.listings)
    rendered = repr(result.listings)
    assert 'SECRET CONTACT' not in rendered and 'SECRET USER' not in rendered
    assert 'SECRET-PHONE' not in rendered and 'SECRET-EMAIL' not in rendered
    assert result.listings[0].description and 'SECRET-DESC' in result.listings[0].description


def test_valid_empty_page_is_not_an_error():
    result = parse_olx_saved_page(saved_page({'listing': {'listing': {'ads': []}}}))
    assert result.listings == ()
    assert result.skipped == 0 and result.skipped_invalid_id == 0
    assert result.skipped_invalid_link == 0 and result.skipped_malformed == 0


def test_parser_skips_malformed_ids_and_links_with_counts():
    ads = [
        {'id': 10, 'title': 'ok int', 'url': 'https://www.olx.pl/d/oferta/10.html',
         'price': {'regularPrice': {'value': 10, 'currencyCode': 'PLN'}, 'free': False, 'exchange': False}},
        {'id': '42', 'title': 'ok str', 'url': 'https://olx.pl/d/oferta/42.html',
         'price': {'free': True, 'exchange': True, 'regularPrice': {'value': 10, 'currencyCode': 'PLN'}}},
        {'id': None, 'title': 'bad', 'url': 'https://www.olx.pl/d/oferta/id1.html'},
        {'id': '0', 'title': 'bad', 'url': 'https://www.olx.pl/d/oferta/id2.html'},
        {'id': -2, 'title': 'bad', 'url': 'https://www.olx.pl/d/oferta/id3.html'},
        {'id': 'abc', 'title': 'bad', 'url': 'https://www.olx.pl/d/oferta/id4.html'},
        {'id': True, 'title': 'bad', 'url': 'https://www.olx.pl/d/oferta/id5.html'},
        {'id': 1.5, 'title': 'bad', 'url': 'https://www.olx.pl/d/oferta/id6.html'},
        {'id': '', 'title': 'bad', 'url': 'https://www.olx.pl/d/oferta/id7.html'},
        {'id': 11, 'title': 'bad link', 'url': '/relative'},
        {'id': 12, 'title': 'bad link', 'url': 'javascript:alert(1)'},
        {'id': 13, 'title': 'bad link', 'url': 'https://user:pass@www.olx.pl/13'},
        {'id': 14, 'title': 'bad link', 'url': 'https://example.test/14'},
        {'id': 15, 'title': 'bad link', 'url': 'https://www.olx.pl/has space'},
        {'id': 16, 'title': 'bad link', 'url': 'http://[broken'},
        {'id': 17, 'title': 'bad link', 'url': 'https://evil.olx.pl/17'},
        {'id': 18, 'title': 'bad link', 'url': 'https://olx.pl.evil.test/18'},
        {'id': 19, 'title': 'bad link', 'url': 'https://www.olx.pl./19'},
        {'id': 20, 'title': 'bad link', 'url': 'https://user:pass@example.test/20'},
        'not a dict',
        None,
    ]
    result = parse_olx_saved_page(saved_page({'listing': {'listing': {'ads': ads}}}))
    assert [listing.listing_id for listing in result.listings] == ['10', '42']
    assert result.skipped_invalid_id == 7
    assert result.skipped_invalid_link == 10
    assert result.skipped_malformed == 2
    assert result.skipped == 19
    assert result.listings[1].price.kind == 'swap'


@pytest.mark.parametrize('html', [
    '<html><body>no state</body></html>',
    '<script>window.__PRERENDERED_STATE__ = {broken;</script>',
    '<script>window.__PRERENDERED_STATE__ = "not json";</script>',
    '<script>window.__PRERENDERED_STATE__ = "[]";</script>',
    saved_page([]),
    saved_page({}),
    saved_page({'listing': []}),
    saved_page({'listing': {}}),
    saved_page({'listing': {'listing': []}}),
    saved_page({'listing': {'listing': {}}}),
    saved_page({'listing': {'listing': {'ads': {}}}}),
    saved_page({'listing': {'listing': {'ads': None}}}),
])
def test_rejects_bad_page_shape(html):
    with pytest.raises(ValueError):
        parse_olx_saved_page(html)


def test_adapter_contract_is_generic():
    adapter = OlxHtmlAdapter()
    assert adapter.platform == 'olx'
    result = adapter.parse_saved_page(saved_page({'listing': {'listing': {'ads': []}}}))
    assert result.listings == ()
