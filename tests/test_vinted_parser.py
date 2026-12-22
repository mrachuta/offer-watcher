from decimal import Decimal
from pathlib import Path

import pytest

from offer_watcher.listings import ListingPrice
from offer_watcher.vinted import (
    VintedHtmlAdapter,
    VintedInterstitialError,
    VintedMalformedError,
    parse_vinted_saved_page,
)

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
CATALOG = FIXTURES / 'vinted_catalog_synthetic.html'
INTERSTITIAL = FIXTURES / 'vinted_interstitial_synthetic.html'


def test_synthetic_catalog_parses_bounded_cards_and_display_prices():
    result = parse_vinted_saved_page(CATALOG.read_text(encoding='utf-8'))
    assert result.skipped_invalid_id == 2
    assert result.skipped_invalid_link == 3
    assert result.skipped_malformed == 0
    assert [item.listing_id for item in result.listings] == [
        '111', '222', '333', '444', '555', '556',
    ]

    by_id = {item.listing_id: item for item in result.listings}
    assert all(item.platform == 'vinted' for item in result.listings)
    assert all(item.listing_url.startswith('https://www.vinted.pl/items/')
               for item in result.listings)
    assert by_id['111'].listing_url == 'https://www.vinted.pl/items/111'
    assert by_id['222'].listing_url == 'https://www.vinted.pl/items/222'
    assert by_id['333'].listing_url == 'https://www.vinted.pl/items/333'
    assert by_id['111'].title == 'LEGO Synthetic Castle 1001'
    assert by_id['222'].title == 'Plain title'
    assert by_id['333'].title is None
    assert all(item.posted_at is None and item.refreshed_at is None
               for item in result.listings)
    assert all(item.description is None and not hasattr(item, 'photo')
               for item in result.listings)

    assert by_id['111'].price == ListingPrice('priced', Decimal('12.50'), 'PLN')
    assert by_id['222'].price == ListingPrice('priced', Decimal('60.00'), 'PLN')
    assert by_id['333'].price == ListingPrice('priced', Decimal('1234.56'), 'PLN')
    assert by_id['444'].price == ListingPrice('priced', Decimal('60.00'), 'EUR')
    assert by_id['555'].price == ListingPrice('priced', Decimal('60.00'), 'DKK')
    assert by_id['556'].price == ListingPrice('unknown')


def test_price_parser_keeps_unknown_non_pln_and_invalid_values_distinct():
    def card(price_text):
        return (
            '<div data-testid="product-item-id-901">'
            '<a data-testid="product-item-id-901--overlay-link" href="/items/901">'
            '</a><span data-testid="product-item-id-901--price-text">'
            f'{price_text}</span></div>'
        )

    assert parse_vinted_saved_page(card('60,00&nbsp;PLN')).listings[0].price == \
        ListingPrice('priced', Decimal('60.00'), 'PLN')
    assert parse_vinted_saved_page(card('60,00 zł')).listings[0].price == \
        ListingPrice('priced', Decimal('60.00'), 'PLN')
    assert parse_vinted_saved_page(card('60,00 €')).listings[0].price == \
        ListingPrice('priced', Decimal('60.00'), 'EUR')
    for value in ('60,00', 'abc zł', '-5,00 zł', '60,00 zł extra', '1.2.3 zł', 'PLN'):
        price = parse_vinted_saved_page(card(value)).listings[0].price
        assert price == ListingPrice('unknown'), value


def test_links_require_matching_id_and_allowed_hosts_and_cards_need_price_element():
    def page(card_id, href, price: str | None = '10,00 zł'):
        price_span = ('' if price is None else
                      f'<span data-testid="product-item-id-{card_id}--price-text">{price}</span>')
        return (
            f'<div data-testid="product-item-id-{card_id}">'
            f'<a data-testid="product-item-id-{card_id}--overlay-link" href="{href}">x</a>'
            f'{price_span}</div>'
        )

    good = [
        ('101', '/items/101'), ('102', '/items/102-slug?x=1'),
        ('103', 'https://vinted.pl/items/103'), ('104', 'https://www.vinted.pl/items/104/'),
    ]
    for card_id, href in good:
        parsed = parse_vinted_saved_page(page(card_id, href))
        assert parsed.listings[0].listing_url == f'https://www.vinted.pl/items/{card_id}'

    bad = [
        ('105', 'https://vinted.com/items/105'),
        ('106', 'https://sub.www.vinted.pl/items/106'),
        ('107', 'http://user:pass@www.vinted.pl/items/107'),
        ('108', 'ftp://www.vinted.pl/items/108'),
        ('109', '//www.vinted.pl/items/109'),
        ('110', '/items/999-slug'),
        ('111', '/items/111#fragment'),
        ('112', 'https://www.vinted.pl/items/112bad'),
        ('113', 'https://www.vinted.pl/items/0113'),
        ('114', '/catalog/114'),
    ]
    for card_id, href in bad:
        parsed = parse_vinted_saved_page(page(card_id, href))
        assert parsed.listings == () and parsed.skipped_invalid_link == 1, (card_id, href)

    malformed = parse_vinted_saved_page(page('115', '/items/115', price=None))
    assert malformed.listings == () and malformed.skipped_malformed == 1


def test_interstitial_is_a_distinct_failure_not_an_empty_result():
    with pytest.raises(VintedInterstitialError) as exc:
        parse_vinted_saved_page(INTERSTITIAL.read_text(encoding='utf-8'))
    assert exc.value.reason == 'interstitial'
    assert 'session-refresh' in str(exc.value)


def test_malformed_or_zero_card_page_is_not_confirmed_empty():
    for text in ('', '<html><body>no catalog cards</body></html>',
                 '<div data-testid="grid-item">unrecognized card markup</div>'):
        with pytest.raises(VintedMalformedError) as exc:
            parse_vinted_saved_page(text)
        assert exc.value.reason == 'malformed'
        assert 'empty' in str(exc.value)

    with pytest.raises(VintedMalformedError):
        parse_vinted_saved_page(b'<html></html>')  # type: ignore[arg-type]


def test_adapter_seam_and_fixture_only_parse_saved_text():
    adapter = VintedHtmlAdapter()
    assert adapter.platform == 'vinted'
    result = adapter.parse_saved_page(CATALOG.read_text(encoding='utf-8'))
    assert result.listings and result.skipped == 5
    # No network is used: parsing the same text twice is deterministic and local.
    assert adapter.parse_saved_page(CATALOG.read_text(encoding='utf-8')) == result
