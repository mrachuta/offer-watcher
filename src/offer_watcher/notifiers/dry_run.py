"""Log-only notifier for safe shadow testing."""
import logging

from .base import NotificationResult

_LOG = logging.getLogger('offer_watcher.notifier.dry_run')


class DryRunNotifier:
    def __init__(self, channel: str = ''):
        self.channel = channel

    def send(self, offer, extras: dict | None = None) -> NotificationResult:
        _LOG.info('dry-run notification for offer %s (%s): %s', offer.id, self.channel,
                  getattr(offer, 'title', None))
        return NotificationResult(True, ts=f'dry-run:{offer.id}')
