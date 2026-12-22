"""OLX platform adapter behind the PlatformAdapter protocol (wraps olx.py verbatim)."""
from ..olx import OlxHttpAdapter
from .base import PLATFORM_HOSTS


class OlxPlatform:
    platform = 'olx'
    allowed_hosts = PLATFORM_HOSTS['olx']

    def __init__(self, transport=None, *, timeout: float = 30):
        self.adapter = OlxHttpAdapter(transport, timeout=timeout)

    def search_catalog(self, query, page=1, *, now=None):
        return self.adapter.fetch_search(query, page, now=now)

    # Compatibility with the existing scheduler adapter seam.
    fetch_search = search_catalog

    def parse_saved_page(self, text):
        return self.adapter.parse_saved_page(text)
