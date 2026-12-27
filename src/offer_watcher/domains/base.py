"""Domain plugin protocol: deterministic rules, prompts, post-checks, notification extras."""
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class CardDecision:
    verdict: str
    reason: str
    price_pln: Any = None
    original_price: Any = None
    original_currency: str | None = None
    freshness_source: str | None = None
    metadata: dict | None = None


@dataclass(frozen=True)
class TriageVerdict:
    relevant: bool
    confidence: float
    reason: str


@dataclass(frozen=True)
class ReviewVerdict:
    accepted: bool
    confidence: float
    reason: str
    vision: bool = False


@dataclass(frozen=True)
class DomainPrompt:
    system: str
    contract: str
    schema: dict = field(default_factory=dict)


@runtime_checkable
class DomainPlugin(Protocol):
    name: str

    def prefilter_card(self, listing, now, *, max_price, catalog=None, day_hours=2, night_hours=6) -> CardDecision: ...
    def compute_priority(self, offer) -> float: ...
    def needs_vision(self, offer) -> bool: ...
    def build_triage_prompt(self) -> DomainPrompt: ...
    def build_review_prompt(self, *, vision: bool) -> DomainPrompt: ...
    def postcheck_verdict(self, offer, verdict: ReviewVerdict) -> ReviewVerdict: ...
    def enrich_notification(self, offer) -> dict: ...


def keyword_decision(title, allow_keywords=(), block_keywords=()) -> CardDecision | None:
    """Apply configured case-insensitive title keyword rules."""
    text = title or ''
    lowered = text.casefold()
    for token in block_keywords:
        token = str(token or '').strip()
        if token and token.casefold() in lowered:
            return CardDecision('rejected', f'blocked keyword: {token}')
    allow = [str(token).strip() for token in allow_keywords if str(token or '').strip()]
    if allow and not any(token.casefold() in lowered for token in allow):
        return CardDecision('rejected', 'no allowed keyword in title')
    return None


class BaseDomain:
    name = 'generic'

    def compute_priority(self, offer) -> float:
        return 0.0

    def needs_vision(self, offer) -> bool:
        return False

    def postcheck_verdict(self, offer, verdict: ReviewVerdict) -> ReviewVerdict:
        return verdict

    def enrich_notification(self, offer) -> dict:
        return {}
