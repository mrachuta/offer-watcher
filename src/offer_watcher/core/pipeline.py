"""Two-step AI pipeline workers (triage, review) and the fail-closed notifier.

DB transactions are never held across network I/O: rows are claimed in their own
transaction, the LiteLLM/Slack call runs outside any transaction, and the
fenced completion runs in a fresh transaction.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import urlsplit
import urllib.request

from ..core.llm import LLMError, LLMRateLimited, encode_image, pack_image_batches
from ..repository import Claim, OfferRecord, Repository, StaleClaim
from ..state import RuntimeStore

DEFAULT_LEASE_SECONDS = 300
REVIEW_DEFERRAL_MAX_ATTEMPTS = 3
NO_IMAGE_REVIEW_REASON = 'vision review required but listing has no usable images'
IMAGE_HOSTS = ('vinted.net', 'cdn.rebrickable.com', 'olxcdn.com')


@dataclass
class _Item:
    claim: Claim
    record: OfferRecord
    images: tuple[str, ...] = ()


@dataclass
class WorkerReport:
    claimed: int = 0
    batches: int = 0
    decided: int = 0
    approved: int = 0
    rejected: int = 0
    promoted: int = 0
    deferred: int = 0
    released: int = 0
    errors: int = 0
    rate_limited: bool = False

    def as_dict(self):
        return dict(self.__dict__)


def _utcnow(now=None):
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError('now must be timezone-aware')
    return value.astimezone(timezone.utc)


def _images(record) -> tuple[str, ...]:
    raw = getattr(record, 'image_urls', None)
    if not raw:
        return ()
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(value, list):
        return ()
    result = []
    for url in value:
        if isinstance(url, str) and url.startswith('https://'):
            try:
                host = (urlsplit(url).hostname or '').lower()
            except ValueError:
                continue
            if any(host == allowed or host.endswith('.' + allowed) for allowed in IMAGE_HOSTS):
                result.append(url)
    return tuple(result)


def _validate_image_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or parts.username or parts.password:
        raise ValueError('image URL must be https without credentials')
    if not any(host == allowed or host.endswith('.' + allowed) for allowed in IMAGE_HOSTS):
        raise ValueError('image host is not allowed')
    return url


class _SafeImageRedirect(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop (redirects must stay on image hosts)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_image_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_image(url: str, *, timeout: float = 15, max_bytes: int = 5_000_000) -> bytes:
    """Bounded HTTPS image fetch restricted to marketplace/catalog image hosts."""
    _validate_image_url(url)
    request = urllib.request.Request(url, headers={'User-Agent': 'Offer-Watcher/0.1'})
    opener = urllib.request.build_opener(_SafeImageRedirect)
    with opener.open(request, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError('image exceeds size bound')
    return data


def _confidence(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return min(1.0, max(0.0, number))


def _identity(item):
    record = item.record
    return f'{record.platform}:{record.listing_id}'


def _verdict_map(parsed, items):
    """Map verdicts by watcher-unique identity ``platform:listing_id``.

    Offers are unique per (watcher, platform, listing_id), so a bare listing_id
    shared by OLX and Vinted in one batch is ambiguous: a plain id is accepted
    only when exactly one offer in the batch carries it.
    """
    verdicts = parsed.get('verdicts') if isinstance(parsed, dict) else None
    result = {}
    identities = {_identity(item): item for item in items}
    plain = {}
    for item in items:
        plain.setdefault(item.record.listing_id, []).append(_identity(item))
    if isinstance(verdicts, list):
        for entry in verdicts:
            if not isinstance(entry, dict):
                continue
            ident = entry.get('listing_id')
            if not isinstance(ident, str):
                continue
            key = ident if ident in identities else None
            if key is None and len(plain.get(ident, ())) == 1:
                key = plain[ident][0]
            if key is not None and key not in result:
                result[key] = entry
    return result


def _text_prompt(prompt, entries):
    lines = [prompt.system, '', prompt.contract, '', 'Offers:']
    for item, _uris in entries:
        record = item.record
        description = re.sub(r'<[^>]+>', ' ', record.description or '')
        description = ' '.join(description.split())[:2000]
        catalog = ''
        try:
            metadata = json.loads(getattr(record, 'domain_metadata_json', None) or '{}')
            if isinstance(metadata, dict):
                sets = ','.join(str(entry.get('set_num')) for entry in metadata.get('sets') or []
                                if isinstance(entry, dict))
                catalog = f"{metadata.get('catalog_status') or 'unknown'} {sets}".strip()
        except (TypeError, ValueError):
            catalog = ''
        lines.append(
            f"{_identity(item)} | title={record.title or ''} | "
            f"price_pln={record.price_pln if record.price_pln is not None else 'unknown'} | "
            f"reason={record.reason or ''} | catalog={catalog} | description={description}")
    return '\n'.join(lines)


def _fetch_images(items, fetcher=None):
    """Fetch each item's images; return (ready_entries, missing_items).

    ``ready_entries`` is a list of ``(item, data_uris)`` where every item has at
    least one usable image; items whose images all failed go to ``missing`` so
    they are requeued instead of being given a no-evidence vision verdict.
    """
    fetch = fetcher or fetch_image
    ready, missing = [], []
    for item in items:
        uris = []
        for url in item.images:
            try:
                uris.append(encode_image(fetch(url)))
            except Exception:
                continue
        if uris:
            ready.append((item, uris))
        else:
            missing.append(item)
    return ready, missing


def _messages(prompt, entries):
    """Build the chat messages for ready ``(item, data_uris)`` entries."""
    text = _text_prompt(prompt, entries)
    order, parts = [], []
    for item, uris in entries:
        for index, uri in enumerate(uris):
            parts.append({'type': 'image_url', 'image_url': {'url': uri}})
            order.append(f'{_identity(item)}#{index + 1}')
    if not parts:
        return [{'role': 'user', 'content': text}]
    content = [{'type': 'text', 'text': text + '\nImages follow in order for: ' + ', '.join(order)}]
    return [{'role': 'user', 'content': content + parts}]


def _call_llm(llm, *, watcher_id, step, model, messages, metrics=None):
    started = time.monotonic()
    try:
        response = llm.chat(model, messages)
    except LLMRateLimited:
        if metrics is not None:
            metrics.llm_requests.labels(watcher=watcher_id, step=step, model=model, status='rate_limited').inc()
        raise
    except LLMError:
        if metrics is not None:
            metrics.llm_requests.labels(watcher=watcher_id, step=step, model=model, status='error').inc()
        raise
    if metrics is not None:
        metrics.llm_requests.labels(watcher=watcher_id, step=step, model=model, status='ok').inc()
        metrics.llm_duration.labels(watcher=watcher_id, step=step, model=model).observe(time.monotonic() - started)
        if response.prompt_tokens:
            metrics.llm_tokens.labels(watcher=watcher_id, step=step, model=model, kind='prompt').inc(response.prompt_tokens)
        if response.completion_tokens:
            metrics.llm_tokens.labels(watcher=watcher_id, step=step, model=model, kind='completion').inc(response.completion_tokens)
    return response


def _release_all(repository, items, *, reason, retry_after_seconds=60):
    released = 0
    for item in items:
        try:
            repository.release_claim(item.claim, reason, retry_after_seconds=retry_after_seconds)
        except StaleClaim:
            continue
        released += 1
    return released


def _claim_items(repository, stage, owner, limit, *, watcher_id, lease_seconds, image_cap, fetcher_images=False):
    claims = repository.claim(stage, owner, limit, lease_seconds, watcher_id=watcher_id)
    items = []
    for claim in claims:
        try:
            record = repository.claimed_offer(claim)
        except StaleClaim:
            continue
        items.append(_Item(claim, record, _images(record)[:image_cap] if fetcher_images else ()))
    return claims, items


def _handle_rate_limit(repository, store, model, exc, items, now, *, default_seconds=900):
    delay = exc.retry_after if exc.retry_after and exc.retry_after > 0 else default_seconds
    until = now + timedelta(seconds=delay)
    store.set_llm_backoff(model, until)
    released = _release_all(repository, items, reason='LiteLLM rate limited; requeued', retry_after_seconds=delay)
    return until, released


def run_triage(repository: Repository, watcher, llm, domain, *, metrics=None, now=None,
               image_fetcher=None) -> WorkerReport:
    """Step 1: screen unnumbered Vinted Tier-2 cards with the configured triage model."""
    report = WorkerReport()
    cfg = watcher.ai.step1_triage
    if not cfg.enabled or not cfg.model:
        return report
    now = _utcnow(now)
    store = RuntimeStore(repository)
    if store.get_llm_backoff(cfg.model):
        return report
    owner = f'pipeline:{watcher.id}:triage'
    claims, items = _claim_items(
        repository, 'needs_triage', owner, cfg.batch_size, watcher_id=watcher.id,
        lease_seconds=DEFAULT_LEASE_SECONDS, image_cap=cfg.max_images_per_offer,
        fetcher_images=True)
    report.claimed = len(claims)
    if not items:
        return report
    prompt = domain.build_triage_prompt()
    batches = pack_image_batches(items, cfg.max_images_per_offer, cfg.max_images_per_request)
    for index, batch in enumerate(batches):
        report.batches += 1
        ready, missing = _fetch_images(batch, image_fetcher)
        if missing:
            report.deferred += len(missing)
            report.released += _release_all(
                repository, missing, reason='vision images could not be fetched; requeued')
        if not ready:
            continue
        batch_items = [item for item, _ in ready]
        messages = _messages(prompt, ready)
        try:
            response = _call_llm(llm, watcher_id=watcher.id, step='step1_triage', model=cfg.model,
                                 messages=messages, metrics=metrics)
        except LLMRateLimited as exc:
            report.rate_limited = True
            _, released = _handle_rate_limit(repository, store, cfg.model, exc,
                                             [i for b in batches[index:] for i in b], now)
            report.released += released
            return report
        except LLMError:
            report.errors += 1
            report.released += _release_all(repository, batch_items, reason='LiteLLM error; requeued')
            continue
        verdicts = _verdict_map(response.parsed, batch_items)
        for item in batch_items:
            entry = verdicts.get(_identity(item))
            if entry is None or not isinstance(entry.get('relevant'), bool):
                report.deferred += 1
                try:
                    repository.release_claim(item.claim, 'step1 triage verdict missing; requeued',
                                             retry_after_seconds=60)
                    report.released += 1
                except StaleClaim:
                    pass
                continue
            confidence = _confidence(entry.get('confidence'))
            reason = str(entry.get('reason') or '').strip()[:500] or 'no reason given'
            target = 'needs_detail' if entry['relevant'] else 'rejected'
            try:
                repository.complete(
                    item.claim, target, f'step1 triage {"relevant" if entry["relevant"] else "rejected"}: {reason}',
                    model=cfg.model, confidence=confidence, vision_checked=True, action='triage',
                    metadata={'step': 'step1_triage', 'tokens': response.prompt_tokens})
            except StaleClaim:
                report.released += 1
                continue
            report.decided += 1
            if target == 'needs_detail':
                report.promoted += 1
            else:
                report.rejected += 1
            if metrics is not None:
                metrics.triage_verdicts.labels(watcher=watcher.id,
                                               verdict='relevant' if entry['relevant'] else 'rejected').inc()
    return report


def run_review(repository: Repository, watcher, llm, domain, *, metrics=None, now=None,
               image_fetcher=None) -> WorkerReport:
    """Step 2: review pending offers with independent text and vision models."""
    report = WorkerReport()
    cfg = watcher.ai.step2_review
    if not cfg.enabled or not (cfg.text_model or cfg.vision_model):
        return report
    now = _utcnow(now)
    store = RuntimeStore(repository)
    owner = f'pipeline:{watcher.id}:review'
    claims, items = _claim_items(
        repository, 'pending_review', owner, cfg.batch_size, watcher_id=watcher.id,
        lease_seconds=DEFAULT_LEASE_SECONDS, image_cap=cfg.max_images_per_offer,
        fetcher_images=False)
    report.claimed = len(claims)
    if not items:
        return report
    # Route each offer to text or vision model; vision offers also carry images.
    groups = {}
    for item in items:
        vision = domain.needs_vision(item.record)
        if vision and not _images(item.record):
            # Never fall back to text review when visual evidence is required.
            attempts = repository.release_reason_count(
                item.record.id, NO_IMAGE_REVIEW_REASON) + 1
            if attempts >= REVIEW_DEFERRAL_MAX_ATTEMPTS:
                try:
                    repository.complete(
                        item.claim, 'rejected',
                        f'step2 review rejected: {NO_IMAGE_REVIEW_REASON}; '
                        f'no usable photos after {attempts} attempts',
                        model=None, vision_checked=False, action='review',
                        metadata={'step': 'step2_review', 'vision_required': True,
                                  'no_images': True})
                except StaleClaim:
                    report.released += 1
                    continue
                report.decided += 1
                report.rejected += 1
                continue
            report.deferred += 1
            try:
                repository.release_claim(
                    item.claim, f'{NO_IMAGE_REVIEW_REASON}; requeued',
                    retry_after_seconds=60)
                report.released += 1
            except StaleClaim:
                pass
            continue
        model = cfg.vision_model if vision else cfg.text_model
        if not model:
            report.deferred += 1
            try:
                repository.release_claim(item.claim, 'step2 model for this offer type is not configured; requeued',
                                         retry_after_seconds=60)
                report.released += 1
            except StaleClaim:
                pass
            continue
        enriched = _Item(item.claim, item.record, _images(item.record)[:cfg.max_images_per_offer] if vision else ())
        groups.setdefault((model, vision), []).append(enriched)

    group_list = list(groups.items())
    for gindex, ((model, vision), group) in enumerate(group_list):
        if store.get_llm_backoff(model):
            report.deferred += len(group)
            report.released += _release_all(repository, group, reason='model backoff active; requeued')
            continue
        prompt = domain.build_review_prompt(vision=vision)
        batches = pack_image_batches(group, cfg.max_images_per_offer, cfg.max_images_per_request)
        later_items = [item for _key, later in group_list[gindex + 1:] for item in later]
        for index, batch in enumerate(batches):
            report.batches += 1
            if vision:
                ready, missing = _fetch_images(batch, image_fetcher)
                if missing:
                    report.deferred += len(missing)
                    report.released += _release_all(
                        repository, missing, reason='vision images could not be fetched; requeued')
                if not ready:
                    continue
                batch_items = [item for item, _ in ready]
                messages = _messages(prompt, ready)
            else:
                batch_items = list(batch)
                messages = _messages(prompt, [(item, ()) for item in batch_items])
            try:
                response = _call_llm(llm, watcher_id=watcher.id, step='step2_review', model=model,
                                     messages=messages, metrics=metrics)
            except LLMRateLimited as exc:
                report.rate_limited = True
                remaining = [i for b in batches[index:] for i in b] + later_items
                _, released = _handle_rate_limit(repository, store, model, exc, remaining, now)
                report.released += released
                return report
            except LLMError:
                report.errors += 1
                report.released += _release_all(repository, batch_items, reason='LiteLLM error; requeued')
                continue
            verdicts = _verdict_map(response.parsed, batch_items)
            for item in batch_items:
                entry = verdicts.get(_identity(item))
                if entry is None or not isinstance(entry.get('accepted'), bool):
                    report.deferred += 1
                    try:
                        repository.release_claim(item.claim, 'step2 review verdict missing; requeued',
                                                 retry_after_seconds=60)
                        report.released += 1
                    except StaleClaim:
                        pass
                    continue
                confidence = _confidence(entry.get('confidence'))
                reason = str(entry.get('reason') or '').strip()[:500] or 'no reason given'
                from ..domains.base import ReviewVerdict
                verdict = ReviewVerdict(bool(entry['accepted']), confidence, reason, vision)
                verdict = domain.postcheck_verdict(item.record, verdict)
                target = 'approved' if verdict.accepted else 'rejected'
                prefix = 'step2 review accepted' if verdict.accepted else 'step2 review rejected'
                try:
                    repository.complete(
                        item.claim, target, f'{prefix}: {verdict.reason}',
                        model=model, confidence=verdict.confidence, vision_checked=verdict.vision,
                        action='review',
                        metadata={'step': 'step2_review', 'vision': verdict.vision})
                except StaleClaim:
                    report.released += 1
                    continue
                report.decided += 1
                if verdict.accepted:
                    report.approved += 1
                else:
                    report.rejected += 1
                if metrics is not None:
                    metrics.review_verdicts.labels(watcher=watcher.id,
                                                   verdict='accepted' if verdict.accepted else 'rejected').inc()
    return report


def run_notifier(repository: Repository, watcher, notifier, domain, *, metrics=None,
                 limit: int = 50) -> WorkerReport:
    """Deliver approved offers: Tx1 review_inflight -> Slack HTTP -> Tx2 posted+ts.

    On a Slack error/timeout the offer stays ``review_inflight`` (fail-closed,
    never double-posted) and the failure is recorded as an audit event.  No DB
    transaction is open while the Slack HTTP call runs.
    """
    report = WorkerReport()
    for offer in repository.pending_delivery(limit, watcher_id=watcher.id):
        if offer.watcher_id != watcher.id:
            continue
        if not repository.mark_delivery_inflight(offer.id):
            continue
        report.claimed += 1
        extras = {}
        if domain is not None:
            try:
                extras = domain.enrich_notification(offer) or {}
            except Exception:
                extras = {}
        result = notifier.send(offer, extras)
        if result.ok and result.ts:
            if repository.complete_delivery(offer.id, result.ts):
                report.decided += 1
                if metrics is not None:
                    metrics.notifications.labels(watcher=watcher.id, result='posted').inc()
        else:
            repository.fail_delivery(offer.id, result.error or 'delivery failed')
            report.errors += 1
            if metrics is not None:
                metrics.notifications.labels(watcher=watcher.id, result='failed').inc()
    return report
