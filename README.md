# offer-watcher

A local, read-only browser for recorded offer decisions. This is a scaffold: there is no enabled scheduler loop, active live scraper deployment, AI processing, Slack delivery, or bundled offer data. No production access is configured. The browser does not implement metrics, feedback, or other write endpoints. A bounded fixture-injectable acquisition tick exists behind an explicit CLI command (see the Milestone 1 section below).

## Local development (no Docker)

From the project directory, with Python 3.12+ and `uv` installed:

```sh
uv sync --extra dev
uv run --locked watcher validate-config
uv run --locked watcher migrate
uv run --locked watcher web
```

Open http://127.0.0.1:8000/ and stop the server with Ctrl-C. It will be empty until data is imported or another component records data; tests use synthetic fixtures only. The server defaults to loopback and has no authentication; do not expose it to a network or use it for production. `--host` and `--port` are optional local development overrides. Run tests with `uv run --locked --extra dev pytest`.

Both `watcher migrate` and `watcher web` use `configs/app.yaml`, overridden by `DATABASE_URL` when set. The default is the file `sqlite:///offer-watcher.db` relative to the working directory. For an isolated local database, for example:

```sh
export DATABASE_URL=sqlite:////absolute/path/to/offer-watcher-dev.db
uv run --locked watcher migrate
uv run --locked watcher web
```

Pass `--app` and `--watchers` to select config locations. YAML values may reference `${ENV_VAR}`; missing variables fail validation. Install the `postgres` extra if using a `postgresql+psycopg://` URL. Standalone `uv run alembic upgrade head` continues to use `alembic.ini` rather than application config or `DATABASE_URL`.

The supported processed review statuses are exactly `approved` and `rejected`; they appear by default. The status filter can also show other stored statuses, including `pending`. Date filters apply to first-seen UTC dates. Stage filters match the final offer stage. Reasons and model names are shown only when explicitly recorded; raw event details are never displayed. These fields are a storage contract for a future producer, not evidence that one exists. Review and delivery statuses remain separate. Events are append-only by application convention; the importer writes snapshot events but there is no database enforcement. Database timestamps are naive UTC on disk and timezone-aware UTC in ORM objects; input must be timezone-aware.


## Import legacy history

Choose an explicit local destination and migrate it before importing; the importer never migrates it automatically:

```sh
export DATABASE_URL=sqlite:////absolute/path/to/local-history.db
uv run --locked watcher migrate
uv run --locked watcher import-legacy-sqlite /absolute/path/to/legacy-snapshot.db --watcher-id lego-vintage
uv run --locked watcher web
```

The command also accepts `--app` and `--watchers`. The source must be an existing SQLite file with the legacy `offers` columns, and is opened read-only in a transaction. Source and destination must be different files. The destination may be SQLite or PostgreSQL and must already be migrated. Existing offer identities are never overwritten; rerunning the import adds no duplicate events. Each newly imported offer gets one synthetic `legacy_snapshot` event at its last-update timestamp, recording its original status, not a reconstruction of processing history. Posted and rejected offers become approved and rejected; all other statuses become archived. Delivery is never pending. Stage and reason are preserved; unparseable prices are left empty and no currency conversion is attempted. Runtime state and scrape runs are not imported. The browser hides raw event details, including the original legacy status.

## Review queue storage

`offer_watcher.repository.Repository` provides a storage-only ingestion and review queue API. Construct it with an explicit migrated database URL; constructing a SQLite repository enables WAL and foreign-key enforcement on its connections, so use an isolated database when experimenting. Migration is never automatic. `Observation` identities are `(watcher_id, platform, listing_id)` and its explicit prefilter verdict is `rejected`, `needs_triage`, `needs_detail`, or `pending_review`, with a required reason. Initial offers and events commit together; duplicates never replace data or decisions. Only active, pending-delivery, non-imported duplicates may advance `last_seen_at`.

`claim(stage, owner, limit, lease_seconds)` claims bounded review work with expiring, unique fencing tokens. `complete(claim, target, reason)` checks the unexpired token and atomically appends a transition event. Legal paths are triage to detail/rejected, detail to pending review/rejected, and review to approved/rejected. Archived, approved, rejected, and imported history is never claimed. The repository does not send or claim notifications, and does not change delivery status during review. SQLite uses atomic updates and PostgreSQL uses `SKIP LOCKED`; PostgreSQL runtime concurrency has not been exercised. Lease times use the database clock and are returned as aware UTC; PostgreSQL timestamps are explicitly converted to UTC. Events remain append-only by application convention, not a database constraint. There are no review workers or notification delivery wired into the CLI.

## Offline OLX saved-HTML ingestion

`offer_watcher.listings` defines the platform-neutral `NormalizedListing`, `ListingPrice`, `ParseResult`, and `ListingAdapter` contract. `offer_watcher.olx.OlxHtmlAdapter` parses a saved OLX results page without fetching URLs; it reads the double-encoded `window.__PRERENDERED_STATE__` `listing.listing.ads` list. Missing or malformed state and non-list ads are rejected as a bad page shape, while an empty ads list is valid. Individually malformed ads with invalid ids or links are skipped and counted; non-object ads are counted as malformed. Links must be absolute http(s) URLs on the exact hosts `olx.pl` or `www.olx.pl`, without credentials; every other host, relative link, and malformed URL is skipped. It retains only identity, title, URL, price, and time fields, never descriptions or seller/contact fields.

`offer_watcher.prefilter` applies the deterministic rules: explicit swap-only offers are rejected; explicit free offers use 0 PLN; other offers require a finite, non-negative Decimal `regularPrice` in PLN with an inclusive cap of 60 PLN. Freshness uses Europe/Warsaw time: midnight through 05:59 is 6 hours, 06:00 onward is 2 hours, with window boundaries inclusive. A timezone-aware posting timestamp not after `now` is valid; otherwise a timezone-aware refresh timestamp must not be before posting or after `now`, and it must be within the window. Rejections carry explicit reasons. `offer_watcher.ingestion` sends candidates through the existing `Repository` as `pending_review` and rejections as `rejected` with their reasons, so identities are deduplicated and no approval or delivery transition occurs. Without a supplied catalog, prefilter behavior is unchanged and makes no catalog/set-matching claim.

Use an explicit, separate, already-migrated local SQLite file. The command does not use the `app.yaml` database URL, `DATABASE_URL`, or the default `offer-watcher.db`, and refuses that default file plus memory databases, non-SQLite URLs, symlinks, and hardlink aliases. When the configured `--app` and `--watchers` paths exist (defaults `configs/app.yaml` and `configs/watchers`), it loads the named watcher's domain policy (exclusions, year window, keywords/prompts) from YAML; otherwise it falls back to the config-less prefilter defaults. Pass a timezone-aware ISO-8601 `--now` for deterministic fixture runs; it is optional and defaults to the current UTC time. Stored repository timestamps still use the database clock.

```sh
DATABASE_URL=sqlite:////absolute/path/to/olx-scratch.db uv run --locked watcher migrate
uv run --locked watcher ingest-olx-html /absolute/path/to/saved-olx-page.html \
  --database /absolute/path/to/olx-scratch.db --watcher-id lego-vintage \
  --now 2026-01-15T11:00:00Z
```

The command prints parsed/skipped counts with malformed id/link breakdown plus newly queued, newly rejected, and duplicate counts. Rerunning the same fixture against the same database is a deduplicated replay: no new rows or events are created. It only reads the saved HTML file and never fetches network URLs. Tests use migrated SQLite files under temporary directories only and self-contained temporary default/alias files; they do not open the populated default database. `tests/fixtures/olx_saved.html` is a synthetic fixture with double-encoded state.

## Optional local Rebrickable catalog prefilter

The offline CLI accepts an optional `--catalog DIR` pointing to a local directory containing both `sets.csv.gz` and `themes.csv.gz` from Rebrickable. No catalog data is bundled and nothing is downloaded; only the tiny synthetic fixtures under `tests/fixtures/rebrickable/` are included for tests. Without `--catalog`, the command and prefilter behave exactly as before, with the `prefilter passed` reasons.

```sh
uv run --locked watcher ingest-olx-html /absolute/path/to/saved-olx-page.html \
  --database /absolute/path/to/olx-scratch.db --watcher-id lego-vintage \
  --now 2026-01-15T11:00:00Z --catalog /absolute/path/to/rebrickable-csv-dir
```

The loader is also available as `offer_watcher.catalog.load_catalog(sets_path, themes_path)` or `load_catalog_dir(directory)`. Both files must be readable gzip UTF-8 CSVs with the required headers (`sets.csv.gz`: `set_num,name,year,theme_id`; `themes.csv.gz`: `id,name,parent_id`). Missing files, unreadable gzip/CSV, missing columns, blank required fields, invalid years, duplicate set numbers or theme IDs, unknown theme references, self-parents, and theme ancestry cycles raise `ValueError`; a supplied catalog is validated before any HTML parsing, database write, or queue insertion, so an invalid catalog fails the CLI with exit code 1 and leaves the scratch queue untouched.

The catalog indexes all years so modern and pre-1994 sets are recognized, then applies the watcher's configured vintage policy from `rules.params`: inclusive `min_year`-`max_year` bounds and case-insensitive `excluded_themes` names (matching a set's own theme or any of its theme ancestors). Adding or removing an excluded theme is therefore a watcher YAML change only; offline ingestion without a watcher config uses the catalog's default year window (1994-2002) and no excluded themes. Identity is deliberately conservative and title-only: numeric set identifiers are considered only when explicitly anchored as a set reference (for example `LEGO 1001`, `LEGO zestaw 1001`, `LEGO nr 1001`, leading `1001 LEGO ...`, or comma/slash/plus continuation after such a reference), and numbers used as prices, piece counts, quantities, or dates are ignored. Exact `-N` suffixes are honored; reused base numbers require an exact suffix or a unique exact catalog name in the listing title. Exact multi-word catalog names are used only when the title has no numeric tokens. Explicit accessory-only titles are not treated as set identity: box-, manual-, minifigure/figure- and parts-only offers marked with `only`/`just`/`tylko`/`wyłącznie`/`same`/`sam...`, empty boxes (`puste pudełko`/`empty box`), manual-to-set phrases (`instrukcja do LEGO ...`), `na części`/`for parts`, figure-and-accessory phrases, explicit accessory lists such as `pudełko i instrukcja`, and legacy bare-ending manual titles are withheld from catalog identity. Titles that merely mention those items positively remain set evidence: inclusion cues (`z`/`with`/`and`/`i`/`included`/`complete`/`w komplecie`), incomplete sets (`bez`/`brak`/`brakuje`/`no`/`missing`/`niekompletny`), negated only markers (`nie tylko`/`not only`), numeric quantities such as `– 2 figurki` or `– 500 części`, and mixed lots stay matched or pending rather than being rejected on keyword presence. Recognized eligible sets produce `pending_review` with `prefilter passed; catalog match <set_num>`; missing identity produces `prefilter passed; catalog identity not confirmed`; ambiguous or mixed evidence produces `pending_review` with `prefilter passed; ambiguous catalog identity`; a mixed listing with any eligible set stays pending even if another matched set is out of policy. Only when every strongly recognized identity is out of policy does the offer become `rejected`, with deterministic reasons `catalog set outside <min_year>-<max_year> vintage range` (1994-2002 for the default configuration), `catalog set in excluded theme`, or `catalog set outside vintage policy (year and excluded theme)`; strongly anchored ONLY-item titles become `rejected` with `catalog listing is accessory-only`, while mixed or ambiguous accessory mentions stay pending through the broader identity veto. Those reasons flow through the existing `Observation.reason` into the `offers` row and appended `ingested` event without schema changes; no identity is ever approved.

Watcher configuration is authoritative: `rules.params` carries domain policy (year window, excluded themes, confidence, apparel brands, suspicious title tokens), `rules.include`/`rules.exclude` drive generic keyword allow/block lists (merged with `params.allow_keywords`/`block_keywords`; regex lists stay in params), `ai.*` selects models and prompts, and `platforms.*` sets queries, pacing, caps, timeouts and retries. `app.yaml` configures `catalog.url`/`max_age_seconds`/`timeout_seconds` and `fx.max_age_days`. Changes are YAML-only and apply after a process restart/reload, without rebuilding the image.

Limitations: matching reads the listing title only because the OLX adapter intentionally does not retain descriptions (or seller/contact fields), so no narrowly anchored seller-description corroboration is performed; enabling it would require changing that privacy contract. Title heuristics remain deliberately conservative and keyword/phrase-based: they do not understand arbitrary Polish/English inflections or negation beyond the anchored patterns above, so uncertain box/manual/minifig/parts mentions, ambiguous identities, and mixed lots stay pending with `catalog identity not confirmed` (or a confirmed match when a construction set is merely described as including those items) rather than being rejected; strongly anchored ONLY-item titles are rejected as `catalog listing is accessory-only`. Unsupported explicit phrasings that fall outside the anchored patterns also stay pending; nothing is approved. There is no general NLP, language model, fuzzy name search, image analysis, or additional catalog columns. It does not reproduce every legacy monitor heuristic (description-based references, full Polish figure/gadget phrase coverage, the broader legacy excluded-theme list such as Gear/Books/Collectible Minifigures/Galidor, and its hardcoded figure-only set IDs). Subtheme/year ambiguity is intentionally left pending for review, and a catalog is only as authoritative as the supplied local CSV snapshot.

## Offline Vinted saved-HTML ingestion

`offer_watcher.vinted.VintedHtmlAdapter` (also `parse_vinted_saved_page`) conforms to the `offer_watcher.listings.ListingAdapter` seam and parses saved Vinted catalog HTML text locally. It never fetches pages, follows links, loads cookies, retries, or solves challenges. The bounded format recognized from the reference catalog is the `data-testid="product-item-id-<id>"` card with `--overlay-link`, `--price-text`, and optional `--image--img` children. Older/other card variants outside this bounded structure are ignored.

Card IDs must be positive numeric values (1-20 digits, no leading zero). Links may be relative `/items/<id>-slug?query` or absolute http(s) URLs whose exact host is `vinted.pl` or `www.vinted.pl`, without credentials or fragments; the item ID in the link must match the card ID. Accepted links are canonicalized to `https://www.vinted.pl/items/<id>` with slug and query removed. Other hosts, mismatched IDs, malformed links, and missing links are skipped and counted; invalid IDs are counted separately. A card without a `--price-text` element is counted as malformed. The optional title is taken from the product image `alt` before a localized `, marka:` / `, brand:` suffix; otherwise it is absent.

Prices retain only catalog display evidence: an explicit display currency (for example `zł`/`PLN` as PLN, `€` as EUR, or an explicit three-letter code such as DKK) plus a Decimal amount. Unknown text, malformed amounts, and bare numbers without a currency become `ListingPrice('unknown')`; non-PLN currencies are never treated as PLN. No timestamps, descriptions, seller/contact data, photo metadata, exchange rates, approvals, or notifications are produced or inferred: `posted_at` and `refreshed_at` are always absent.

A saved page with a canonical `/session-refresh` link raises the distinct `VintedInterstitialError`. A page with no recognized bounded cards raises `VintedMalformedError` rather than returning an empty result. Confirmed empty-search detection is intentionally not implemented: no empty-catalog marker has been verified from a saved fixture, so guessing one is avoided and zero-card pages remain unrecognized. Other blocked/challenge HTML is likewise not specifically identified. Tests use self-contained synthetic fixtures under `tests/fixtures/` (`vinted_catalog_synthetic.html`, `vinted_interstitial_synthetic.html`).

`watcher ingest-vinted-html FILE --db FILE` ingests a saved Vinted catalog page into an explicit, separate, already-migrated local SQLite file using the same guard as OLX: it does not use `configs/app.yaml`, `DATABASE_URL`, or the default `offer-watcher.db`, and refuses that default file plus memory databases, non-SQLite URLs, symlinks, and hardlink aliases. `--watcher-id` is optional (default `lego-vintage`); `--database` is accepted as an alias for `--db`. The HTML is parsed before any queue write: interstitial and malformed/zero-card pages fail with exit code 1 and leave no offers or events. Every accepted card enters `needs_detail` with the durable reason `detail must verify price and freshness`, delivery status `pending`, and no triage, approval, or delivery transition; the rows can be claimed at the `needs_detail` stage through the existing repository lease API. Catalog display prices are never used to reject or approve: amounts above the 60 PLN OLX cap, non-PLN currencies, and unknown price text all stay in `needs_detail`. No authoritative `original_price`, `original_currency`, or `price_pln` is populated from display text, and no display-evidence column or migration is added. No posting or refresh timestamps are invented. Rerunning the same fixture against the same database is a deduplicated replay through the repository: no new offers or events are created. The command only reads the saved HTML file, never fetches network URLs, and does not run triage, delivery, or production wiring.

```sh
DATABASE_URL=sqlite:////absolute/path/to/vinted-scratch.db uv run --locked watcher migrate
uv run --locked watcher ingest-vinted-html /absolute/path/to/saved-vinted-page.html \
  --db /absolute/path/to/vinted-scratch.db --watcher-id lego-vintage
```

Limitations: this slice is intentionally narrow. Display prices are retained only in the parsed `NormalizedListing` and are not persisted as authoritative price evidence because the current schema has no separate field for unverified display evidence; detail-stage verification must obtain price and freshness separately. Vinted parser output still supplies no posting or refresh timestamps, so freshness is never evaluated at ingestion time and nothing is rejected for missing timestamps. Only the bounded synthetic card markup is recognized; confirmed empty catalogs, other card variants, and arbitrary challenge pages are not identified beyond the interstitial and malformed/zero-card failures. Tests use migrated SQLite files under temporary directories only and never open the populated default database.

## Offline Vinted saved item detail verification (library only)

`offer_watcher.vinted_detail.parse_vinted_item_page(text, expected_listing_id)` parses saved Vinted item HTML with the standard library only. It never fetches pages, follows links, loads cookies, or reads the populated default database. Product/Offer JSON-LD (`@type` `Product`, with exactly one `Offer`) is the authoritative detail price and currency source; `price` must be a finite non-negative decimal and `priceCurrency` an explicit three-letter code (normalized to uppercase). Malformed JSON-LD, missing or ambiguous Product/Offer data, malformed price/currency, and unparseable HTML are rejected with `VintedDetailMalformedError` or `VintedDetailAmbiguousError`. Session-refresh pages raise `VintedDetailInterstitialError`. Identity is validated before acceptance: every present canonical link, `og:url`, and Product/Offer `url` must be an absolute `http(s)` URL on `vinted.pl` or `www.vinted.pl` without credentials, query, or fragment, whose `/items/<id>` path matches the exact expected listing ID (slug suffixes are allowed). Any mismatch raises `VintedDetailIdentityError`, malformed identity data raises `VintedDetailMalformedError`, and a page with no canonical identity evidence raises `VintedDetailAmbiguousError`.

Explicit freshness evidence is limited to timezone-aware ISO-8601 values: a `datetime` attribute on/near `itemprop="upload_date"` (or nested `<time datetime>`), and optional Product/Offer `datePosted`/`datePublished` JSON-LD fields. Naive or malformed timestamps are rejected, conflicting explicit timestamps raise `VintedDetailAmbiguousError`, and multiple equal instants with different offsets are accepted. When no explicit timestamp exists, a measured relative age label from the upload-date area (for example `36 min ago`, `1 godz.`, `2 dni`, `5 days ago`) is stored as `age_label` and evaluated against the configured day/night freshness window without fabricating a timestamp. Unit-only labels such as `godziny`, calendar-only labels such as `wczoraj`, and missing labels are unverifiable and stay `needs_detail`; `posted_at` remains `None`.

`offer_watcher.vinted_detail.evaluate_vinted_detail(detail, now, max_price=60, *, catalog=None)` classifies verified detail evidence. A verified PLN price above the inclusive cap is rejected; a verified explicit posting timestamp outside the Europe/Warsaw freshness window is rejected; missing or future timestamps, ambiguous evidence, and non-PLN currencies stay `needs_detail` with no FX conversion. Verified eligible candidates (price and freshness, optionally catalog prefilter) return `pending_review`. No approval, delivery, or notification transition is performed.

`offer_watcher.vinted_detail.complete_vinted_detail(repository, claim, html_text, now, max_price=60, *, catalog=None)` is the narrow offline queue integration. It requires a fenced `needs_detail` claim for a `vinted` offer, uses that offer's stored listing ID as the expected identity, and validates the saved HTML before any decision. Pending-review or rejected outcomes call `Repository.complete(...)` with `original_price`, `original_currency`, and `price_pln` persisted atomically in the same transaction as the transition and its audit event. Missing/ambiguous/unsupported-currency/malformed/interstitial/mismatch evidence stays in `needs_detail`; `Repository.record_detail_incomplete(claim, reason)` clears the lease under the same fence and appends a `detail_incomplete` audit event so the row can be claimed again. `Repository.claimed_offer(claim)` checks the live fence before parsing. Expired or replaced claims raise `StaleClaim` without mutation; event-insert failures roll back the transition and price evidence together. There is no new CLI in this slice, and ingest-vinted-html behavior is unchanged. Tests use synthetic saved detail fixtures and isolated temporary migrated SQLite files only.

## Bounded acquisition scheduler (Milestone 1)

This milestone adds a bounded, fixture-injectable scheduler tick; it does not
call an AI model, send notifications, start a continuous loop, or change any
production job. Manual saved-page commands (`ingest-olx-html`,
`ingest-vinted-html`) keep their existing behavior and input contracts.

### Interfaces and transports

- `offer_watcher.listings.NormalizedListing` keeps its existing fields and adds
  optional `image_urls` (validated public photo references), `age_label`, and
  `captured_at`. `OlxHttpAdapter` and `VintedBrowserAdapter` extend the existing
  adapter seam (`parse_saved_page`) with bounded `fetch_search`/`fetch_detail`
  methods.
- `offer_watcher.transports` contains `UrllibHttpTransport` (bounded OLX HTTP),
  `PlaywrightBrowserTransport` (lazy Playwright Chromium for Vinted, no proxy or
  challenge bypass), and `FixtureTransport` for deterministic local runs. An
  initial off-host URL and every HTTP redirect destination are rejected before
  the request is opened; Playwright aborts off-host main-frame navigation before
  it is sent, and the adapters supply the allowed OLX/Vinted hosts. A fixture
  manifest is a JSON object with a `responses` map from exact URL to
  `{status, headers, body_file|body, final_url}`.
- A blocked, rate-limited, off-host, off-route, session-refresh, or unrecognized
  page raises a classified acquisition failure and never becomes an empty
  result. No partial search batch is ingested when a search page fails.
- 403 and `/session-refresh` persist a database hold (per watcher/platform);
  holds outrank `--force`. 429 persists a database backoff honoring
  `Retry-After` (seconds or HTTP-date) with platform defaults from config.
- Overlapping ticks are prevented by a database-backed tick lock with a unique
  per-acquisition token required on release. The lock TTL derives from the
  configured request timeout, a background heartbeat renews it while work is in
  flight, and the lock is rechecked before every external fetch. Every
  scheduling-state write (`next_run`, run summary, hold, backoff) is fenced in
  the same transaction by the exact unexpired owner/token; an expired or
  superseded tick returns `lock_lost` and cannot overwrite the successor's
  state. Run summaries are stored in `scrape_runs.summary`; holds, backoffs,
  next-run timestamps live in `runtime_state`.
- Vinted detail claims are scoped to the tick's watcher and `vinted` platform
  and claimed one at a time (bounded by `max_detail_fetches`), with a lease
  longer than the request timeout. A 403/429/interstitial hold therefore cannot
  strand unprocessed claims, and a lease that expires during a fetch is fenced
  through `StaleClaim` without overwriting a newer claim.
- Vinted detail failures that are not a global 403/429/interstitial (for
  example missing timestamp, missing FX rate, malformed/mismatched detail) stay
  in `needs_detail` with a durable `offers.defer_until` retry delay so the same
  lease is not reclaimed immediately. Offline library calls keep the old
  immediate-reclaim default (`retry_after_seconds=0`).

### Configured tick

Platform config fields now wired by the tick: `queries`,
`interval_seconds`, `max_search_pages`, `max_detail_fetches`,
`detail_retry_delay_seconds`, `detail_max_attempts`, `detail_max_age_hours`,
`retry_after_default_seconds`, `detail_retry_after_default_seconds`,
`request_timeout_seconds`, and optional `transport`. Rules fields wired: `max_price` (default 60 PLN inclusive) and
`day_freshness_hours` / `night_freshness_hours` (defaults 2/6 to match the
legacy checkout; see the comparison document before changing for live use).
Freshness `2/6` at Warsaw midnight–06:00 vs 06:00 onward is unchanged by
default.

```sh
export DATABASE_URL=sqlite:////absolute/path/to/scheduler-scratch.db
uv run --locked watcher migrate
# Deterministic fixture tick (no network access)
uv run --locked watcher tick --database /absolute/path/to/scheduler-scratch.db \
  --platform olx --now 2026-01-15T11:00:00Z \
  --fixtures tests/fixtures/tick_fixtures.json
uv run --locked watcher tick --database /absolute/path/to/scheduler-scratch.db \
  --platform vinted --now 2026-01-15T11:00:00Z \
  --fixtures tests/fixtures/tick_fixtures.json --max-detail-fetches 1
# Inspect or explicitly clear persisted state
uv run --locked watcher state --database /absolute/path/to/scheduler-scratch.db \
  --platform vinted
uv run --locked watcher clear-hold --database /absolute/path/to/scheduler-scratch.db \
  --platform vinted --backoff
```

The tick command refuses the default `offer-watcher.db`, memory databases,
non-SQLite URLs, symlinks and hardlink aliases, and requires an explicit
migrated local SQLite file. Without `--fixtures`, it uses the configured live
transport; do not run live probes without separate approval. `--force` ignores
only the configured interval; persists holds and backoffs still stop the tick.

### Vinted triage handoff and photo references

`offer_watcher.triage.route_vinted_card` routes Vinted catalog cards without
calling AI: a title with an explicit set number enters `needs_detail`;
an unnumbered card with at least one validated `https://*.vinted.net` catalog
photo enters `needs_triage` for the future vision step; an unnumbered card with
no usable photo evidence stays out of the vision queue and enters
`needs_detail` with an explicit reason. Photo references are bounded (max 3),
validated for scheme/host/credentials, and stored as a JSON list on
`offers.image_urls`; card display prices are still never authoritative.
The saved-page `ingest-vinted-html` command retains its previous all-detail
behavior.

### Vinted detail FX and freshness

`offer_watcher.fx` loads an operator-provided source-dated NBP Table A export
(`{"effective_date":"YYYY-MM-DD","table":"A","rates":{"EUR":"4.4513"}}` or the
NBP API list shape). Non-PLN detail prices are converted only when the export
has an explicit rate, its effective date is not in the future, and it is no more
than 7 days old at verification time (Warsaw date). The NBP Table A cache is
refreshed at most every 6 hours; a cache not successfully refreshed for more
than 7 days is treated as outdated and refresh/missing/stale troubles are logged
at warning level. Converted PLN is rounded to
0.01 with `ROUND_HALF_UP`, compared to the same inclusive 60 PLN cap, and the
catalog prefilter for non-PLN offers receives the verified converted PLN amount
while `original_price` / `original_currency` preserve the detail price. The rate
date is carried in the durable reason. Missing/stale/future/unknown rates
stay `needs_detail` with a retry delay; no price or timestamp is fabricated.
Vinted item pages normally expose only a relative age label; measured labels
supported by the parser are evaluated against the same day/night freshness
window, while unit-only, calendar-only, conflicting, or missing labels remain
`needs_detail`. Deterministic detail-evidence failures are bounded by
`platforms.vinted.detail_max_attempts` (default 3): after that many
`detail_incomplete` attempts the offer is terminally rejected with an explicit
reason; FX-unavailable and future-timestamp retries remain unbounded.
Vinted detail HTTP 404/410 responses are treated as terminal deleted/gone
listings and rejected immediately with an explicit reason; other acquisition
failures stay retryable and include the HTTP status in their durable reason.
Vinted card ingestion applies the catalog veto immediately for recognized
set-number cards: out-of-policy years, excluded themes, and accessory-only
listings reject without a detail fetch. Eligible detail claims rotate
newest-first and `needs_detail` rows older than `detail_max_age_hours` (default
24) are archived as `detail_expired`, so stale backlog cannot block fresh
offers. Review-stage offers that require vision but have no usable image URLs
are requeued up to three times, then terminally rejected instead of looping
forever; this covers OLX promoted search cards whose `photos` array is empty
even when the listing page has photos. All cards ingested in one search tick
share one batch timestamp for stable ordering.

Migration `0004_acquisition` adds `offers.image_urls`, `offers.defer_until`
(indexed), and `scrape_runs.summary`. Existing schemas upgrade through normal
`watcher migrate`; no data is backfilled and existing rows keep working.

See `docs/legacy-rules-comparison.md` for the source-by-source rule comparison,
unresolved policy decisions (including the 2h/6h vs 24h/6h freshness conflict),
and the list of items that still block live acquisition. The rewritten
implementation has not been checked against the active AI Center source or
settings.
