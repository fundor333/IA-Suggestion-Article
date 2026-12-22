"""Configuration.

Options live in a TOML file (see ``data/config.example.toml``). Secrets live in
``secrets.toml``, next to it (see ``data/secrets.example.toml``), or in the environment.
The feed collection, ``feeds.toml``, sits in the same folder (see ``gazzetta.sources.feed_collection``).
Environment variables override both files: they use the ``GAZZETTA_`` prefix and ``__`` between
nested keys, e.g. ``GAZZETTA_FRESHRSS__API_PASSWORD``.

The config file is looked up in this order: the ``--config`` option, the ``GAZZETTA_CONFIG``
variable, then ``~/.config/gazzetta/config.toml``. Missing files are fine: defaults and
environment variables are enough to run.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

DEFAULT_CONFIG_PATH = Path("~/.config/gazzetta/config.toml")
CONFIG_ENV_VAR = "GAZZETTA_CONFIG"
SECRETS_FILE_NAME = "secrets.toml"
FEEDS_FILE_NAME = "feeds.toml"


class ConfigurationError(RuntimeError):
    """A feature was used without the settings it needs."""


class ConfigFileError(ValueError):
    """A config or secrets file is not valid TOML; the message names the file."""


class _Section(BaseModel):
    """Base for config sections: reject unknown keys so typos surface immediately."""

    model_config = ConfigDict(extra="forbid")


class FreshRSSSettings(_Section):
    """Connection to the FreshRSS Google Reader API.

    FreshRSS is optional when the feed collection (``feeds.toml``) has feeds: leave ``url``
    and ``username`` empty to run on the collection alone.
    """

    url: str = ""
    """Base URL of the FreshRSS instance, e.g. ``https://rss.example.lan``."""
    username: str = ""
    api_password: SecretStr = SecretStr("")
    """The API password set in the FreshRSS profile (not the login password)."""
    verify_tls: bool = True
    timeout: float = 30.0
    page_size: int = Field(default=1000, ge=1, le=10000)

    @property
    def in_use(self) -> bool:
        """True when FreshRSS is meant to be used: its URL or user name is set."""
        return bool(self.url or self.username)

    @property
    def configured(self) -> bool:
        """True when enough is set to talk to FreshRSS."""
        return bool(self.url and self.username and self.api_password.get_secret_value())


class AppletuneSettings(_Section):
    """Saved links (positives) and blogroll (trusted sources) from appletune."""

    enabled: bool = True
    base_url: str = "https://appletune.fundor333.com"
    weight: float = 1.0


class HugoBlogSettings(_Section):
    """The owner's Hugo blog, read through its ``search.json`` index."""

    enabled: bool = True
    search_json_url: str = "https://fundor333.com/search.json"
    include_sections: list[str] = Field(default_factory=lambda: ["post", "micro", "now", "photos", "talk"])
    min_chars: int = 80
    weight: float = 0.5


class GhostBlogSettings(_Section):
    """The owner's Ghost blog, read through its RSS feed and posts sitemap."""

    enabled: bool = True
    base_url: str = "https://digitaltearoom.com"
    weight: float = 0.5


class FeedCollectionSettings(_Section):
    """Feeds that gazzetta downloads by itself, listed in ``feeds.toml``."""

    enabled: bool = True
    file: Path | None = None
    """The collection file; defaults to ``feeds.toml`` next to the config file."""

    @field_validator("file")
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None


class SourcesSettings(_Section):
    """Where positives come from and how much each source counts."""

    appletune: AppletuneSettings = Field(default_factory=AppletuneSettings)
    hugo_blog: HugoBlogSettings = Field(default_factory=HugoBlogSettings)
    ghost_blog: GhostBlogSettings = Field(default_factory=GhostBlogSettings)
    feeds: FeedCollectionSettings = Field(default_factory=FeedCollectionSettings)
    starred_weight: float = 0.8
    like_weight: float = 1.0
    refresh_blogs_days: int = 7
    fetch_missing_text: bool = True
    """Download the page of saved links that have no stored text."""


class EmbeddingSettings(_Section):
    """Local embedding model."""

    model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    """A fastembed model name, or ``hashing`` for the dependency-free lexical fallback."""
    cache_dir: Path | None = None
    """Where model files are downloaded; defaults to ``<data_dir>/models``."""
    batch_size: int = Field(default=64, ge=1)
    max_chars: int = Field(default=1500, ge=100)
    threads: int | None = None


class WeightsSettings(_Section):
    """Weights of the score components (see ``gazzetta.ranking.scoring``)."""

    clf: float = 1.0
    knn: float = 1.0
    src: float = 0.5
    fresh: float = 0.2
    neg: float = 1.0
    boost: float = 1.0


class RankingSettings(_Section):
    """How candidates are chosen, scored and selected."""

    daily_count: int = Field(default=10, ge=1, le=100)
    window_hours: int = Field(default=36, ge=1)
    include_read: bool = False
    max_per_feed: int = Field(default=2, ge=1)
    mmr_lambda: float = Field(default=0.7, ge=0.0, le=1.0)
    exploration_slots: int = Field(default=1, ge=0)
    exploration_ranks: tuple[int, int] = (10, 30)
    knn_k: int = Field(default=5, ge=1)
    half_life_days: float = Field(default=365.0, gt=0)
    negative_ratio: float = Field(default=10.0, gt=0)
    min_text_chars: int = Field(default=200, ge=0)
    enrich_top_k: int = Field(default=50, ge=0)
    dedup_threshold: float = Field(default=0.93, gt=0.0, le=1.0)
    freshness_tau_hours: float = Field(default=24.0, gt=0)
    dislike_threshold: float = Field(default=0.6, ge=0.0, lt=1.0)
    affinity_prior_strength: float = Field(default=20.0, gt=0)
    blogroll_bonus: float = 0.05
    weights: WeightsSettings = Field(default_factory=WeightsSettings)
    boost_keywords: dict[str, float] = Field(default_factory=dict)
    """Case-insensitive whole words or phrases and the score they add (negative values demote)."""
    mute_keywords: list[str] = Field(default_factory=list)
    """Items mentioning any of these words are never picked."""
    exclude_feeds: list[str] = Field(default_factory=list)
    """Feed ids (``feed/42``), feed URLs or exact feed titles to ignore."""
    exclude_categories: list[str] = Field(default_factory=list)
    exclude_links: list[str] = Field(default_factory=list)
    """Article links to ignore, whatever the feed: domains (``youtube.com``, subdomains included) or URL prefixes."""

    @model_validator(mode="after")
    def _check_ranks(self) -> RankingSettings:
        low, high = self.exploration_ranks
        if not 0 <= low < high:
            msg = "exploration_ranks must be two increasing, non-negative ranks"
            raise ValueError(msg)
        return self


class MarkdownDeliverySettings(_Section):
    """Markdown archive, one file per day."""

    enabled: bool = True


class WebDeliverySettings(_Section):
    """Static HTML page and Atom feed, served by any web server."""

    enabled: bool = False
    base_url: str = ""
    """Public URL of ``output_dir``; used for feed links and to skip the feed if you subscribe to it."""
    feed_days: int = Field(default=7, ge=1)
    title: str = "Gazzetta"


class FreshRSSLabelDeliverySettings(_Section):
    """Tag the picks in FreshRSS itself."""

    enabled: bool = False
    label: str = "Gazzetta"
    retention_days: int = Field(default=7, ge=1)


class TelegramDeliverySettings(_Section):
    """Daily message through a Telegram bot."""

    enabled: bool = False
    bot_token: SecretStr = SecretStr("")
    chat_id: str = ""
    api_url: str = "https://api.telegram.org"


class DeliverySettings(_Section):
    """All delivery channels."""

    catch_up_missed_days: bool = False
    """Make ``run`` pick and deliver every day missed since the last run, before today."""
    markdown: MarkdownDeliverySettings = Field(default_factory=MarkdownDeliverySettings)
    web: WebDeliverySettings = Field(default_factory=WebDeliverySettings)
    freshrss_label: FreshRSSLabelDeliverySettings = Field(default_factory=FreshRSSLabelDeliverySettings)
    telegram: TelegramDeliverySettings = Field(default_factory=TelegramDeliverySettings)


class FeedbackSettings(_Section):
    """Implicit and explicit feedback."""

    dislike_label: str = "Non fa per me"
    """FreshRSS label that marks an item as a negative example."""
    dislike_weight: float = 2.0
    implicit_negatives: bool = False
    """Treat picks that were neither saved nor starred as weak negatives."""
    implicit_negative_after_days: int = Field(default=7, ge=1)
    implicit_negative_weight: float = 0.3


class Settings(BaseSettings):
    """Root of the configuration tree."""

    model_config = SettingsConfigDict(
        env_prefix="GAZZETTA_",
        env_nested_delimiter="__",
        extra="forbid",
        validate_default=True,
    )

    data_dir: Path = Path("~/.local/share/gazzetta")
    output_dir: Path | None = None
    """Where the Markdown archive and the web files go; defaults to ``<data_dir>/output``."""
    locale: Literal["it", "en"] = "it"
    timezone: str = "Europe/Rome"
    log_level: str = "INFO"
    user_agent: str = "gazzetta (personal feed recommender)"
    http_timeout: float = 20.0

    freshrss: FreshRSSSettings = Field(default_factory=FreshRSSSettings)
    sources: SourcesSettings = Field(default_factory=SourcesSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    ranking: RankingSettings = Field(default_factory=RankingSettings)
    delivery: DeliverySettings = Field(default_factory=DeliverySettings)
    feedback: FeedbackSettings = Field(default_factory=FeedbackSettings)

    @field_validator("data_dir", "output_dir")
    @classmethod
    def _expand_path(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Let environment variables override the TOML file, which arrives as init kwargs."""
        return env_settings, init_settings

    @property
    def db_path(self) -> Path:
        """SQLite database file."""
        return self.data_dir / "gazzetta.sqlite3"

    @property
    def models_dir(self) -> Path:
        """Cache folder for embedding models."""
        return self.embedding.cache_dir.expanduser() if self.embedding.cache_dir else self.data_dir / "models"

    @property
    def resolved_output_dir(self) -> Path:
        """Folder for the Markdown archive and the static web files."""
        return self.output_dir or self.data_dir / "output"


def resolve_config_path(explicit: Path | None = None) -> Path:
    """Return the config file to read, following the documented lookup order."""
    if explicit is not None:
        return explicit.expanduser()
    from_env = os.environ.get(CONFIG_ENV_VAR)
    if from_env:
        return Path(from_env).expanduser()
    return DEFAULT_CONFIG_PATH.expanduser()


def secrets_path(config_path: Path) -> Path:
    """Return the secrets file that goes with ``config_path``: ``secrets.toml`` in the same folder."""
    return config_path.with_name(SECRETS_FILE_NAME)


def feeds_path(config_path: Path) -> Path:
    """Return the default feed collection for ``config_path``: ``feeds.toml`` in the same folder."""
    return config_path.with_name(FEEDS_FILE_NAME)


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        msg = f"{path}: {exc}"
        raise ConfigFileError(msg) from exc


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Merge ``extra`` into ``base`` table by table: its values win, the other keys of each table stay."""
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_settings(config_path: Path | None = None, **overrides: Any) -> Settings:
    """Load settings from the config file, the secrets file, the environment and explicit overrides.

    Each source wins over the previous one: defaults, the config file, ``secrets.toml`` next to
    it, explicit overrides, then environment variables. Either file may be missing.

    Args:
        config_path: Explicit config file; when ``None`` the lookup order applies.
        **overrides: Top-level values that replace the ones read from the files (used by tests).
            Environment variables still take precedence over them.

    Returns:
        The validated settings.

    Raises:
        FileNotFoundError: If ``config_path`` was given explicitly and does not exist.
        ConfigFileError: If the config or the secrets file is not valid TOML.
        pydantic.ValidationError: If the files or the environment contain invalid values.
    """
    path = resolve_config_path(config_path)
    data: dict[str, Any] = {}
    if path.is_file():
        data = _read_toml(path)
    elif config_path is not None:
        msg = f"Config file not found: {path}"
        raise FileNotFoundError(msg)
    secrets = secrets_path(path)
    if secrets.is_file():
        data = _merge(data, _read_toml(secrets))
    data.update(overrides)
    sources = data.setdefault("sources", {})
    if isinstance(sources, dict):
        feeds = sources.setdefault("feeds", {})
        if isinstance(feeds, dict) and not feeds.get("file"):
            feeds["file"] = str(feeds_path(path))
    return Settings(**data)
