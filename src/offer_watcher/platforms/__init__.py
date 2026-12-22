"""Platform adapters and their factory."""
from .base import (
    Blocked403Error, DetailPlatform, HtmlDriftError, PLATFORM_HOSTS,
    PlatformAdapter, SessionHoldError,
)
from .olx import OlxPlatform
from .vinted import VintedCycleBrowser, VintedPlatform


def build_platform_adapter(platform: str, platform_cfg, *, transport=None, data_dir=None):
    """Create the configured adapter for one platform."""
    timeout = getattr(platform_cfg, 'request_timeout_seconds', 30)
    if platform == 'olx':
        return OlxPlatform(transport, timeout=timeout)
    if platform == 'vinted':
        if transport is None and getattr(platform_cfg, 'transport', None) == 'http':
            from ..transports import UrllibHttpTransport
            transport = UrllibHttpTransport(allowed_hosts=PLATFORM_HOSTS['vinted'])
        return VintedPlatform(
            transport, timeout=timeout, data_dir=data_dir,
            detail_interval_seconds=getattr(platform_cfg, 'detail_interval_seconds', 4.0))
    raise ValueError(f'unknown platform: {platform}')


__all__ = [
    'Blocked403Error', 'DetailPlatform', 'HtmlDriftError', 'OlxPlatform',
    'PLATFORM_HOSTS', 'PlatformAdapter', 'SessionHoldError', 'VintedCycleBrowser',
    'VintedPlatform', 'build_platform_adapter',
]
