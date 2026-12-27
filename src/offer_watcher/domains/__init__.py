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
        params = watcher.lego_params()
        allow_keywords, block_keywords = watcher.keyword_rules
        return LegoVintageDomain(
            max_price=watcher.price_cap(),
            day_hours=watcher.day_window_hours(),
            night_hours=watcher.night_window_hours(),
            excluded_themes=params.excluded_themes,
            min_year=params.min_year,
            max_year=params.max_year,
            catalog=catalog,
            unconfirmed_min_confidence=params.unconfirmed_min_confidence,
            triage_prompt=watcher.ai.step1_triage.prompt,
            review_prompt=watcher.ai.step2_review.prompt,
            allow_keywords=allow_keywords,
            block_keywords=block_keywords,
            apparel_brands=params.apparel_brands,
            suspicious_title_tokens=params.suspicious_title_tokens,
        )
    if name == 'generic':
        return GenericDomain(watcher)
    raise ValueError(f'unknown domain: {name}')


__all__ = [
    'BaseDomain', 'CardDecision', 'DomainPlugin', 'DomainPrompt', 'GenericDomain',
    'LegoVintageDomain', 'ReviewVerdict', 'TriageVerdict', 'get_domain',
]
