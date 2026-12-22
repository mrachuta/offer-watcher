"""Platform adapter protocol and typed acquisition errors."""
from typing import Protocol, runtime_checkable

from ..listings import ParseResult
from ..transports import (
    AcquisitionError, BlockedError, ItemIdMismatchError, RateLimitedError,
    SessionRefreshError, TransportError, TransportUnavailableError,
    UnrecognizedPageError, UnexpectedHostError, UnexpectedRouteError,
)

# Plan-level typed error names mapped onto the existing transport taxonomy.
Blocked403Error = BlockedError
SessionHoldError = SessionRefreshError
HtmlDriftError = UnrecognizedPageError

PLATFORM_HOSTS = {
    'olx': frozenset(('olx.pl', 'www.olx.pl')),
    'vinted': frozenset(('vinted.pl', 'www.vinted.pl')),
}


@runtime_checkable
class PlatformAdapter(Protocol):
    """Search-catalog contract every platform adapter implements."""
    platform: str
    allowed_hosts: frozenset[str]

    def search_catalog(self, query: str, page: int = 1, *, now=None) -> ParseResult:
        ...


@runtime_checkable
class DetailPlatform(Protocol):
    """Optional detail-fetch contract (Vinted item pages)."""
    def fetch_detail(self, listing_id: str, *, now=None):
        ...
