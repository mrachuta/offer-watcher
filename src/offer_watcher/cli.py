import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError

from .config import ConfigError, load_config


def _project_root():
    env = os.environ.get('OFFER_WATCHER_ROOT')
    if env:
        return Path(env)
    module_root = Path(__file__).resolve().parents[2]
    if (module_root / 'alembic.ini').is_file():
        return module_root
    return Path.cwd()


def _apply_migrations(database_url):
    """Bring the configured database (SQLite or PostgreSQL) to alembic head."""
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(cfg, "head")


ROOT = _project_root()
NON_TERMINAL = ('needs_triage', 'needs_detail', 'pending_review')


def _state_action(args, action, app, watchers):
    from sqlalchemy.exc import SQLAlchemyError
    from .repository import Repository
    from .state import RuntimeStore
    repository = Repository(app.database_url)
    try:
        store = RuntimeStore(repository)
        if action == 'clear-hold':
            hold_cleared = store.clear_hold(args.watcher_id, args.platform)
            backoff_cleared = store.clear_backoff(args.watcher_id, args.platform) if args.backoff else False
            print(json.dumps({'hold_cleared': hold_cleared, 'backoff_cleared': backoff_cleared}))
        elif action == 'status':
            payload = {}
            for watcher in watchers:
                for platform in watcher.platforms:
                    payload[f'{watcher.id}:{platform}'] = {
                        'hold': store.get_hold(watcher.id, platform),
                        'backoff': store.get_backoff(watcher.id, platform),
                        'next_run': (lambda value: value.isoformat() if value else None)(
                            store.get_next_run(watcher.id, platform)),
                        'latest_run': store.latest_run(watcher.id, platform),
                    }
            payload['tick_locks'] = {watcher.id: store.get_tick_lock(watcher.id) for watcher in watchers}
            print(json.dumps(payload, default=str, indent=2, sort_keys=True))
        elif action == 'reconcile':
            result = repository.reconcile()
            result['queue_depths'] = [
                {'watcher': w, 'platform': p, 'status': s, 'count': c}
                for w, p, s, c in repository.queue_depths()]
            print(json.dumps(result, indent=2, sort_keys=True))
        elif action == 'cleanup-backlog':
            result = _cleanup_backlog(repository, args.days, dry_run=args.dry_run)
            print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except SQLAlchemyError as exc:
        print(f"Admin command failed: {exc}", file=sys.stderr)
        return 1
    finally:
        repository.engine.dispose()


def _cleanup_backlog(repository, days, *, dry_run=False):
    from sqlalchemy import select, update
    from .models import Offer
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    with repository.engine.begin() as conn:
        rows = conn.execute(select(Offer.id).where(
            Offer.review_status.in_(NON_TERMINAL), Offer.first_seen_at < cutoff)).scalars().all()
        ids = [int(row) for row in rows]
        if ids and not dry_run:
            conn.execute(update(Offer).where(Offer.id.in_(ids)).values(
                review_status='archived', stage='cleanup',
                reason=f'backlog cleanup: older than {days} days',
                lease_owner=None, lease_token=None, lease_expires_at=None, processing_at=None))
    if ids and not dry_run:
        now = _now_from(repository)
        for offer_id in ids:
            repository.record_event(offer_id, 'backlog_cleanup', stage='cleanup',
                                    action='archive', reason=f'backlog cleanup: older than {days} days')
    return {'candidate_ids': ids, 'count': len(ids), 'dry_run': dry_run}


def _now_from(repository):
    from .repository import _now
    with repository.engine.connect() as conn:
        return _now(conn)


def _offers_command(args, app, watchers):
    from sqlalchemy import func, select
    from .models import Offer, OfferEvent
    from .repository import Repository
    from .web import _event_json, _json_dict, _json_list, _offer_json, _filters
    repository = Repository(app.database_url)
    try:
        if args.offers_command == 'list':
            filters = _filters(args.watcher, args.platform, args.status or 'approved',
                               '', args.query) if args.status else _filters(
                args.watcher, args.platform, '', '', args.query)
            with repository.engine.connect() as conn:
                rows = conn.execute(select(Offer).where(*filters)
                                    .order_by(Offer.first_seen_at.desc(), Offer.id.desc())
                                    .limit(args.limit)).mappings().all()
            from types import SimpleNamespace
            payload = [_offer_json(SimpleNamespace(**dict(row))) for row in rows]
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                for item in payload:
                    print(f"[{item['id']}] {item['review_status']:<10} {item['platform']:<7} "
                          f"{item['watcher_id']:<14} {(item['title'] or item['listing_id'])[:60]}")
            return 0
        if args.offers_command == 'show':
            offer = repository.get_offer(args.id)
            if offer is None:
                print('Offer not found', file=sys.stderr)
                return 1
            from sqlalchemy.orm import Session
            with Session(repository.engine) as session:
                events = session.scalars(select(OfferEvent).where(OfferEvent.offer_id == args.id)
                                         .order_by(OfferEvent.occurred_at, OfferEvent.id)).all()
            data = _offer_json(offer)
            data['events'] = [_event_json(event) for event in events]
            print(json.dumps(data, indent=2, sort_keys=True, default=str))
            return 0
        if args.offers_command == 'stats':
            with repository.engine.connect() as conn:
                totals = conn.execute(select(Offer.review_status, func.count(Offer.id))
                                      .group_by(Offer.review_status)).all()
                by_queue = conn.execute(select(Offer.watcher_id, Offer.platform, Offer.review_status,
                                               func.count(Offer.id))
                                        .group_by(Offer.watcher_id, Offer.platform, Offer.review_status)).all()
            print(json.dumps({
                'by_status': {status: int(count) for status, count in totals},
                'by_watcher_platform_status': [
                    {'watcher': w, 'platform': p, 'status': s, 'count': int(c)}
                    for w, p, s, c in by_queue],
            }, indent=2, sort_keys=True))
            return 0
        if args.offers_command == 'verdict':
            if args.verdict not in ('true_positive', 'false_positive', 'clear'):
                print('verdict must be true_positive, false_positive, or clear', file=sys.stderr)
                return 1
            value = None if args.verdict == 'clear' else args.verdict
            if not repository.set_operator_verdict(args.id, value):
                print('Offer not found', file=sys.stderr)
                return 1
            print(json.dumps({'ok': True, 'offer_id': args.id, 'operator_verdict': value}))
            return 0
        return 2
    finally:
        repository.engine.dispose()


def _add_db_guard_args(cmd):
    cmd.add_argument("--database", required=True,
                     help="explicit separate migrated local SQLite file or sqlite:/// URL")


def _add_config_args(cmd, *, default_watcher_id=False):
    cmd.add_argument("--app", type=Path, default=Path("configs/app.yaml"))
    cmd.add_argument("--watchers", type=Path, default=Path("configs/watchers"))
    if default_watcher_id:
        cmd.add_argument("--watcher-id", default="lego-vintage")


def _load_config_or_fail(args):
    try:
        return load_config(args.app, args.watchers)
    except (ConfigError, ValidationError):
        print("Configuration invalid; check YAML, required fields and environment variables.", file=sys.stderr)
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="watcher")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("validate-config", "migrate", "web", "serve", "import-legacy-sqlite",
                 "ingest-olx-html", "ingest-vinted-html", "tick", "clear-hold", "state"):
        cmd = sub.add_parser(name)
        if name == "ingest-olx-html":
            cmd.add_argument("html", type=Path)
            _add_db_guard_args(cmd)
            cmd.add_argument("--watcher-id", default="lego-vintage")
            cmd.add_argument("--app", type=Path, default=Path("configs/app.yaml"))
            cmd.add_argument("--watchers", type=Path, default=Path("configs/watchers"))
            cmd.add_argument("--now", default=None, help="timezone-aware ISO-8601 timestamp for deterministic review")
            cmd.add_argument("--catalog", type=Path, default=None,
                             help="optional directory containing local sets.csv.gz and themes.csv.gz")
            continue
        if name == "ingest-vinted-html":
            cmd.add_argument("html", type=Path)
            cmd.add_argument("--db", "--database", dest="database", required=True,
                             help="explicit separate migrated local SQLite file or sqlite:/// URL")
            cmd.add_argument("--watcher-id", default="lego-vintage")
            continue
        if name in ("clear-hold", "state"):
            _add_db_guard_args(cmd)
            cmd.add_argument("--watcher-id", default="lego-vintage")
            cmd.add_argument("--platform", required=True, choices=("olx", "vinted"))
            if name == "clear-hold":
                cmd.add_argument("--backoff", action="store_true",
                                 help="also clear a persisted rate-limit backoff")
            continue
        _add_config_args(cmd)
        if name == "import-legacy-sqlite":
            cmd.add_argument("source", type=Path)
            cmd.add_argument("--watcher-id", default="lego-vintage")
        if name == "web":
            cmd.add_argument("--host", default=None)
            cmd.add_argument("--port", type=int, default=None)
        if name == "serve":
            cmd.add_argument("--roles", default="all",
                             help="all or comma list of scraper:olx,scraper:vinted,reviewer,notifier,web")
        if name == "tick":
            _add_db_guard_args(cmd)
            cmd.add_argument("--watcher-id", default="lego-vintage")
            cmd.add_argument("--platform", required=True, choices=("olx", "vinted"))
            cmd.add_argument("--now", default=None,
                             help="timezone-aware ISO-8601 timestamp for deterministic ticks")
            cmd.add_argument("--catalog", type=Path, default=None,
                             help="optional local directory containing sets.csv.gz and themes.csv.gz")
            cmd.add_argument("--fx", type=Path, default=None,
                             help="optional source-dated NBP Table A JSON export")
            cmd.add_argument("--fixtures", type=Path, default=None,
                             help="optional fixture transport manifest (no network access)")
            cmd.add_argument("--force", action="store_true",
                             help="ignore the configured interval (holds and backoff still apply)")
            cmd.add_argument("--max-detail-fetches", type=int, default=None,
                             help="override the platform per-tick detail cap")

    offers = sub.add_parser("offers")
    offers_sub = offers.add_subparsers(dest="offers_command", required=True)
    olist = offers_sub.add_parser("list")
    _add_config_args(olist)
    olist.add_argument("--watcher", default="")
    olist.add_argument("--platform", default="")
    olist.add_argument("--status", default="")
    olist.add_argument("--query", default="")
    olist.add_argument("--limit", type=int, default=20)
    olist.add_argument("--json", action="store_true")
    oshow = offers_sub.add_parser("show")
    _add_config_args(oshow)
    oshow.add_argument("id", type=int)
    ostats = offers_sub.add_parser("stats")
    _add_config_args(ostats)
    overdict = offers_sub.add_parser("verdict")
    _add_config_args(overdict)
    overdict.add_argument("id", type=int)
    overdict.add_argument("verdict", choices=("true_positive", "false_positive", "clear"))

    admin = sub.add_parser("admin")
    admin_sub = admin.add_subparsers(dest="admin_command", required=True)
    for name in ("status", "clear-hold", "reconcile", "cleanup-backlog"):
        cmd = admin_sub.add_parser(name)
        _add_config_args(cmd)
        if name == "clear-hold":
            cmd.add_argument("--watcher-id", default="lego-vintage")
            cmd.add_argument("--platform", required=True, choices=("olx", "vinted"))
            cmd.add_argument("--backoff", action="store_true")
        if name == "cleanup-backlog":
            cmd.add_argument("--days", type=int, default=30)
            cmd.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if args.command in ("clear-hold", "state"):
        from sqlalchemy.exc import SQLAlchemyError
        from .offline import ensure_migrated_sqlite, resolve_local_sqlite
        from .repository import Repository
        from .state import RuntimeStore
        try:
            path = resolve_local_sqlite(args.database)
            ensure_migrated_sqlite(path)
            repository = Repository(f'sqlite:///{path.as_posix()}')
        except (ValueError, OSError, SQLAlchemyError) as exc:
            print(f"State command failed: {exc}", file=sys.stderr)
            return 1
        try:
            store = RuntimeStore(repository)
            if args.command == 'clear-hold':
                hold_cleared = store.clear_hold(args.watcher_id, args.platform)
                backoff_cleared = store.clear_backoff(args.watcher_id, args.platform) if args.backoff else False
                print(json.dumps({'hold_cleared': hold_cleared, 'backoff_cleared': backoff_cleared}))
            else:
                latest = store.latest_run(args.watcher_id, args.platform)
                payload = {
                    'hold': store.get_hold(args.watcher_id, args.platform),
                    'backoff': store.get_backoff(args.watcher_id, args.platform),
                    'next_run': (lambda value: value.isoformat() if value else None)(
                        store.get_next_run(args.watcher_id, args.platform)),
                    'latest_run': latest,
                }
                print(json.dumps(payload, default=str, indent=2, sort_keys=True))
            return 0
        except SQLAlchemyError as exc:
            print(f"State command failed: {exc}", file=sys.stderr)
            return 1
        finally:
            repository.engine.dispose()
    if args.command == "ingest-olx-html":
        from sqlalchemy.exc import SQLAlchemyError
        from .domains import get_domain
        from .offline import ingest_olx_saved_html
        try:
            domain = None
            if args.app.is_file() and args.watchers.is_dir():
                loaded_config = _load_config_or_fail(args)
                if loaded_config is None:
                    return 1
                _, watchers = loaded_config
                watcher = next((item for item in watchers if item.id == args.watcher_id), None)
                if watcher is None:
                    raise ValueError(f'Watcher {args.watcher_id!r} is not configured')
                domain = get_domain(watcher)
            parsed, summary = ingest_olx_saved_html(
                args.html, args.database, args.watcher_id, args.now,
                catalog_dir=args.catalog, domain=domain)
        except (ValueError, OSError, SQLAlchemyError) as exc:
            print(f"Offline ingestion failed: {exc}", file=sys.stderr)
            return 1
        print(f"Parsed {len(parsed.listings)} listing(s); skipped {parsed.skipped} "
              f"(invalid id: {parsed.skipped_invalid_id}, invalid link: {parsed.skipped_invalid_link}, "
              f"malformed: {parsed.skipped_malformed}).")
        print(f"Queued {summary.queued} pending_review; recorded {summary.rejected} rejection(s); "
              f"duplicates: {summary.duplicates}.")
        return 0
    if args.command == "ingest-vinted-html":
        from sqlalchemy.exc import SQLAlchemyError
        from .offline import ingest_vinted_saved_html
        try:
            parsed, summary = ingest_vinted_saved_html(
                args.html, args.database, args.watcher_id)
        except (ValueError, OSError, SQLAlchemyError) as exc:
            print(f"Offline ingestion failed: {exc}", file=sys.stderr)
            return 1
        print(f"Parsed {len(parsed.listings)} listing(s); skipped {parsed.skipped} "
              f"(invalid id: {parsed.skipped_invalid_id}, invalid link: {parsed.skipped_invalid_link}, "
              f"malformed: {parsed.skipped_malformed}).")
        print(f"Queued {summary.queued} needs_detail; duplicates: {summary.duplicates}.")
        return 0
    loaded = _load_config_or_fail(args)
    if loaded is None:
        return 1
    app, watchers = loaded
    if args.command == "validate-config":
        print(f"Configuration valid ({len(watchers)} watcher(s)).")
    elif args.command == "migrate":
        _apply_migrations(app.database_url)
    elif args.command == "import-legacy-sqlite":
        from sqlalchemy.exc import SQLAlchemyError
        from .legacy import import_legacy_sqlite
        try:
            count = import_legacy_sqlite(args.source, app.database_url, args.watcher_id)
        except (ValueError, OSError, SQLAlchemyError) as exc:
            print(f"Import failed: {exc}", file=sys.stderr)
            return 1
        print(f"Imported {count} legacy offer(s).")
    elif args.command == "offers":
        from sqlalchemy.exc import SQLAlchemyError
        try:
            return _offers_command(args, app, watchers)
        except SQLAlchemyError as exc:
            print(f"Offers command failed: {exc}", file=sys.stderr)
            return 1
    elif args.command == "admin":
        from sqlalchemy.exc import SQLAlchemyError
        try:
            return _state_action(args, args.admin_command, app, watchers)
        except SQLAlchemyError as exc:
            print(f"Admin command failed: {exc}", file=sys.stderr)
            return 1
    elif args.command == "serve":
        from .core.runner import RoleRunner, parse_roles
        try:
            roles = parse_roles(args.roles)
        except ValueError as exc:
            print(f"Serve failed: {exc}", file=sys.stderr)
            return 1
        logging.basicConfig(level=logging.INFO,
                            format='%(asctime)s %(levelname)s %(name)s: %(message)s')
        try:
            # Deployments start with an empty database: apply migrations before workers.
            _apply_migrations(app.database_url)
        except Exception as exc:
            print(f"Database migration failed: {type(exc).__name__}", file=sys.stderr)
            return 1
        runner = RoleRunner(app, watchers, roles)
        return runner.run_forever()
    elif args.command == "tick":
        from sqlalchemy.exc import SQLAlchemyError
        from .catalog import load_catalog_dir
        from .domains import get_domain
        from .fx import load_nbp_table
        from .offline import ensure_migrated_sqlite, parse_now, resolve_local_sqlite
        from .repository import Repository
        from .scheduler import run_tick
        from .transports import FixtureTransport
        try:
            watcher = next((item for item in watchers if item.id == args.watcher_id), None)
            if watcher is None:
                raise ValueError(f'Watcher {args.watcher_id!r} is not configured')
            if args.platform not in watcher.platforms:
                raise ValueError(f'Platform {args.platform!r} is not configured for watcher')
            path = resolve_local_sqlite(args.database)
            ensure_migrated_sqlite(path)
            now = parse_now(args.now)
            catalog = load_catalog_dir(args.catalog) if args.catalog else None
            fx_table = load_nbp_table(args.fx) if args.fx else None
            transport = FixtureTransport.from_manifest(args.fixtures) if args.fixtures else None
            if args.max_detail_fetches is not None:
                platform_cfg = watcher.platforms[args.platform].model_copy(
                    update={'max_detail_fetches': args.max_detail_fetches})
                watcher = watcher.model_copy(
                    update={'platforms': {**watcher.platforms, args.platform: platform_cfg}})
            domain = get_domain(watcher, catalog)
            repository = Repository(f'sqlite:///{path.as_posix()}')
            try:
                result = run_tick(
                    repository, watcher, args.platform, now=now, transport=transport,
                    catalog=catalog, fx=fx_table, force=args.force, domain=domain,
                    max_rate_age_days=app.fx.max_age_days)
            finally:
                repository.engine.dispose()
        except (ValueError, OSError, SQLAlchemyError) as exc:
            print(f"Tick failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
        return 0 if result.status in ('ok', 'not_due', 'held', 'rate_limited') else 1
    else:
        import uvicorn
        from .web import create_app
        host = args.host or app.web.host
        port = args.port or app.web.port
        uvicorn.run(create_app(app.database_url), host=host, port=port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
