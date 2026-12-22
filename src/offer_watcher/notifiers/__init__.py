"""Notifiers and their factory."""
from .base import NotificationResult, Notifier
from .dry_run import DryRunNotifier
from .slack import SlackNotifier, build_payload, slack_token


def build_notifier(config):
    ntype = getattr(config, 'type', 'dry_run')
    if ntype == 'slack':
        if not config.channel:
            raise ValueError('slack notifier requires a channel')
        return SlackNotifier(config.channel, timeout=getattr(config, 'timeout_seconds', 30.0))
    if ntype == 'dry_run':
        return DryRunNotifier(config.channel)
    raise ValueError(f'unknown notifier type: {ntype}')


__all__ = ['DryRunNotifier', 'NotificationResult', 'Notifier', 'SlackNotifier',
           'build_notifier', 'build_payload', 'slack_token']
