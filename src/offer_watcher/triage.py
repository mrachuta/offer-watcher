"""Deterministic triage routing for Vinted catalog cards (no AI calls)."""
from dataclasses import replace
import re
from urllib.parse import urlsplit

from .listings import NormalizedListing, ParseResult

VINTED_DETAIL_REASON = 'detail must verify price and freshness'
VINTED_TRIAGE_REASON = 'unnumbered Vinted card with catalog photo requires vision triage'
VINTED_NO_IMAGE_REASON = (
    'unnumbered Vinted card lacks usable photo evidence; '
    'detail must verify price and freshness')

_NUMBER = re.compile(r'(?<![\w-])(\d{3,8}(?:-\d+)?)(?![\w-])')
_NON_SET_AFTER = re.compile(
    r'^\s*(?:zł|zl|pln|usd|eur|€|\$|pcs\b|szt\b|szt\.|element\w*|klock\w*|'
    r'częś\w*|czesci\w*|czesc\w*|part\w*|rok\w*\b|r\.)', re.I)


def has_set_number(title) -> bool:
    if not isinstance(title, str) or not title.strip():
        return False
    text = title.casefold()
    for match in _NUMBER.finditer(text):
        if not _NON_SET_AFTER.match(text[match.end():]):
            return True
    return False


def usable_image_urls(urls, limit: int = 3) -> tuple[str, ...]:
    result = []
    for value in urls or ():
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            continue
        if len(value) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in value):
            continue
        try:
            parts = urlsplit(value)
            _ = parts.port
        except ValueError:
            continue
        host = (parts.hostname or '').lower()
        if parts.scheme != 'https' or parts.username is not None or parts.password is not None:
            continue
        if not (host == 'vinted.net' or host.endswith('.vinted.net')):
            continue
        if value not in result:
            result.append(value)
        if len(result) >= limit:
            break
    return tuple(result)


def route_vinted_card(listing: NormalizedListing) -> tuple[str, str]:
    """Return the durable prefilter verdict/reason for one Vinted card.

    Numbered cards need detail verification.  Unnumbered cards with at least one
    validated catalog photo enter vision triage.  Without usable photo evidence
    they stay out of the vision queue and require detail verification instead.
    """
    images = usable_image_urls(listing.image_urls)
    if has_set_number(listing.title):
        return 'needs_detail', VINTED_DETAIL_REASON
    if images:
        return 'needs_triage', VINTED_TRIAGE_REASON
    return 'needs_detail', VINTED_NO_IMAGE_REASON


def with_validated_images(parse_result: ParseResult) -> ParseResult:
    listings = []
    for listing in parse_result.listings:
        images = usable_image_urls(listing.image_urls)
        listings.append(replace(listing, image_urls=images) if images != tuple(listing.image_urls) else listing)
    return ParseResult(tuple(listings), parse_result.skipped_invalid_id,
                       parse_result.skipped_invalid_link, parse_result.skipped_malformed)
