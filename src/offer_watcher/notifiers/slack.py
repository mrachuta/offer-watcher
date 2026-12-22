"""Slack Block Kit notifier (lift-and-shift of the legacy payload shape)."""
from decimal import Decimal
import json
import os
import re
import urllib.request
from urllib.parse import urlsplit

from .base import NotificationResult

_TOKEN = re.compile(r'xoxb-[A-Za-z0-9-]+')
_ALLOWED_OFERTA_HOSTS = {'olx.pl', 'www.olx.pl', 'vinted.pl', 'www.vinted.pl'}


def _safe_image_url(url, hosts) -> bool:
    if not isinstance(url, str) or not url or url != url.strip():
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
    except ValueError:
        return False
    if parts.scheme != 'https' or parts.username is not None or parts.password is not None:
        return False
    return any(host == allowed or host.endswith('.' + allowed) for allowed in hosts)


def slack_token(explicit=None):
    token = (explicit or os.environ.get('SLACK_BOT_TOKEN') or '').strip()
    return token if _TOKEN.fullmatch(token) else None


def _escape(value, limit=2900):
    text = str(value or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return ' '.join(text.split())[:limit]


def _valid_listing_url(url):
    try:
        parts = urlsplit(url or '')
        return (parts.scheme == 'https' and parts.hostname in _ALLOWED_OFERTA_HOSTS
                and parts.username is None and parts.password is None)
    except ValueError:
        return False


def build_payload(offer, channel, extras: dict | None = None) -> dict:
    extras = extras or {}
    url = getattr(offer, 'listing_url', None)
    platform = str(getattr(offer, 'platform', '') or '').strip().lower()
    label = {'olx': 'OLX', 'vinted': 'Vinted'}.get(platform, platform.upper() or 'Marketplace')
    raw_title = getattr(offer, 'title', None) or f'Listing {offer.listing_id}'
    title = _escape(raw_title, 200)
    # Slack header block: large bold title as the very first line (plain_text is never markup).
    header_title = ' '.join(str(raw_title).split())[:150] or f'Listing {offer.listing_id}'
    price = getattr(offer, 'price_pln', None)
    price_text = f'{price} PLN' if price is not None else 'unknown'
    lines = [f'*Price:* {_escape(price_text)}']
    if getattr(offer, 'original_price', None) is not None and getattr(offer, 'original_currency', None):
        lines.append(f'*Original price:* {_escape(offer.original_price)} {_escape(offer.original_currency)}')
    for line in extras.get('set_lines') or []:
        lines.append(f'*Set:* {_escape(line)}')
    if getattr(offer, 'reason', None):
        lines.append(f'*Reason:* {_escape(offer.reason)}')
    if _valid_listing_url(url):
        lines.append(f'<{_escape(url)}|View {label} offer>')
    else:
        lines.append(f'_No {label} listing URL available_')
    catalog_image = extras.get('catalog_image')
    catalog_image = catalog_image if _safe_image_url(catalog_image, {'cdn.rebrickable.com'}) else None
    if catalog_image:
        lines.append('_Catalog image, not listing photo_')
        section = {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '\n'.join(lines)[:2900]},
                   'accessory': {'type': 'image', 'image_url': catalog_image,
                                 'alt_text': 'Catalog image, not listing photo'}}
    else:
        section = {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '\n'.join(lines)[:2900]}}
    return {
        'channel': channel,
        'text': f'{label} offer: {title}',
        'blocks': [{'type': 'header', 'text': {'type': 'plain_text', 'text': header_title}}, section],
        'unfurl_links': False,
        'unfurl_media': False,
    }


def _default_post(payload, token, timeout):
    request = urllib.request.Request(
        'https://slack.com/api/chat.postMessage',
        data=json.dumps(payload).encode('utf-8'), method='POST',
        headers={'Authorization': 'Bearer ' + token,
                 'Content-Type': 'application/json; charset=utf-8'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


class SlackNotifier:
    def __init__(self, channel: str, *, token: str | None = None, timeout: float = 30.0, post=None):
        self.channel = channel
        self._token = token
        self.timeout = timeout
        self._post = post or _default_post

    def send(self, offer, extras: dict | None = None) -> NotificationResult:
        token = slack_token(self._token)
        if not token:
            return NotificationResult(False, error='missing_token')
        payload = build_payload(offer, self.channel, extras)
        try:
            response = self._post(payload, token, self.timeout)
        except Exception as exc:  # network error/timeout: delivery stays uncertain
            return NotificationResult(False, error=f'transport_error:{type(exc).__name__}')
        if not isinstance(response, dict):
            return NotificationResult(False, error='invalid_response')
        if response.get('ok') is not True:
            error = str(response.get('error') or 'unknown')
            return NotificationResult(False, error=error if re.fullmatch(r'[a-z0-9_]{1,60}', error) else 'unknown')
        channel = response.get('channel')
        if not isinstance(channel, str) or not channel:
            return NotificationResult(False, error='missing_channel')
        # Slack returns the channel ID (C...) even when configured by name (#...).
        if channel != self.channel and not (
                self.channel.startswith('#') and re.fullmatch(r'[CG][A-Z0-9]{6,}', channel)):
            return NotificationResult(False, error='channel_mismatch')
        ts = response.get('ts')
        if not isinstance(ts, str) or not ts:
            return NotificationResult(False, error='missing_ts')
        return NotificationResult(True, ts=ts)
