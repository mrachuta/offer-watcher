"""Source-dated NBP Table A rates for explicit non-PLN asking prices.

No network fetch is performed here.  A caller supplies an operator-provided
NBP export (or a cached JSON file in the same shape as the legacy ``vinted-fx``
cache).  Missing, malformed, stale, or future-dated rates never produce a
fabricated PLN amount.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

_LOG = logging.getLogger('offer_watcher.fx')
WARSAW = ZoneInfo('Europe/Warsaw')
DEFAULT_MAX_RATE_AGE_DAYS = 7
DEFAULT_NBP_MAX_AGE_SECONDS = 6 * 3600
DEFAULT_NBP_MAX_CACHE_AGE_SECONDS = 7 * 86400


class FxUnavailable(ValueError):
    """A non-PLN amount that cannot be converted from source-dated evidence."""


@dataclass(frozen=True)
class NbpTable:
    effective_date: date
    table: str
    rates: dict[str, Decimal]

    @classmethod
    def from_mapping(cls, payload):
        if isinstance(payload, list) and payload:
            payload = payload[0]
        if not isinstance(payload, dict):
            raise ValueError('NBP export must be a JSON object or Table A list')
        raw_rates = payload.get('rates')
        effective = payload.get('effective_date', payload.get('effectiveDate'))
        if isinstance(raw_rates, dict):
            rates = {}
            for code, value in raw_rates.items():
                rates[str(code).upper()] = _positive_decimal(value, f'rate for {code}')
        elif isinstance(raw_rates, list):
            rates = {}
            for row in raw_rates:
                if not isinstance(row, dict) or not isinstance(row.get('code'), str):
                    raise ValueError('Malformed NBP rate row')
                rates[row['code'].upper()] = _positive_decimal(row.get('mid'), f"rate for {row['code']}")
        else:
            raise ValueError('NBP export is missing rates')
        if not rates:
            raise ValueError('NBP export has no rates')
        if not isinstance(effective, str) or not effective.strip():
            raise ValueError('NBP export is missing an effective date')
        try:
            parsed_date = date.fromisoformat(effective.strip())
        except ValueError as exc:
            raise ValueError('NBP effective date is malformed') from exc
        table = str(payload.get('table') or 'A').strip() or 'A'
        return cls(parsed_date, table, rates)

    def rate(self, currency):
        return self.rates.get((currency or '').upper())


@dataclass(frozen=True)
class FxQuote:
    pln: Decimal
    rate: Decimal
    effective_date: date
    table: str

    @property
    def evidence(self) -> str:
        return f'NBP table {self.table} {self.effective_date.isoformat()}'


def _positive_decimal(value, label):
    if isinstance(value, bool):
        raise ValueError(f'Malformed {label}')
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f'Malformed {label}') from None
    if not amount.is_finite() or amount <= 0:
        raise ValueError(f'Malformed {label}')
    return amount


def load_nbp_table(path) -> NbpTable:
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'Unable to read NBP table export: {path}') from exc
    return NbpTable.from_mapping(payload)


NBP_TABLE_A_URL = 'https://api.nbp.pl/api/exchangerates/tables/A/?format=json'


def download_nbp_table(target, *, url: str = NBP_TABLE_A_URL, timeout: float = 30) -> bool:
    """Fetch NBP Table A JSON into ``target`` atomically; returns False on any error."""
    import urllib.request
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.part')
    try:
        request = urllib.request.Request(url, headers={'Accept': 'application/json',
                                                       'User-Agent': 'Offer-Watcher/0.1'})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(1 << 20)
        NbpTable.from_mapping(json.loads(data.decode('utf-8')))  # validate before replacing
        tmp.write_bytes(data)
        tmp.replace(target)
        return True
    except Exception as exc:
        _LOG.warning('NBP Table A refresh failed from %s: %s: %s', url,
                     type(exc).__name__, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def ensure_nbp_table(data_dir, *, max_age_seconds: int = DEFAULT_NBP_MAX_AGE_SECONDS,
                     max_cache_age_seconds: int = DEFAULT_NBP_MAX_CACHE_AGE_SECONDS,
                     fetcher=None, now=None):
    """Load the NBP Table A export from data_dir, refreshing it when stale.

    The cache is refreshed at most every ``max_age_seconds`` (default 6 h).  A
    cache not successfully refreshed for more than ``max_cache_age_seconds``
    (default 7 days) is treated as outdated.  Returns an ``NbpTable`` or
    ``None`` (missing/stale table means non-PLN offers stay unresolved in
    needs_detail; no rate is ever fabricated).  Troubles are logged at warning
    level so non-PLN stalls are visible in pod logs.
    """
    if not data_dir:
        _LOG.warning('NBP FX cache directory is not configured; non-PLN offers stay needs_detail')
        return None
    directory = Path(data_dir) / 'fx'
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / 'nbp_table_a.json'
    import time
    current = time.time() if now is None else float(now)
    stale = (not target.is_file()
             or current - target.stat().st_mtime > max_age_seconds)
    if stale:
        downloader = fetcher or download_nbp_table
        try:
            result = downloader(target)
            if result is False:
                _LOG.warning('NBP Table A refresh did not succeed for %s; cached table may be reused only while fresh', target)
        except Exception as exc:
            _LOG.warning('NBP Table A refresh failed for %s: %s: %s', target,
                         type(exc).__name__, exc)
    if not target.is_file():
        _LOG.warning('NBP Table A cache is missing at %s; non-PLN offers stay needs_detail', target)
        return None
    cache_age = current - target.stat().st_mtime
    if cache_age > max_cache_age_seconds:
        _LOG.warning(
            'NBP Table A cache at %s is outdated: last successful refresh was %.1f days ago '
            '(limit %.1f days); non-PLN offers stay needs_detail',
            target, cache_age / 86400, max_cache_age_seconds / 86400)
        return None
    try:
        return load_nbp_table(target)
    except ValueError as exc:
        _LOG.warning('NBP Table A cache is unreadable at %s: %s; non-PLN offers stay needs_detail',
                     target, exc)
        return None


def quote_to_pln(amount, currency, table: NbpTable | None, now: datetime, *,
                 max_age_days: int = DEFAULT_MAX_RATE_AGE_DAYS) -> FxQuote:
    """Convert an explicit amount using a source-dated NBP rate.

    Raises ``FxUnavailable`` when no usable source-dated rate exists; the caller
    must keep the evidence unresolved rather than inventing a price.
    """
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be a timezone-aware datetime')
    if isinstance(max_age_days, bool) or not isinstance(max_age_days, int) or max_age_days < 0:
        raise ValueError('max_age_days must be a non-negative integer')
    code = (currency or '').upper()
    if code == 'PLN':
        return FxQuote(amount, Decimal('1'), now.astimezone(WARSAW).date(), 'PLN')
    if table is None:
        raise FxUnavailable(f'no source-dated NBP rate for {code or "unknown currency"}; no conversion performed')
    rate = table.rate(code)
    if rate is None:
        raise FxUnavailable(f'no source-dated NBP rate for {code}; no conversion performed')
    today = now.astimezone(WARSAW).date()
    if table.effective_date > today:
        raise FxUnavailable(
            f'NBP rate effective {table.effective_date.isoformat()} is after verification time; '
            'no conversion performed')
    age = (today - table.effective_date).days
    if age > max_age_days:
        raise FxUnavailable(
            f'NBP rate effective {table.effective_date.isoformat()} is stale '
            f'({age} days old, limit {max_age_days}); no conversion performed')
    try:
        total = Decimal(str(amount)) * rate
    except (InvalidOperation, ValueError, TypeError):
        raise FxUnavailable('detail price evidence is ambiguous; no conversion performed') from None
    if not total.is_finite() or total < 0:
        raise FxUnavailable('invalid amount; no conversion performed')
    pln = total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return FxQuote(pln, rate, table.effective_date, table.table)
