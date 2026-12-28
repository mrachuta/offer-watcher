"""Queue normalized listings through the existing Repository."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .prefilter import DEFAULT_MAX_PRICE, prefilter
from .repository import Observation, Repository
from .triage import route_vinted_card


@dataclass(frozen=True)
class IngestSummary:
    parsed: int
    skipped_invalid_id: int
    skipped_invalid_link: int
    skipped_malformed: int
    queued: int
    rejected: int
    duplicates: int

    @property
    def skipped(self) -> int:
        return self.skipped_invalid_id + self.skipped_invalid_link + self.skipped_malformed


def ingest_listings(repository: Repository, listings, watcher_id: str, now: datetime,
                    max_price: Decimal = DEFAULT_MAX_PRICE, *,
                    skipped_invalid_id: int = 0, skipped_invalid_link: int = 0,
                    skipped_malformed: int = 0, catalog=None,
                    day_hours: int = 2, night_hours: int = 6, domain=None) -> IngestSummary:
    if not isinstance(watcher_id, str) or not watcher_id.strip():
        raise ValueError('A watcher ID is required')
    listings = tuple(listings)
    batch_now = repository.now()
    queued = rejected = duplicates = 0
    for listing in listings:
        if domain is not None:
            decision = domain.prefilter_card(listing, now, max_price=max_price, catalog=catalog,
                                            day_hours=day_hours, night_hours=night_hours)
        else:
            decision = prefilter(listing, now, max_price, catalog=catalog,
                                 day_hours=day_hours, night_hours=night_hours)
        result = decision
        record, created = repository.ingest(Observation(
            watcher_id=watcher_id,
            platform=listing.platform,
            listing_id=listing.listing_id,
            verdict=result.verdict,
            reason=result.reason,
            title=listing.title,
            listing_url=listing.listing_url,
            description=getattr(listing, 'description', None),
            original_price=result.original_price,
            original_currency=result.original_currency,
            price_pln=result.price_pln,
            image_urls=tuple(listing.image_urls or ()),
            domain_metadata=getattr(decision, 'metadata', None),
        ), now=batch_now)
        if not created:
            duplicates += 1
        elif result.verdict == 'pending_review':
            queued += 1
        else:
            rejected += 1
    return IngestSummary(len(listings), skipped_invalid_id, skipped_invalid_link,
                         skipped_malformed, queued, rejected, duplicates)


VINTED_DETAIL_REASON = 'detail must verify price and freshness'


@dataclass(frozen=True)
class VintedIngestSummary:
    parsed: int
    skipped_invalid_id: int
    skipped_invalid_link: int
    skipped_malformed: int
    queued: int
    duplicates: int

    @property
    def skipped(self) -> int:
        return self.skipped_invalid_id + self.skipped_invalid_link + self.skipped_malformed


def ingest_vinted_listings(repository: Repository, listings, watcher_id: str, *,
                           skipped_invalid_id: int = 0, skipped_invalid_link: int = 0,
                           skipped_malformed: int = 0) -> VintedIngestSummary:
    """Queue Vinted display-only listings for detail verification without using display price."""
    if not isinstance(watcher_id, str) or not watcher_id.strip():
        raise ValueError('A watcher ID is required')
    listings = tuple(listings)
    batch_now = repository.now()
    queued = duplicates = 0
    for listing in listings:
        _, created = repository.ingest(Observation(
            watcher_id=watcher_id,
            platform=listing.platform,
            listing_id=listing.listing_id,
            verdict='needs_detail',
            reason=VINTED_DETAIL_REASON,
            title=listing.title,
            listing_url=listing.listing_url,
            image_urls=tuple(listing.image_urls or ()),
        ), now=batch_now)
        if created:
            queued += 1
        else:
            duplicates += 1
    return VintedIngestSummary(len(listings), skipped_invalid_id, skipped_invalid_link,
                               skipped_malformed, queued, duplicates)


@dataclass(frozen=True)
class VintedCardSummary:
    parsed: int
    skipped_invalid_id: int
    skipped_invalid_link: int
    skipped_malformed: int
    queued_detail: int
    queued_triage: int
    duplicates: int
    rejected: int = 0

    @property
    def skipped(self) -> int:
        return self.skipped_invalid_id + self.skipped_invalid_link + self.skipped_malformed

    @property
    def queued(self) -> int:
        return self.queued_detail + self.queued_triage


def ingest_vinted_cards(repository: Repository, listings, watcher_id: str, *,
                        skipped_invalid_id: int = 0, skipped_invalid_link: int = 0,
                        skipped_malformed: int = 0, domain=None, now=None) -> VintedCardSummary:
    """Route Vinted cards to needs_triage or needs_detail; never use display price."""
    if not isinstance(watcher_id, str) or not watcher_id.strip():
        raise ValueError('A watcher ID is required')
    listings = tuple(listings)
    batch_now = repository.now()
    queued_detail = queued_triage = duplicates = rejected = 0
    for listing in listings:
        if domain is not None and now is not None:
            decision = domain.prefilter_card(listing, now, max_price=None)
            verdict, reason = decision.verdict, decision.reason
        else:
            verdict, reason = route_vinted_card(listing)
            decision = None
        _, created = repository.ingest(Observation(
            watcher_id=watcher_id,
            platform=listing.platform,
            listing_id=listing.listing_id,
            verdict=verdict,
            reason=reason,
            title=listing.title,
            listing_url=listing.listing_url,
            image_urls=tuple(listing.image_urls or ()),
            domain_metadata=getattr(decision, 'metadata', None) if decision is not None else None,
        ), now=batch_now)
        if not created:
            duplicates += 1
        elif verdict == 'needs_triage':
            queued_triage += 1
        elif verdict == 'rejected':
            rejected += 1
        else:
            queued_detail += 1
    return VintedCardSummary(len(listings), skipped_invalid_id, skipped_invalid_link,
                             skipped_malformed, queued_detail, queued_triage, duplicates, rejected)
