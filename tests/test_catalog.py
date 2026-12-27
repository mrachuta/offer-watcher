import csv
import gzip
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from offer_watcher.catalog import CatalogPolicy, load_catalog, load_catalog_dir
from offer_watcher.listings import ListingPrice, NormalizedListing
from offer_watcher.models import Offer, OfferEvent
from offer_watcher.prefilter import prefilter

ROOT = Path(__file__).resolve().parents[1]
CATALOG_DIR = ROOT / 'tests' / 'fixtures' / 'rebrickable'
CATALOG = load_catalog_dir(CATALOG_DIR).with_policy(CatalogPolicy(
    min_year=1994, max_year=2002,
    excluded_themes=('Technic', 'DUPLO', 'Alpha Team', 'Jack Stone')))
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=ZoneInfo('Europe/Warsaw'))
CLI_NOW = '2026-01-15T11:00:00Z'


def listing(title, listing_id='1'):
    return NormalizedListing(
        'olx', listing_id, title, f'https://www.olx.pl/d/oferta/{listing_id}.html',
        ListingPrice('priced', '10', 'PLN'), (NOW - timedelta(minutes=30)).isoformat(), None)


def result(title, catalog=CATALOG):
    return prefilter(listing(title), NOW, catalog=catalog)


def test_in_range_boundaries_modern_and_excluded_descendants():
    for title, set_num in (('LEGO 1001', '1001-1'), ('LEGO 1002', '1002-1'),
                           ('LEGO 1001-1', '1001-1'), ('LEGO Town Cutter', '6001-1')):
        outcome = result(title)
        assert outcome.verdict == 'pending_review'
        assert outcome.reason == f'prefilter passed; catalog match {set_num}'
        assert outcome.price_pln == 10 and outcome.freshness_source == 'posted'

    for title in ('LEGO 1003', 'LEGO 1004'):
        outcome = result(title)
        assert outcome.verdict == 'rejected'
        assert outcome.reason == 'catalog set outside 1994-2002 vintage range'
        assert outcome.price_pln is None

    for title in ('LEGO 2001', 'LEGO 2002', 'LEGO Technic 1001', 'LEGO Duplo 1001'):
        outcome = result(title)
        assert outcome.verdict == 'rejected'
        assert outcome.reason == 'catalog set in excluded theme'
    assert result('LEGO 1001 z częściami Technic').reason == 'prefilter passed; catalog match 1001-1'


def test_alpha_team_and_jack_stone_themes_and_descendants_are_excluded():
    from offer_watcher.catalog import Catalog, SetRecord, ThemeRecord
    catalog = Catalog([
        SetRecord('7001-1', 'Alpha Team Deep Sea Mission', 1998, '7'),
        SetRecord('7002-1', 'Alpha Team Deep Sea Sub', 1999, '8'),
        SetRecord('7101-1', 'Jack Stone Jet', 2001, '9'),
        SetRecord('1001-1', 'Start Castle', 1998, '1'),
    ], [
        ThemeRecord('1', 'Town', ''),
        ThemeRecord('7', 'Alpha Team', '1'),
        ThemeRecord('8', 'Alpha Team Deep Sea', '7'),
        ThemeRecord('9', 'Jack Stone', ''),
    ]).with_policy(CatalogPolicy(
        excluded_themes=('Technic', 'DUPLO', 'Alpha Team', 'Jack Stone')))
    for title in ('LEGO 7001', 'LEGO 7002', 'LEGO 7101',
                  'LEGO Alpha Team 7001', 'LEGO Jack Stone Jet'):
        outcome = result(title, catalog=catalog)
        assert outcome.verdict == 'rejected'
        assert outcome.reason == 'catalog set in excluded theme'
    assert result('LEGO 1001 + LEGO 7001', catalog=catalog).reason == 'prefilter passed; catalog match 1001-1'


def test_catalog_policy_is_read_from_watcher_configuration():
    from offer_watcher.config import WatcherConfig
    from offer_watcher.domains import get_domain

    def domain_for(params):
        watcher = WatcherConfig.model_validate({
            'id': 'w', 'domain': 'lego_vintage',
            'platforms': {'olx': {'interval_seconds': 60, 'queries': ['x']}},
            'rules': {'params': params},
        })
        return get_domain(watcher, load_catalog_dir(CATALOG_DIR))

    raw = load_catalog_dir(CATALOG_DIR)
    custom = domain_for({'min_year': 1994, 'max_year': 2002,
                         'excluded_themes': ['Castle']})
    assert custom.prefilter_card(listing('LEGO 1002'), NOW, catalog=raw).verdict == 'rejected'
    assert custom.prefilter_card(listing('LEGO 1002'), NOW,
                                  catalog=raw).reason == 'catalog set in excluded theme'
    # Technic is no longer excluded because the YAML list replaced the policy.
    assert custom.prefilter_card(listing('LEGO 2001'), NOW,
                                  catalog=raw).reason == 'prefilter passed; catalog match 2001-1'

    arbitrary = domain_for({'min_year': 1994, 'max_year': 2002,
                            'excluded_themes': ['Gear']})
    assert arbitrary.prefilter_card(listing('LEGO Gear 1001'), NOW,
                                    catalog=raw).reason == 'catalog set in excluded theme'
    # A catalog theme that is not currently excluded still anchors before a number.
    assert custom.prefilter_card(listing('LEGO Technic 500'), NOW,
                                  catalog=raw).reason == 'prefilter passed; catalog match 500-1'

    widened = domain_for({'min_year': 2003, 'max_year': 2003, 'excluded_themes': []})
    assert widened.prefilter_card(listing('LEGO 1004'), NOW,
                                  catalog=raw).reason == 'prefilter passed; catalog match 1004-1'
    assert widened.prefilter_card(listing('LEGO 1001'), NOW,
                                  catalog=raw).reason == 'catalog set outside 2003-2003 vintage range'


def test_generic_rules_keyword_lists_are_config_driven():
    from offer_watcher.config import WatcherConfig
    from offer_watcher.domains import get_domain
    watcher = WatcherConfig.model_validate({
        'id': 'g', 'domain': 'generic',
        'platforms': {'olx': {'interval_seconds': 60, 'queries': ['q']}},
        'rules': {'include': ['ksiazka'], 'exclude': ['zakazane'], 'params': {}},
    })
    domain = get_domain(watcher)
    assert domain.prefilter_card(listing('ksiazka kucharska'), NOW).verdict == 'pending_review'
    blocked = domain.prefilter_card(listing('ksiazka zakazane'), NOW)
    assert blocked.verdict == 'rejected' and 'blocked keyword: zakazane' in blocked.reason
    missing = domain.prefilter_card(listing('album foto'), NOW)
    assert missing.verdict == 'rejected' and missing.reason == 'no allowed keyword in title'


def test_ambiguous_and_mixed_listings_stay_pending_or_reject_only_all_out():
    assert result('LEGO 3001').verdict == 'pending_review'
    assert result('LEGO 3001').reason == 'prefilter passed; ambiguous catalog identity'
    assert result('LEGO 3001-1').reason == 'prefilter passed; catalog match 3001-1'
    assert result('LEGO 3001 Alpha Castle').reason == 'prefilter passed; catalog match 3001-1'
    assert result('LEGO 3001 Beta Castle').verdict == 'rejected'

    mixed = result('LEGO 1001 + LEGO 1004')
    assert mixed.verdict == 'pending_review'
    assert mixed.reason == 'prefilter passed; catalog match 1001-1'
    all_out = result('LEGO 1004 + LEGO 2001')
    assert all_out.verdict == 'rejected'
    assert all_out.reason == 'catalog set outside vintage policy (year and excluded theme)'
    ambiguous_mix = result('LEGO 1004 + LEGO 3001')
    assert ambiguous_mix.verdict == 'pending_review'
    assert ambiguous_mix.reason == 'prefilter passed; ambiguous catalog identity'


@pytest.mark.parametrize('title', [
    'LEGO 500 elementów', 'LEGO 1996 rok', 'LEGO z 1996 roku',
    'LEGO zestaw 4022 zł', 'LEGO 4022 pcs', 'LEGO 4022 part',
])
def test_numeric_quantity_price_date_and_non_set_contexts_are_not_identity(title):
    outcome = result(title)
    assert outcome.verdict == 'pending_review'
    assert outcome.reason == 'prefilter passed; catalog identity not confirmed'


@pytest.mark.parametrize('title', [
    'Instrukcja do LEGO 1004', 'LEGO 1004 puste pudełko', 'LEGO 1004 same figurki',
])
def test_unambiguous_accessory_only_contexts_are_rejected(title):
    outcome = result(title)
    assert outcome.verdict == 'rejected'
    assert outcome.reason == 'catalog listing is accessory-only'


def test_numeric_context_does_not_hide_another_valid_identifier():
    assert result('LEGO 1001, 1996 rok').reason == 'prefilter passed; catalog match 1001-1'
    assert result('LEGO 1001 z figurką').reason == 'prefilter passed; catalog match 1001-1'
    assert result('LEGO 4022 z 1996 roku').reason == 'prefilter passed; catalog match 4022-1'


def test_default_no_catalog_behavior_is_unchanged():
    outcome = prefilter(listing('LEGO 1004'), NOW)
    assert outcome.verdict == 'pending_review'
    assert outcome.reason == 'prefilter passed'
    accessory = prefilter(listing('LEGO 1001 box only'), NOW)
    assert accessory.verdict == 'pending_review'
    assert accessory.reason == 'prefilter passed'


@pytest.mark.parametrize('title', [
    'LEGO 1001 tylko pudełko',
    'LEGO 1001 samo pudełko',
    'LEGO 1001 puste pudełko',
    'LEGO 1001 box only',
    'LEGO 1001 only a box',
    'LEGO 1001 empty box',
    'LEGO 1001 pudełko i instrukcja',
    'LEGO 1001 – pudełko i instrukcja',
    'LEGO 1001 instrukcja',
    'LEGO 1001 instrukcja z 1996 roku',
    'Instrukcja do LEGO 1001',
    'LEGO 1001 tylko instrukcja',
    'LEGO 1001 manual only',
    'LEGO 1001 instructions only',
    'LEGO 1001 only instruction',
    'LEGO 1001 same figurki',
    'LEGO 1001 tylko minifigurki',
    'LEGO 1001 minifigs only',
    'LEGO 1001 only minifigures',
    'LEGO 1001 figurki i akcesoria',
    'LEGO 1001 same figurki, bez klocków',
    'LEGO 1001 only minifigs, no bricks',
    'LEGO 1001 na części',
    'LEGO 1001 na czesci',
    'LEGO 1001 for parts',
    'LEGO 1001 tylko części',
    'LEGO 1001 same części',
    'LEGO 1001 parts only',
    'LEGO 1001 części only',
    'LEGO 1001 – same figurki',
])
def test_explicit_box_manual_minifig_and_parts_only_offers_are_rejected(title):
    outcome = result(title)
    assert outcome.verdict == 'rejected'
    assert outcome.reason == 'catalog listing is accessory-only'


@pytest.mark.parametrize('title', [
    'LEGO 1001 z pudełkiem',
    'LEGO 1001 z pudełkiem i instrukcją',
    'LEGO 1001 w pudełku',
    'LEGO 1001 with box and instructions',
    'LEGO 1001 complete with instructions',
    'LEGO 1001 and instructions',
    'LEGO 1001 z figurką',
    'LEGO 1001 z minifigurkami',
    'LEGO 1001 + figurki',
    'LEGO 1001 + 2 figurki',
    'LEGO 1001 – 2 figurki',
    'LEGO 1001 z częściami Technic',
    'LEGO 1001 with extra parts',
    'LEGO 1001 – figurki w komplecie',
    'LEGO 1001 with box only',
    'LEGO 1001 z pudełkiem only',
    'LEGO 1001 nie tylko pudełko, klocki kompletne',
    'LEGO 1001 not only figures, klocki complete',
])
def test_construction_sets_mentioning_accessories_stay_matched(title):
    outcome = result(title)
    assert outcome.verdict == 'pending_review'
    assert outcome.reason == 'prefilter passed; catalog match 1001-1'


@pytest.mark.parametrize('title', [
    'LEGO 1001 niekompletny',
    'LEGO 1001 niekompletny, brakuje części',
    'LEGO 1001 bez pudełka',
    'LEGO 1001 brak pudełka',
    'LEGO 1001 no box',
    'LEGO 1001 bez instrukcji',
    'LEGO 1001 brak instrukcji',
    'LEGO 1001 no instructions',
    'LEGO 1001 missing instructions',
    'LEGO 1001 bez minifigurek',
    'LEGO 1001 brakuje jednej figurki',
    'LEGO 1001 z brakującymi częściami',
    'LEGO 1001 incomplete, missing pieces',
])
def test_incomplete_sets_are_not_misclassified_as_accessory_only(title):
    outcome = result(title)
    assert outcome.verdict == 'pending_review'
    assert outcome.reason == 'prefilter passed; catalog match 1001-1'


@pytest.mark.parametrize('title', [
    'LEGO 1001 nie tylko pudełko',
    'LEGO 1001 nie tylko figurki',
    'LEGO 1001 not only minifigs',
])
def test_negated_only_marker_is_not_accessory_only(title):
    outcome = result(title)
    assert outcome.verdict == 'pending_review'
    assert outcome.reason == 'prefilter passed; catalog match 1001-1'


def test_mixed_lots_and_fake_numeric_anchors_stay_conservative():
    both = result('LEGO 1001 + LEGO 1002')
    assert both.verdict == 'pending_review'
    assert both.reason == 'prefilter passed; catalog match 1001-1, 1002-1'
    assert result('LEGO 1001 + pudełko').reason == 'prefilter passed; catalog match 1001-1'
    assert result('LEGO 1001 + instrukcja').reason == 'prefilter passed; catalog match 1001-1'

    mixed_parts = result('LEGO 1001 + LEGO 1002, same figurki')
    assert mixed_parts.verdict == 'pending_review'
    assert mixed_parts.reason == 'prefilter passed; catalog identity not confirmed'

    assert result('LEGO 1001 – 500 części').reason == 'prefilter passed; catalog match 1001-1'
    assert result('LEGO 1001 – 1004 elementów').reason == 'prefilter passed; catalog match 1001-1'
    assert result('LEGO 500 części').reason == 'prefilter passed; catalog identity not confirmed'
    assert result('LEGO 1001, 1996, same figurki').reason == (
        'prefilter passed; catalog identity not confirmed')


def write_gz(path, rows):
    with gzip.open(path, 'wt', encoding='utf-8', newline='') as file:
        csv.writer(file).writerows(rows)


def make_catalog_dir(tmp_path, sets=None, themes=None):
    directory = tmp_path / 'catalog'
    directory.mkdir(parents=True)
    themes = themes or [['id', 'name', 'parent_id'], ['1', 'Town', '']]
    sets = sets or [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'Start Castle', '1994', '1']]
    write_gz(directory / 'themes.csv.gz', themes)
    write_gz(directory / 'sets.csv.gz', sets)
    return directory


def test_malformed_catalogs_fail_loudly(tmp_path):
    with pytest.raises(ValueError, match='not a directory'):
        load_catalog_dir(tmp_path / 'missing')
    only_sets = tmp_path / 'only_sets'
    only_sets.mkdir()
    write_gz(only_sets / 'sets.csv.gz', [['set_num', 'name', 'year', 'theme_id']])
    with pytest.raises(ValueError, match='not an existing file'):
        load_catalog_dir(only_sets)

    corrupt = make_catalog_dir(tmp_path / 'corrupt')
    (corrupt / 'sets.csv.gz').write_bytes(b'not gzip')
    with pytest.raises(ValueError, match='Unable to read catalog'):
        load_catalog_dir(corrupt)

    cases = [
        (
            [['set_num', 'name', 'year'], ['1001-1', 'Start', '1994']],
            [['id', 'name', 'parent_id'], ['1', 'Town', '']],
            'missing: theme_id',
        ),
        (
            [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'Start', 'abc', '1']],
            [['id', 'name', 'parent_id'], ['1', 'Town', '']],
            'invalid year',
        ),
        (
            [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'Start', '1994', '9']],
            [['id', 'name', 'parent_id'], ['1', 'Town', '']],
            'unknown theme_id',
        ),
        (
            [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'A', '1994', '1'],
             ['1001-1', 'B', '1995', '1']],
            [['id', 'name', 'parent_id'], ['1', 'Town', '']],
            'duplicate set_num',
        ),
        (
            [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'Start', '1994', '1']],
            [['id', 'name', 'parent_id'], ['1', 'Town', ''], ['1', 'Other', '']],
            'duplicate id',
        ),
        (
            [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'Start', '1994', '1']],
            [['id', 'name', 'parent_id'], ['1', 'Town', '9']],
            'missing parent',
        ),
        (
            [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'Start', '1994', '1']],
            [['id', 'name', 'parent_id'], ['1', 'Town', '2'], ['2', 'Other', '1']],
            'theme ancestry cycle',
        ),
        (
            [['set_num', 'name', 'year', 'theme_id'], ['1001-1', 'Start', '1994', '1']],
            [['id', 'name', 'parent_id'], ['1', 'Town', '1']],
            'self parent',
        ),
    ]
    for index, (sets, themes, message) in enumerate(cases):
        directory = make_catalog_dir(tmp_path / f'bad{index}', sets, themes)
        with pytest.raises(ValueError, match=message):
            load_catalog_dir(directory)


def migrate(path):
    cfg = Config(str(ROOT / 'alembic.ini'))
    cfg.set_main_option('script_location', str(ROOT / 'migrations'))
    cfg.set_main_option('sqlalchemy.url', f'sqlite:///{path}')
    command.upgrade(cfg, 'head')


def write_olx_page(path, ads):
    state = {'listing': {'listing': {'ads': ads}}}
    path.write_text('<script>window.__PRERENDERED_STATE__ = '
                    + json.dumps(json.dumps(state)) + ';</script>', encoding='utf-8')


def run_cli(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, 'argv', ['watcher', *argv])
    from offer_watcher.cli import main
    code = main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_catalog_end_to_end_to_scratch_queue_and_malformed_fails_before_ingest(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / 'scratch.db'
    migrate(db)
    titles = {
        201: 'LEGO 1001 Start Castle',
        202: 'LEGO 1002',
        203: 'LEGO 1004',
        204: 'LEGO 1001 + LEGO 1004',
        205: 'LEGO 3001',
        206: 'LEGO 500 elementów',
        207: 'LEGO 2001',
        208: 'LEGO 3001-2',
    }
    ads = [{
        'id': listing_id, 'title': title,
        'url': f'https://www.olx.pl/d/oferta/{listing_id}.html',
        'createdTime': '2026-01-15T10:30:00Z',
        'price': {'free': False, 'exchange': False,
                  'regularPrice': {'value': 10, 'currencyCode': 'PLN'}},
    } for listing_id, title in titles.items()]
    page = tmp_path / 'saved.html'
    write_olx_page(page, ads)

    bad_catalog = make_catalog_dir(tmp_path / 'badcatalog')
    (bad_catalog / 'sets.csv.gz').write_bytes(b'broken')
    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(page), '--database', str(db),
        '--now', CLI_NOW, '--catalog', str(bad_catalog),
    ])
    assert code == 1 and 'Unable to read catalog' in err
    with Session(create_engine(f'sqlite:///{db}')) as session:
        assert session.query(Offer).count() == 0
        assert session.query(OfferEvent).count() == 0

    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(page), '--database', str(db),
        '--watcher-id', 'custom', '--now', CLI_NOW, '--catalog', str(CATALOG_DIR),
    ])
    assert code == 0 and err == ''
    assert 'Parsed 8 listing(s); skipped 0 (invalid id: 0, invalid link: 0, malformed: 0).' in out
    assert 'Queued 6 pending_review; recorded 2 rejection(s); duplicates: 0.' in out

    expected = {
        '201': ('pending_review', 'prefilter passed; catalog match 1001-1'),
        '202': ('pending_review', 'prefilter passed; catalog match 1002-1'),
        '203': ('rejected', 'catalog set outside 1994-2002 vintage range'),
        '204': ('pending_review', 'prefilter passed; catalog match 1001-1'),
        '205': ('pending_review', 'prefilter passed; ambiguous catalog identity'),
        '206': ('pending_review', 'prefilter passed; catalog identity not confirmed'),
        '207': ('pending_review', 'prefilter passed; catalog match 2001-1'),
        '208': ('rejected', 'catalog set outside 1994-2002 vintage range'),
    }
    with Session(create_engine(f'sqlite:///{db}')) as session:
        offers = {row.listing_id: row for row in session.scalars(select(Offer))}
        events = list(session.scalars(select(OfferEvent)))
        assert set(offers) == set(expected)
        assert len(events) == len(expected)
        for listing_id, (verdict, reason) in expected.items():
            offer = offers[listing_id]
            assert (offer.review_status, offer.reason) == (verdict, reason)
            assert offer.delivery_status == 'pending' and offer.stage == 'prefilter'
        assert not any(row.review_status == 'approved' for row in offers.values())
        assert all(event.event_type == 'ingested' and event.stage == 'prefilter' for event in events)
        assert {event.offer_id: event.reason for event in events} == {
            offer.id: offer.reason for offer in offers.values()}
    create_engine(f'sqlite:///{db}').dispose()


def test_cli_persists_rejected_accessory_only_outcomes_and_keeps_uncertain_pending(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / 'scratch.db'
    migrate(db)
    titles = {
        301: 'LEGO 1001 box only',
        302: 'LEGO 1001 instructions only',
        303: 'LEGO 1001 minifigs only',
        304: 'LEGO 1001 parts only',
        305: 'LEGO 1001 + LEGO 1002, same figurki',
        306: 'LEGO 1001 bez pudełka',
        307: 'LEGO 1001 z pudełkiem i instrukcją',
    }
    ads = [{
        'id': listing_id, 'title': title,
        'url': f'https://www.olx.pl/d/oferta/{listing_id}.html',
        'createdTime': '2026-01-15T10:30:00Z',
        'price': {'free': False, 'exchange': False,
                  'regularPrice': {'value': 10, 'currencyCode': 'PLN'}},
    } for listing_id, title in titles.items()]
    page = tmp_path / 'saved.html'
    write_olx_page(page, ads)

    code, out, err = run_cli(monkeypatch, capsys, [
        'ingest-olx-html', str(page), '--database', str(db),
        '--watcher-id', 'custom', '--now', CLI_NOW, '--catalog', str(CATALOG_DIR),
    ])
    assert code == 0 and err == ''
    assert 'Queued 3 pending_review; recorded 4 rejection(s); duplicates: 0.' in out
    expected = {
        '301': ('rejected', 'catalog listing is accessory-only'),
        '302': ('rejected', 'catalog listing is accessory-only'),
        '303': ('rejected', 'catalog listing is accessory-only'),
        '304': ('rejected', 'catalog listing is accessory-only'),
        '305': ('pending_review', 'prefilter passed; catalog identity not confirmed'),
        '306': ('pending_review', 'prefilter passed; catalog match 1001-1'),
        '307': ('pending_review', 'prefilter passed; catalog match 1001-1'),
    }
    engine = create_engine(f'sqlite:///{db}')
    with Session(engine) as session:
        offers = {row.listing_id: row for row in session.scalars(select(Offer))}
        events = list(session.scalars(select(OfferEvent)))
        assert set(offers) == set(expected)
        assert len(events) == len(expected)
        for listing_id, (verdict, reason) in expected.items():
            offer = offers[listing_id]
            assert (offer.review_status, offer.reason) == (verdict, reason)
            assert offer.delivery_status == 'pending' and offer.stage == 'prefilter'
        assert not any(offer.review_status == 'approved' for offer in offers.values())
        assert all(event.event_type == 'ingested' and event.stage == 'prefilter'
                   for event in events)
        by_id = {offer.id: offer for offer in offers.values()}
        assert all(event.reason == by_id[event.offer_id].reason for event in events)
    engine.dispose()


def test_unanchored_set_number_after_name_words():
    from offer_watcher.catalog import Catalog, SetRecord, ThemeRecord
    catalog = Catalog([
        SetRecord('6815-1', 'Hovertron', 1996, '131'),
        SetRecord('4201-1', 'Loader and Dump Truck', 2012, '56'),
    ], [ThemeRecord('131', 'Space', ''), ThemeRecord('56', 'City', '1'), ThemeRecord('1', 'Town', '')])
    eligible = catalog.classify('Lego Space Exploriens Hovertron 6815')
    assert eligible.status == 'eligible' and eligible.set_nums == ('6815-1',)
    modern = catalog.classify('Lego city budowa 4201')
    assert modern.status == 'rejected' and modern.set_nums == ('4201-1',) and modern.reasons == ('year',)
    assert catalog.classify('LEGO 500 części').status == 'missing'
    assert catalog.classify('LEGO klocki 1000 elementów').status == 'missing'
