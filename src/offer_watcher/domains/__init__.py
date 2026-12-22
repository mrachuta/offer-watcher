"""Domain plugins and their factory."""
from decimal import Decimal

from .base import (
    BaseDomain, CardDecision, DomainPlugin, DomainPrompt, ReviewVerdict,
    TriageVerdict,
)
from .generic import GenericDomain
from .lego_vintage import LegoVintageDomain


def get_domain(watcher, catalog=None):
    """Build the domain plugin named in watcher YAML (no Python change per watcher)."""
    name = getattr(watcher, 'domain', 'lego_vintage')
    if name == 'lego_vintage':
        params = dict(getattr(watcher.rules, 'params', {}) or {})
        return LegoVintageDomain(
            max_price=watcher.price_cap(),
            day_hours=watcher.day_window_hours(),
            night_hours=watcher.night_window_hours(),
            excluded_themes=params.get('excluded_themes') or ('Technic', 'DUPLO'),
            min_year=int(params.get('min_year', 1994)),
            max_year=int(params.get('max_year', 2002)),
            catalog=catalog,
            unconfirmed_min_confidence=float(params.get('unconfirmed_min_confidence', 0.9)),
        )
    if name == 'generic':
        return GenericDomain(watcher)
    raise ValueError(f'unknown domain: {name}')


__all__ = [
    'BaseDomain', 'CardDecision', 'DomainPlugin', 'DomainPrompt', 'GenericDomain',
    'LegoVintageDomain', 'ReviewVerdict', 'TriageVerdict', 'get_domain',
]
