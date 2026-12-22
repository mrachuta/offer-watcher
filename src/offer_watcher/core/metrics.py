"""Per-module Prometheus metrics with low-cardinality labels."""
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest, CONTENT_TYPE_LATEST

_QUEUE_STATUSES = ('needs_triage', 'needs_detail', 'pending_review', 'review_inflight', 'approved', 'rejected', 'error')


class Metrics:
    """All watcher metrics registered on one (default: fresh per app) registry."""

    def __init__(self, registry: CollectorRegistry | None = None):
        self.registry = registry or CollectorRegistry()
        r = self.registry
        self.scrapes_total = Counter('watcher_scrapes_total', 'Scrape ticks by status',
                                     ['watcher', 'platform', 'status'], registry=r)
        self.scrape_duration = Histogram('watcher_scrape_duration_seconds', 'Scrape tick duration',
                                         ['watcher', 'platform'], registry=r)
        self.scrape_errors = Counter('watcher_scrape_errors_total', 'Scrape failures by type',
                                     ['watcher', 'platform', 'error_type'], registry=r)
        self.listings_fetched = Counter('watcher_listings_fetched_total', 'Listings parsed from search pages',
                                        ['watcher', 'platform'], registry=r)
        self.detail_fetches = Counter('watcher_detail_fetches_total', 'Detail pages fetched',
                                      ['watcher', 'platform'], registry=r)
        self.offers_filtered = Counter('watcher_offers_filtered_total', 'Offers by deterministic verdict',
                                       ['watcher', 'platform', 'verdict'], registry=r)
        self.queue_depth = Gauge('watcher_queue_depth', 'Offers per queue status',
                                 ['watcher', 'platform', 'status'], registry=r)
        self.llm_requests = Counter('watcher_llm_requests_total', 'LiteLLM requests by step/model/status',
                                    ['watcher', 'step', 'model', 'status'], registry=r)
        self.llm_duration = Histogram('watcher_llm_duration_seconds', 'LiteLLM request duration',
                                      ['watcher', 'step', 'model'], registry=r)
        self.llm_tokens = Counter('watcher_llm_tokens_total', 'LiteLLM tokens by kind',
                                  ['watcher', 'step', 'model', 'kind'], registry=r)
        self.triage_verdicts = Counter('watcher_triage_verdicts_total', 'Step 1 triage verdicts',
                                       ['watcher', 'verdict'], registry=r)
        self.review_verdicts = Counter('watcher_review_verdicts_total', 'Step 2 review verdicts',
                                       ['watcher', 'verdict'], registry=r)
        self.notifications = Counter('watcher_notifications_total', 'Notification attempts',
                                     ['watcher', 'result'], registry=r)
        self._queue_labels = set()

    # -- queue gauge -----------------------------------------------------
    def observe_queue(self, depths):
        current = set()
        for watcher, platform, status, count in depths:
            label = (watcher, platform, status)
            current.add(label)
            self.queue_depth.labels(watcher=watcher, platform=platform, status=status).set(count)
        for label in self._queue_labels - current:
            try:
                self.queue_depth.remove(*label)
            except KeyError:
                pass
        self._queue_labels = current

    def render(self) -> bytes:
        return generate_latest(self.registry)

    content_type = CONTENT_TYPE_LATEST


_DEFAULT = None


def default_metrics() -> Metrics:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Metrics()
    return _DEFAULT
