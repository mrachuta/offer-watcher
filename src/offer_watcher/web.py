"""FastAPI history browser, JSON API, health probes and Prometheus metrics."""
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import create_engine, func, or_, select, text
from sqlalchemy.orm import Session

from .core.metrics import default_metrics
from .models import Offer, OfferEvent
from .repository import Repository

PAGE_SIZE = 20
WINDOWS = {'24h': timedelta(hours=24), '7d': timedelta(days=7), '30d': timedelta(days=30)}
VERDICTS = ('true_positive', 'false_positive', 'clear')


def safe_url(value):
    if not value or any(ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None:
            return None
        return value
    except ValueError:
        return None


def _json_list(raw):
    import json
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _json_dict(raw):
    import json
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _filters(watcher='', platform='', status='', stage='', q='', window='', date_from=None, date_to=None):
    filters = [Offer.review_status == status] if status else [Offer.review_status.in_(['approved', 'rejected'])]
    for value, column in ((watcher, Offer.watcher_id), (platform, Offer.platform), (stage, Offer.stage)):
        if value:
            filters.append(column == value)
    if q:
        filters.append(or_(Offer.title.ilike(f'%{q}%'), Offer.description.ilike(f'%{q}%'),
                           Offer.listing_id.ilike(f'%{q}%')))
    if window in WINDOWS:
        filters.append(Offer.first_seen_at >= datetime.now(timezone.utc) - WINDOWS[window])
    if date_from:
        filters.append(Offer.first_seen_at >= datetime.combine(date_from, time.min, tzinfo=timezone.utc))
    if date_to:
        filters.append(Offer.first_seen_at <= datetime.combine(date_to, time.max, tzinfo=timezone.utc))
    return filters


def _offer_json(offer):
    return {
        'id': offer.id, 'watcher_id': offer.watcher_id, 'platform': offer.platform,
        'listing_id': offer.listing_id, 'title': offer.title, 'listing_url': offer.listing_url,
        'review_status': offer.review_status, 'delivery_status': offer.delivery_status,
        'stage': offer.stage, 'reason': offer.reason, 'confidence': offer.confidence,
        'vision_checked': offer.vision_checked, 'operator_verdict': offer.operator_verdict,
        'original_price': str(offer.original_price) if offer.original_price is not None else None,
        'original_currency': offer.original_currency,
        'price_pln': str(offer.price_pln) if offer.price_pln is not None else None,
        'image_urls': _json_list(offer.image_urls),
        'domain_metadata': _json_dict(offer.domain_metadata_json),
        'first_seen_at': offer.first_seen_at.isoformat() if offer.first_seen_at else None,
        'last_seen_at': offer.last_seen_at.isoformat() if offer.last_seen_at else None,
        'slack_ts': offer.slack_ts,
    }


def _event_json(event):
    return {
        'id': event.id, 'occurred_at': event.occurred_at.isoformat() if event.occurred_at else None,
        'event_type': event.event_type, 'action': event.action, 'stage': event.stage,
        'model': event.model, 'confidence': event.confidence, 'reason': event.reason,
        'details': event.details, 'metadata': _json_dict(event.metadata_json),
    }


def create_app(database_url, *, metrics=None, service=None):
    engine = create_engine(database_url)
    metrics = metrics or default_metrics()
    repository = Repository(database_url)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(Path(__file__).parent / 'templates'))
    templates.env.filters['safe_url'] = safe_url
    templates.env.filters['json_list'] = _json_list
    templates.env.filters['json_dict'] = _json_dict
    app.state.metrics = metrics
    app.state.repository = repository

    @app.get('/healthz')
    def healthz():
        return {'status': 'ok'}

    @app.get('/readyz')
    def readyz():
        try:
            with engine.connect() as conn:
                conn.execute(text('SELECT 1'))
        except Exception:
            return JSONResponse({'status': 'not_ready'}, status_code=503)
        return {'status': 'ready'}

    @app.get('/metrics')
    def prometheus_metrics():
        return Response(content=metrics.render(), media_type=metrics.content_type)

    @app.get('/')
    def history(request: Request, watcher: str = '', platform: str = '', status: str = '',
                stage: str = '', q: str = '', window: str = '', date_from: date | None = None,
                date_to: date | None = None, page: int = Query(1, ge=1)):
        filters = _filters(watcher, platform, status, stage, q, window, date_from, date_to)
        with Session(engine) as session:
            total = session.scalar(select(func.count()).select_from(Offer).where(*filters))
            offers = session.scalars(select(Offer).where(*filters)
                                     .order_by(Offer.first_seen_at.desc(), Offer.id.desc())
                                     .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all()
        params = dict(request.query_params)
        params.pop('page', None)
        prefix = urlencode(params)
        return templates.TemplateResponse(request=request, name='index.html', context={
            'offers': offers, 'total': total, 'page': page, 'page_size': PAGE_SIZE,
            'prefix': prefix, 'filters': dict(request.query_params), 'windows': ['24h', '7d', '30d']})

    @app.get('/offers/{offer_id}')
    def detail(request: Request, offer_id: int):
        with Session(engine) as session:
            offer = session.get(Offer, offer_id)
            if offer is None:
                raise HTTPException(404)
            events = session.scalars(select(OfferEvent).where(OfferEvent.offer_id == offer_id)
                                     .order_by(OfferEvent.occurred_at, OfferEvent.id)).all()
        return templates.TemplateResponse(request=request, name='detail.html', context={
            'offer': offer, 'events': events,
            'images': [url for url in _json_list(offer.image_urls) if safe_url(url) or url.startswith('https://')],
            'metadata': _json_dict(offer.domain_metadata_json)})

    @app.post('/offers/{offer_id}/verdict')
    def set_verdict_html(offer_id: int, verdict: str = Query(...)):
        if verdict not in VERDICTS:
            raise HTTPException(422, 'invalid verdict')
        value = None if verdict == 'clear' else verdict
        if not repository.set_operator_verdict(offer_id, value):
            raise HTTPException(404)
        return HTMLResponse(_verdict_fragment(offer_id, value))

    @app.get('/api/offers')
    def api_offers(watcher: str = '', platform: str = '', status: str = '', stage: str = '',
                   q: str = '', window: str = '', date_from: date | None = None,
                   date_to: date | None = None, limit: int = Query(50, ge=1, le=500),
                   offset: int = Query(0, ge=0)):
        filters = _filters(watcher, platform, status, stage, q, window, date_from, date_to)
        with Session(engine) as session:
            total = session.scalar(select(func.count()).select_from(Offer).where(*filters))
            offers = session.scalars(select(Offer).where(*filters)
                                     .order_by(Offer.first_seen_at.desc(), Offer.id.desc())
                                     .offset(offset).limit(limit)).all()
            payload = [_offer_json(offer) for offer in offers]
        return {'total': total, 'limit': limit, 'offset': offset, 'offers': payload}

    @app.get('/api/offers/{offer_id}')
    def api_offer(offer_id: int):
        with Session(engine) as session:
            offer = session.get(Offer, offer_id)
            if offer is None:
                raise HTTPException(404)
            events = session.scalars(select(OfferEvent).where(OfferEvent.offer_id == offer_id)
                                     .order_by(OfferEvent.occurred_at, OfferEvent.id)).all()
            data = _offer_json(offer)
            data['events'] = [_event_json(event) for event in events]
        return data

    @app.get('/api/stats')
    def api_stats():
        with Session(engine) as session:
            rows = session.execute(select(
                Offer.watcher_id, Offer.platform, Offer.review_status, func.count(Offer.id)
            ).group_by(Offer.watcher_id, Offer.platform, Offer.review_status)).all()
            totals = session.execute(select(Offer.review_status, func.count(Offer.id))
                                     .group_by(Offer.review_status)).all()
        by_status = {status: int(count) for status, count in totals}
        per_queue = [
            {'watcher': w, 'platform': p, 'status': s, 'count': int(c)} for w, p, s, c in rows
        ]
        try:
            queue_depths = [
                {'watcher': w, 'platform': p, 'status': s, 'count': int(c)}
                for w, p, s, c in repository.queue_depths()
            ]
        except Exception:
            queue_depths = []
        return {'by_status': by_status, 'by_watcher_platform_status': per_queue,
                'queue_depths': queue_depths, 'total': int(sum(by_status.values()))}

    @app.post('/api/offers/{offer_id}/verdict')
    def api_set_verdict(offer_id: int, verdict: str = Query(...)):
        if verdict not in VERDICTS:
            raise HTTPException(422, 'invalid verdict')
        value = None if verdict == 'clear' else verdict
        if not repository.set_operator_verdict(offer_id, value):
            raise HTTPException(404)
        return {'ok': True, 'offer_id': offer_id, 'operator_verdict': value}

    return app


def _verdict_fragment(offer_id: int, verdict: str | None):
    label = verdict or 'none'
    buttons = ''.join(
        f'<button hx-post="/offers/{offer_id}/verdict?verdict={name}" hx-target="#verdict" '
        f'hx-swap="innerHTML">{text}</button>'
        for name, text in (('true_positive', 'true positive'),
                           ('false_positive', 'false positive'), ('clear', 'clear')))
    return f'<span class="badge" id="verdict-value">{label}</span> {buttons}'
