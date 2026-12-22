"""Strict YAML configuration with post-parse scalar environment expansion."""
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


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
    max_age_days: int = Field(default=3, ge=1, le=30)
    file: str | None = None


class AppConfig(StrictModel):
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    litellm: LiteLLMConfig = Field(default_factory=LiteLLMConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    fx: FxConfig = Field(default_factory=FxConfig)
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


class WatcherConfig(StrictModel):
    id: str = Field(min_length=1)
    enabled: bool = False
    domain: str = 'lego_vintage'
    currency: str = 'PLN'
    max_price_pln: float | None = Field(default=None, ge=0)
    max_age_hours: int | None = Field(default=None, ge=1, le=168)
    tier2_max_age_hours: int | None = Field(default=None, ge=1, le=168)
    repost_dedupe: bool = False
    platforms: dict[str, PlatformConfig] = Field(min_length=1)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)
    slack: SlackConfig | None = None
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
        params = self.rules.params or {}
        if 'min_year' in params or 'max_year' in params:
            try:
                low = int(params.get('min_year', 1950))
                high = int(params.get('max_year', 2100))
            except (TypeError, ValueError):
                raise ValueError('min_year/max_year must be integers') from None
            if not (1950 <= low <= high <= 2100):
                raise ValueError('min_year/max_year bounds are invalid')
        return self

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
