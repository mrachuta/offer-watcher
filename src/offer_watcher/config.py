"""Strict YAML configuration with post-parse scalar environment expansion."""
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ConfigError(Exception):
    pass


def normalize_database_url(url: str) -> str:
    """Map bare postgresql:// URLs to the installed psycopg driver."""
    if isinstance(url, str):
        for prefix in ('postgresql://', 'postgres://'):
            if url.lower().startswith(prefix):
                return 'postgresql+psycopg://' + url[len(prefix):]
    return url


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DatabaseConfig(StrictModel):
    url: str = "sqlite:///./data/watcher.sqlite3"


class LiteLLMConfig(StrictModel):
    base_url: str = "https://litellm.example.com/v1"
    api_key: str | None = None
    ca_bundle_path: str | None = None
    timeout_seconds: float = Field(default=120, gt=0, le=600)


class WebConfig(StrictModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)


class FxConfig(StrictModel):
    max_age_days: int = Field(default=7, ge=1, le=30)
    file: str | None = None


class CatalogConfig(StrictModel):
    url: str = "https://cdn.rebrickable.com/media/downloads/"
    max_age_seconds: int = Field(default=86400, ge=60, le=2592000)
    timeout_seconds: float = Field(default=60, gt=0, le=300)


class AppConfig(StrictModel):
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    litellm: LiteLLMConfig = Field(default_factory=LiteLLMConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    fx: FxConfig = Field(default_factory=FxConfig)
    catalog: CatalogConfig = Field(default_factory=CatalogConfig)
    data_dir: str = "data"
    # Legacy single-key form kept for existing deployments and tests.
    database_url: str | None = None

    @model_validator(mode="after")
    def _resolve_database_url(self):
        if self.database_url is None:
            self.database_url = self.database.url
        else:
            self.database.url = self.database_url
        self.database_url = normalize_database_url(self.database_url)
        self.database.url = self.database_url
        return self


class PlatformConfig(StrictModel):
    interval_seconds: int = Field(gt=0)
    queries: list[str] = Field(default_factory=list)
    query: str | list[str] | None = None
    max_search_pages: int = Field(default=1, ge=1, le=10)
    max_detail_fetches: int = Field(default=3, ge=0, le=50)
    detail_interval_seconds: float = Field(default=4, ge=0, le=120)
    search_interval_seconds: float = Field(default=0, ge=0, le=120)
    price_buffer_pln: float = Field(default=0, ge=0)
    detail_retry_delay_seconds: int = Field(default=300, ge=0, le=86400)
    detail_max_attempts: int = Field(default=3, ge=1, le=50)
    detail_max_age_hours: int = Field(default=24, ge=1, le=168)
    retry_after_default_seconds: int = Field(default=900, ge=1, le=86400)
    detail_retry_after_default_seconds: int = Field(default=3600, ge=1, le=86400)
    request_timeout_seconds: float = Field(default=30, gt=0, le=120)
    transport: Literal['http', 'browser'] | None = None

    @model_validator(mode="after")
    def _resolve_query(self):
        if not self.queries and self.query is not None:
            self.queries = [self.query] if isinstance(self.query, str) else list(self.query)
        if not self.queries or any(not isinstance(q, str) or not q.strip() for q in self.queries):
            raise ValueError("platform requires at least one non-empty query")
        return self


class RulesConfig(StrictModel):
    include: list[str] = []
    exclude: list[str] = []
    keywords: list[str] = []
    max_price: float | None = Field(default=None, ge=0)
    day_freshness_hours: int = Field(default=2, ge=1, le=168)
    night_freshness_hours: int = Field(default=6, ge=1, le=168)
    params: dict[str, Any] = Field(default_factory=dict)


class AIStep(StrictModel):
    """Legacy ``ai.step1``/``ai.step2`` shape."""
    enabled: bool = False
    model: str = ""
    prompt: str = ""


class Step1TriageConfig(StrictModel):
    enabled: bool = False
    model: str = ""
    batch_size: int = Field(default=8, ge=1, le=100)
    max_images_per_offer: int = Field(default=3, ge=1, le=10)
    max_images_per_request: int = Field(default=8, ge=1, le=64)
    prompt: str = ""


class Step2ReviewConfig(StrictModel):
    enabled: bool = False
    text_model: str = ""
    vision_model: str = ""
    batch_size: int = Field(default=8, ge=1, le=100)
    max_images_per_offer: int = Field(default=4, ge=1, le=10)
    max_images_per_request: int = Field(default=8, ge=1, le=64)
    prompt: str = ""


class AIConfig(StrictModel):
    step1_triage: Step1TriageConfig = Field(default_factory=Step1TriageConfig)
    step2_review: Step2ReviewConfig = Field(default_factory=Step2ReviewConfig)
    step1: AIStep | None = None
    step2: AIStep | None = None

    @model_validator(mode="after")
    def _resolve_legacy(self):
        if self.step1 is not None and not self.step1_triage.model_fields_set:
            self.step1_triage = Step1TriageConfig(
                enabled=self.step1.enabled, model=self.step1.model, prompt=self.step1.prompt)
        if self.step2 is not None and not self.step2_review.model_fields_set:
            self.step2_review = Step2ReviewConfig(
                enabled=self.step2.enabled, text_model=self.step2.model,
                vision_model=self.step2.model, prompt=self.step2.prompt)
        return self


class NotifierConfig(StrictModel):
    type: Literal['slack', 'dry_run'] = 'dry_run'
    channel: str = ""
    timeout_seconds: float = Field(default=30, gt=0, le=120)


class SlackConfig(StrictModel):
    channel: str


class GenericParams(StrictModel):
    """Typed ``rules.params`` for a generic watcher."""
    allow_keywords: list[str] = Field(default_factory=list)
    block_keywords: list[str] = Field(default_factory=list)
    allow_regex: list[str] = Field(default_factory=list)
    block_regex: list[str] = Field(default_factory=list)
    min_confidence: float = Field(default=0.5, ge=0, le=1)
    triage_prompt: str = ""
    review_prompt: str = ""

    @field_validator('allow_regex', 'block_regex')
    @classmethod
    def _validate_regex(cls, value):
        for pattern in value:
            if not isinstance(pattern, str) or not pattern.strip():
                raise ValueError('regex patterns must be non-empty strings')
            try:
                re.compile(pattern, re.I)
            except re.error as exc:
                raise ValueError(f'invalid regex pattern: {exc}') from None
        return value


class LegoVintageParams(StrictModel):
    """Typed ``rules.params`` for the LEGO vintage domain.

    Policy values (year window and excluded themes) live in watcher YAML so a
    new excluded theme never requires rebuilding the application.
    """
    region: str = "pan_eu"
    min_year: int = Field(default=1994, ge=1950, le=2100)
    max_year: int = Field(default=2002, ge=1950, le=2100)
    excluded_themes: list[str] = Field(default_factory=list)
    unconfirmed_min_confidence: float = Field(default=0.9, ge=0, le=1)
    apparel_brands: list[str] = Field(default_factory=lambda: [
        'nike', 'adidas', 'puma', 'reebok', 'zara', 'h&m', 'reserved', 'cropp',
        'house', 'mohito', 'bershka', 'pull&bear', 'stradivarius', 'sinsay',
    ])
    suspicious_title_tokens: list[str] = Field(default_factory=lambda: [
        'pudełk', 'pudelk', 'instrukcj', 'manual', 'uszkodz', 'brak', 'część', 'czesci',
        'części', 'podrób', 'podrob', 'replica', 'kopia', 'niekomplet',
    ])

    @field_validator('excluded_themes', 'apparel_brands', 'suspicious_title_tokens')
    @classmethod
    def _validate_excluded_themes(cls, value):
        names = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError('list entries must be non-empty strings')
            names.append(item.strip())
        return names

    @model_validator(mode='after')
    def _validate_bounds(self):
        if self.min_year > self.max_year:
            raise ValueError('min_year/max_year bounds are invalid')
        return self


class WatcherConfig(StrictModel):
    id: str = Field(min_length=1)
    enabled: bool = False
    domain: str = 'lego_vintage'
    currency: Literal['PLN'] = 'PLN'
    max_price_pln: float | None = Field(default=None, ge=0)
    max_age_hours: int | None = Field(default=None, ge=1, le=168)
    # Retained for compatibility with previously shipped watcher YAML; currently unused.
    tier2_max_age_hours: int | None = Field(default=None, ge=1, le=168)
    repost_dedupe: bool = False
    platforms: dict[str, PlatformConfig] = Field(min_length=1)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)
    slack: SlackConfig | None = None
    # Retained for compatibility; app.yaml data_dir is used for watcher caches.
    data_dir: str | None = None

    @model_validator(mode="after")
    def _resolve_notifier(self):
        if self.slack is not None:
            explicit = bool(self.notifier.model_fields_set)
            if not self.notifier.channel:
                self.notifier.channel = self.slack.channel
            if not explicit:
                self.notifier.type = 'slack'
        return self

    @model_validator(mode="after")
    def _validate_domain_params(self):
        if self.domain == 'lego_vintage':
            self.lego_params()
        elif self.domain == 'generic':
            self.generic_params()
        return self

    @model_validator(mode="after")
    def _validate_platforms(self):
        known = {'olx', 'vinted'}
        unknown = set(self.platforms) - known
        if unknown:
            raise ValueError(f"unknown platform(s): {', '.join(sorted(unknown))}")
        vinted_only = {
            'max_detail_fetches', 'detail_interval_seconds', 'detail_retry_delay_seconds',
            'detail_max_attempts', 'detail_max_age_hours',
            'detail_retry_after_default_seconds', 'transport',
        }
        olx = self.platforms.get('olx')
        if olx is not None:
            unsupported = vinted_only & set(olx.model_fields_set)
            if unsupported:
                raise ValueError(
                    f"platform olx does not support: {', '.join(sorted(unsupported))}")
        return self

    @property
    def keyword_rules(self):
        """Effective case-insensitive title keyword allow/block lists from rules."""
        allow = [*self.rules.include, *self.rules.keywords]
        return allow, list(self.rules.exclude)

    def lego_params(self) -> LegoVintageParams:
        return LegoVintageParams.model_validate(self.rules.params or {})

    def generic_params(self) -> GenericParams:
        return GenericParams.model_validate(self.rules.params or {})

    def price_cap(self):
        """Inclusive PLN cap: max_price_pln, else rules.max_price, else 60."""
        from decimal import Decimal
        value = self.max_price_pln if self.max_price_pln is not None else self.rules.max_price
        try:
            cap = Decimal(str(60 if value is None else value))
        except Exception:
            raise ValueError('price cap must be a finite non-negative number') from None
        if not cap.is_finite() or cap < 0:
            raise ValueError('price cap must be a finite non-negative number')
        return cap

    def day_window_hours(self) -> int:
        return self.max_age_hours or self.rules.day_freshness_hours

    def night_window_hours(self) -> int:
        return self.rules.night_freshness_hours

    def tier2_window_hours(self) -> int:
        return self.tier2_max_age_hours or self.day_window_hours()


_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value):
    if isinstance(value, str):
        def replace(match):
            name = match.group(1)
            if name not in os.environ:
                raise ConfigError(f"Missing environment variable: {name}")
            return os.environ[name]
        return _ENV.sub(replace, value)
    if isinstance(value, list):
        return [_expand(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand(item) for key, item in value.items()}
    return value


def _read(path):
    try:
        with path.open(encoding="utf-8") as file:
            return _expand(yaml.safe_load(file))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Unable to read valid YAML: {path}") from exc


def load_config(app_path: Path, watchers_dir: Path):
    app = AppConfig.model_validate(_read(Path(app_path)))
    if "DATABASE_URL" in os.environ:
        app.database_url = normalize_database_url(os.environ["DATABASE_URL"])
        app.database.url = app.database_url
    if "LITELLM_API_KEY" in os.environ and not app.litellm.api_key:
        app.litellm.api_key = os.environ["LITELLM_API_KEY"]
    directory = Path(watchers_dir)
    if directory.exists() and not directory.is_dir():
        raise ConfigError("Watcher path is not a directory")
    paths = sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")]) if directory.exists() else []
    watchers = [WatcherConfig.model_validate(_read(path)) for path in paths]
    ids = [watcher.id for watcher in watchers]
    if len(ids) != len(set(ids)):
        raise ConfigError("Duplicate watcher id")
    return app, watchers
