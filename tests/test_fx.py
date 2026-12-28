from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from offer_watcher.fx import (
    NbpTable, FxUnavailable, load_nbp_table, quote_to_pln,
)


def table(payload):
    return NbpTable.from_mapping(payload)


def test_nbp_table_loads_export_and_converts_with_running_half_up():
    loaded = table({
        'effective_date': '2026-01-15', 'table': 'A',
        'rates': {'EUR': '4.4513', 'DKK': '0.5956'},
    })
    now = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
    quote = quote_to_pln(Decimal('10'), 'EUR', loaded, now)
    assert quote.pln == Decimal('44.51')
    assert quote.rate == Decimal('4.4513')
    assert quote.effective_date == date(2026, 1, 15)
    assert quote.evidence == 'NBP table A 2026-01-15'

    exact = quote_to_pln(Decimal('1'), 'DKK', loaded, now)
    assert exact.pln == Decimal('0.60')

    pln = quote_to_pln(Decimal('60'), 'PLN', loaded, now)
    assert pln.pln == Decimal('60') and pln.rate == Decimal('1')


def test_nbp_table_accepts_nbp_api_list_shape(tmp_path):
    path = tmp_path / 'nbp.json'
    path.write_text(
        '[{"table": "A", "effectiveDate": "2026-01-15", '
        '"rates": [{"code": "eur", "mid": 4.45}]}]', encoding='utf-8')
    loaded = load_nbp_table(path)
    assert loaded.rate('EUR') == Decimal('4.45')
    assert loaded.effective_date == date(2026, 1, 15)


def test_missing_unknown_stale_and_future_rates_do_not_fabricate_a_price():
    now = datetime(2026, 1, 20, 10, 0, tzinfo=timezone.utc)
    with pytest.raises(FxUnavailable, match='no source-dated NBP rate'):
        quote_to_pln(Decimal('10'), 'EUR', None, now)
    loaded = table({'effective_date': '2026-01-20', 'table': 'A',
                    'rates': {'EUR': '4.4'}})
    with pytest.raises(FxUnavailable, match='no source-dated NBP rate for GBP'):
        quote_to_pln(Decimal('10'), 'GBP', loaded, now)
    # 7 days old is still inside the default outdated bound; 8 days is stale.
    seven = table({'effective_date': '2026-01-13', 'table': 'A',
                   'rates': {'EUR': '4.4'}})
    assert quote_to_pln(Decimal('10'), 'EUR', seven, now).rate == Decimal('4.4')
    stale = table({'effective_date': '2026-01-12', 'table': 'A',
                   'rates': {'EUR': '4.4'}})
    with pytest.raises(FxUnavailable, match='stale'):
        quote_to_pln(Decimal('10'), 'EUR', stale, now)
    future = table({'effective_date': '2026-01-21', 'table': 'A',
                    'rates': {'EUR': '4.4'}})
    with pytest.raises(FxUnavailable, match='after verification time'):
        quote_to_pln(Decimal('10'), 'EUR', future, now)


@pytest.mark.parametrize('payload', [
    None, {}, {'rates': {}}, {'effective_date': '2026-01-15'},
    {'effective_date': 'bad', 'rates': {'EUR': '4.4'}},
    {'effective_date': '2026-01-15', 'rates': {'EUR': '-1'}},
    {'effective_date': '2026-01-15', 'rates': {'EUR': 'NaN'}},
])
def test_malformed_nbp_payloads_are_rejected(payload):
    with pytest.raises(ValueError):
        table(payload)


def test_quote_requires_aware_now():
    loaded = table({'effective_date': '2026-01-15', 'rates': {'EUR': '4.4'}})
    with pytest.raises(ValueError):
        quote_to_pln(Decimal('10'), 'EUR', loaded, datetime(2026, 1, 15, 10, 0))
