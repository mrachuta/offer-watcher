"""Platform-neutral saved-listing model and adapter contract."""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ListingPrice:
    """Price intent from a saved page; the raw amount is validated by prefilter."""
    kind: str  # 'priced', 'free', 'swap', or 'unknown'
    amount: object | None = None
    currency: str | None = None


@dataclass(frozen=True)
class NormalizedListing:
    """Only feed-relevant listing fields; never seller/contact data or descriptions."""
    platform: str
    listing_id: str
    title: str | None
    listing_url: str
    price: ListingPrice
    posted_at: str | None
    refreshed_at: str | None
    # Bounded, validated public photo references for triage/review handoff.
    image_urls: tuple[str, ...] = ()
    # Optional relative age label as captured; never treated as a timestamp alone.
    age_label: str | None = None
    # When the page was captured (explicit, timezone-aware ISO-8601), if known.
    captured_at: str | None = None
    # Public listing description text (untrusted marketplace content; HTML-escaped on render).
    description: str | None = None


@dataclass(frozen=True)
class ParseResult:
    listings: tuple[NormalizedListing, ...]
    skipped_invalid_id: int = 0
    skipped_invalid_link: int = 0
    skipped_malformed: int = 0

    @property
    def skipped(self) -> int:
        return self.skipped_invalid_id + self.skipped_invalid_link + self.skipped_malformed


class ListingAdapter(Protocol):
    """A platform parser for already-saved offline page text."""
    platform: str

    def parse_saved_page(self, text: str) -> ParseResult:
        ...
