"""Command line interface.

Exit codes: 0 everything went fine, 1 something partially failed (a source, a channel,
no picks), 2 configuration problem.
"""

import logging
import os
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Annotated

import httpx
import typer
from pydantic import ValidationError
from rich.console import Console
from rich.logging import RichHandler
from rich.style import Style
from rich.table import Table
from rich.text import Text

from gazzetta import __version__
from gazzetta.config import (
    ConfigFileError,
    ConfigurationError,
    Settings,
    load_settings,
    resolve_config_path,
    secrets_path,
)
from gazzetta.delivery.base import DeliveryReport
from gazzetta.doctor import Doctor, Status
from gazzetta.evaluation import EvaluationReport, Metrics, evaluate
from gazzetta.feedback import pick_precision, record_feedback
from gazzetta.http import make_http_client
from gazzetta.i18n import explanation_lines
from gazzetta.insights import interest_clusters, top_feeds
from gazzetta.models import Pick, Polarity
from gazzetta.pipeline import Gazzetta, SyncReport
from gazzetta.ranking.scoring import Candidate
from gazzetta.sources.feed_collection import (
    HEADER,
    CollectedFeed,
    FeedCollection,
    discover_feed,
    fetch_feed,
    parse_opml,
    with_details,
)
from gazzetta.timeutils import get_zone, local_today, utcnow

EXIT_PARTIAL = 1
EXIT_CONFIG = 2

# Loggers that would print request URLs: the Telegram Bot API puts the token in the URL,
# so they stay at WARNING whatever the verbosity.
QUIET_LOGGERS = ("httpx", "httpcore", "urllib3", "trafilatura", "filelock", "huggingface_hub")

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    name="gazzetta",
    help="Pick the day's best articles from your FreshRSS or your own feeds, ranked locally on your interests.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
)
feedback_app = typer.Typer(help="Tell gazzetta what you liked or disliked.", no_args_is_help=True)
app.add_typer(feedback_app, name="feedback")
feeds_app = typer.Typer(
    help="Manage the feed collection: feeds that gazzetta downloads by itself, besides FreshRSS.", no_args_is_help=True
)
app.add_typer(feeds_app, name="feeds")


class Channel(StrEnum):
    """Delivery channels, for ``--channel``."""

    MARKDOWN = "markdown"
    WEB = "web"
    FRESHRSS_LABEL = "freshrss_label"
    TELEGRAM = "telegram"


@dataclass(slots=True)
class CliState:
    """Global options, shared by every command."""

    config_path: Path | None = None
    verbosity: int = 0
    settings: Settings | None = None


def setup_logging(level: str) -> None:
    """Log to stderr through Rich."""
    handler = RichHandler(console=err_console, show_path=False, markup=False, rich_tracebacks=True)
    logging.basicConfig(level=level.upper(), format="%(message)s", datefmt="[%X]", handlers=[handler], force=True)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def _state(ctx: typer.Context) -> CliState:
    state = ctx.find_root().obj
    if not isinstance(state, CliState):  # pragma: no cover - set by the callback
        state = CliState()
        ctx.find_root().obj = state
    return state


def _settings(ctx: typer.Context) -> Settings:
    """Load the settings once, turning configuration errors into exit code 2."""
    state = _state(ctx)
    if state.settings is None:
        try:
            state.settings = load_settings(state.config_path)
        except (FileNotFoundError, ConfigFileError, ValidationError) as exc:
            err_console.print(f"[bold red]Configuration error:[/] {exc}", highlight=False)
            raise typer.Exit(EXIT_CONFIG) from None
        level = {-1: "WARNING", 0: state.settings.log_level, 1: "DEBUG"}[state.verbosity]
        setup_logging(level)
    return state.settings


@contextmanager
def _gazzetta(ctx: typer.Context) -> Generator[Gazzetta]:
    """Open the application and turn missing settings into exit code 2."""
    settings = _settings(ctx)
    try:
        with Gazzetta(settings) as gazzetta:
            yield gazzetta
    except ConfigurationError as exc:
        err_console.print(f"[bold red]Configuration error:[/] {exc}", highlight=False)
        raise typer.Exit(EXIT_CONFIG) from None


def _require_source(gazzetta: Gazzetta) -> None:
    """Stop with exit code 2 unless FreshRSS or the feed collection can provide articles."""
    try:
        problem = gazzetta.source_problem()
    except ConfigFileError as exc:
        problem = str(exc)
    if problem:
        raise ConfigurationError(problem)


def _version(value: bool) -> None:
    if value:
        console.print(f"gazzetta {__version__}")
        raise typer.Exit


DateOption = Annotated[
    datetime | None,
    typer.Option("--date", "-d", formats=["%Y-%m-%d"], help="Day to work on (default: today)."),
]


def _day(value: datetime | None, settings: Settings) -> date:
    if value is not None:
        return value.date()
    return local_today(get_zone(settings.timezone))


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config", "-c", help="Config file (default: $GAZZETTA_CONFIG or ~/.config/gazzetta/config.toml)."
        ),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Only warnings and errors.")] = False,
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Show the version and exit.")
    ] = False,
) -> None:
    """Global options."""
    del version  # handled by the eager callback
    ctx.obj = CliState(config_path=config, verbosity=1 if verbose else -1 if quiet else 0)


# ---------------------------------------------------------------------------------- init / doctor
def _write_private(path: Path, content: str) -> None:
    """Create ``path`` readable and writable by its owner only; fail if it already exists."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(content)


@app.command()
def init(
    ctx: typer.Context,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite an existing config file (never the secrets file).")
    ] = False,
) -> None:
    """Write a commented config file and a private secrets file, and create the data folders."""
    target = resolve_config_path(_state(ctx).config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not force:
        console.print(f"Config file already exists: {target} (use --force to overwrite)", highlight=False)
    else:
        example = resources.files("gazzetta").joinpath("data/config.example.toml")
        with resources.as_file(example) as source:
            shutil.copyfile(source, target)
        console.print(f"Wrote {target}", highlight=False)
    secrets = secrets_path(target)
    if secrets.exists():
        console.print(f"Secrets file already exists: {secrets}", highlight=False)
    else:
        template = resources.files("gazzetta").joinpath("data/secrets.example.toml").read_text(encoding="utf-8")
        _write_private(secrets, template)
        console.print(f"Wrote {secrets} (readable only by you)", highlight=False)
    _state(ctx).config_path = target
    settings = _settings(ctx)
    for folder in (settings.data_dir, settings.resolved_output_dir):
        folder.mkdir(parents=True, exist_ok=True)
    feeds = settings.sources.feeds.file
    if settings.sources.feeds.enabled and feeds is not None and not feeds.exists():
        feeds.write_text(HEADER, encoding="utf-8")
        console.print(f"Wrote {feeds} (empty feed collection)", highlight=False)
    console.print(
        "\nNext steps:\n"
        f"  1. edit {target} (FreshRSS URL and user, channels to enable), or skip FreshRSS and use\n"
        "     gazzetta feeds add URL / gazzetta feeds import FILE.opml to build your own list of feeds\n"
        f"  2. put the FreshRSS API password (and the Telegram bot token) in {secrets}\n"
        "  3. gazzetta doctor\n"
        "  4. gazzetta sync --backfill-days 90\n"
        "  5. gazzetta evaluate --tune, then gazzetta recommend --dry-run\n"
        "  6. optional: gazzetta feeds add URL, for feeds you want ranked besides FreshRSS",
        highlight=False,
    )


@app.command()
def doctor(
    ctx: typer.Context,
    skip_model: Annotated[bool, typer.Option("--skip-model", help="Do not load the embedding model.")] = False,
) -> None:
    """Check configuration, sources, model and delivery channels."""
    secrets = secrets_path(resolve_config_path(_state(ctx).config_path))
    with _gazzetta(ctx) as gazzetta:
        results = Doctor(gazzetta, check_model=not skip_model, secrets_file=secrets).run()
    table = Table(title="gazzetta doctor", show_lines=False)
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail", overflow="fold")
    colours = {Status.OK: "green", Status.FAIL: "bold red", Status.SKIP: "dim"}
    for result in results:
        table.add_row(result.name, Text(result.status.value, style=colours[result.status]), Text(result.detail))
    console.print(table)
    if any(result.status is Status.FAIL for result in results):
        raise typer.Exit(EXIT_PARTIAL)


# ---------------------------------------------------------------------------------- daily commands
def _print_sync(report: SyncReport) -> None:
    table = Table(title="Sync")
    table.add_column("What")
    table.add_column("Count", justify="right")
    for name, count in report.counts.items():
        table.add_row(name, str(count))
    console.print(table)
    for error in report.errors:
        err_console.print(f"[red]error[/] {error}", highlight=False)


@app.command()
def sync(
    ctx: typer.Context,
    backfill_days: Annotated[
        int | None, typer.Option("--backfill-days", min=1, help="Also fetch the last N days of FreshRSS history.")
    ] = None,
    refresh_blogs: Annotated[bool, typer.Option("--refresh-blogs", help="Re-read the blogs now.")] = False,
) -> None:
    """Fetch new items from FreshRSS and the feed collection, and refresh saved links, blogs and feedback."""
    with _gazzetta(ctx) as gazzetta:
        _require_source(gazzetta)
        report = gazzetta.sync(backfill_days=backfill_days, refresh_blogs=refresh_blogs)
    _print_sync(report)
    if report.errors:
        raise typer.Exit(EXIT_PARTIAL)


def _print_picks(picks: list[Pick], settings: Settings, candidates: list[Candidate] | None = None) -> None:
    by_id = {c.item.id: c for c in candidates or []}
    table = Table(show_lines=True)
    table.add_column("#", justify="right")
    table.add_column("Score", justify="right")
    table.add_column("Article", overflow="fold", ratio=3)
    table.add_column("Why", overflow="fold", ratio=4)
    for pick in picks:
        article = Text(pick.item.title or pick.item.url, style=Style(bold=True, link=pick.item.url))
        article.append(f"\n{pick.item.feed_title}", style="dim")
        why = "\n".join(explanation_lines(pick.explanation, pick.item.feed_title, settings.locale))
        candidate = by_id.get(pick.item.id)
        if candidate is not None:
            parts = ", ".join(f"{name} {value:.2f}" for name, value in candidate.components.items())
            why += f"\n[{parts}]"
        table.add_row(str(pick.rank), f"{pick.score:.2f}", article, Text(why))
    console.print(table)


@app.command()
def recommend(
    ctx: typer.Context,
    day: DateOption = None,
    count: Annotated[int | None, typer.Option("--count", "-n", min=1, help="How many articles.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the picks without saving them.")] = False,
    scores: Annotated[bool, typer.Option("--scores", help="Show the raw score components.")] = False,
) -> None:
    """Choose the day's articles and store them for delivery."""
    settings = _settings(ctx)
    with _gazzetta(ctx) as gazzetta:
        result = gazzetta.recommend(day=_day(day, settings), count=count, save=not dry_run)
    if not result.picks:
        err_console.print(
            "No picks: is there anything new in FreshRSS or the feed collection? Run `gazzetta sync` first."
        )
        raise typer.Exit(EXIT_PARTIAL)
    console.print(f"{len(result.picks)} picks for {result.day} out of {result.pool_size} candidates", highlight=False)
    _print_picks(result.picks, settings, result.candidates if scores else None)
    if dry_run:
        console.print("Dry run: nothing saved.")


def _print_delivery(report: DeliveryReport) -> None:
    table = Table(title=f"Delivery for {report.day}")
    table.add_column("Channel")
    table.add_column("Status")
    table.add_column("Detail", overflow="fold")
    colours = {"ok": "green", "error": "bold red", "skipped": "dim"}
    for result in report.results:
        table.add_row(result.channel, Text(result.status, style=colours.get(result.status, "")), Text(result.detail))
    console.print(table)


@app.command()
def deliver(
    ctx: typer.Context,
    day: DateOption = None,
    channel: Annotated[
        list[Channel] | None, typer.Option("--channel", "-C", help="Only these channels (repeatable).")
    ] = None,
    force: Annotated[bool, typer.Option("--force", help="Deliver again channels that already succeeded.")] = False,
) -> None:
    """Send the stored picks of the day to the enabled channels."""
    settings = _settings(ctx)
    target = _day(day, settings)
    with _gazzetta(ctx) as gazzetta:
        if not gazzetta.storage.picks_for_day(target):
            err_console.print(f"No picks stored for {target}: run `gazzetta recommend` first.")
            raise typer.Exit(EXIT_PARTIAL)
        enabled = {deliverer.name for deliverer in gazzetta.deliverers()}
        wanted = {c.value for c in channel} if channel else None
        for name in sorted((wanted or set()) - enabled):
            err_console.print(f"[yellow]Channel {name} is disabled in the config[/]")
        report = gazzetta.deliver(day=target, channels=wanted, force=force)
    if not report.results:
        err_console.print("No enabled channel to deliver to.")
        raise typer.Exit(EXIT_PARTIAL)
    _print_delivery(report)
    if report.failed:
        raise typer.Exit(EXIT_PARTIAL)


@app.command()
def run(
    ctx: typer.Context,
    skip_sync: Annotated[bool, typer.Option("--skip-sync", help="Use the data already stored.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Pick again and deliver again to every channel.")] = False,
    count: Annotated[int | None, typer.Option("--count", "-n", min=1, help="How many articles.")] = None,
) -> None:
    """The daily job: sync, recommend, deliver."""
    with _gazzetta(ctx) as gazzetta:
        if not skip_sync:
            _require_source(gazzetta)
        report = gazzetta.run(skip_sync=skip_sync, force=force, count=count)
    if report.sync is not None:
        _print_sync(report.sync)
    for missed in report.missed:
        if missed.picks:
            console.print(f"{len(missed.picks)} articles picked for {missed.day} (missed day)", highlight=False)
            _print_delivery(missed.delivery)
        else:
            err_console.print(f"Nothing to pick for {missed.day} (missed day).", highlight=False)
    if report.picks:
        state = "picked" if report.recomputed else "already picked (reused)"
        console.print(f"{len(report.picks)} articles {state} for {report.day}", highlight=False)
        _print_delivery(report.delivery)
    else:
        err_console.print("No picks today: nothing delivered.")
    if report.failed:
        raise typer.Exit(EXIT_PARTIAL)


@app.command()
def reset(
    ctx: typer.Context,
    until: Annotated[
        datetime | None,
        typer.Option("--until", "-u", formats=["%Y-%m-%d"], help="Only up to this day included (default: every day)."),
    ] = None,
    everything: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Also forget the items, likes and dislikes; without --until, empty the whole database.",
        ),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
) -> None:
    """Forget the picks and deliveries (or, with --all, everything stored), so the days can be done again."""
    day = until.date() if until is not None else None
    span = f"up to {day} included" if day is not None else "of every day"
    if not everything:
        what = f"the picks and deliveries {span}"
    elif day is None:
        what = "everything in the database: items, feeds, likes and dislikes, embeddings and sync state"
    else:
        what = f"the picks and deliveries {span}, the items crawled until then and the likes and dislikes given"
    settings = _settings(ctx)
    if not yes and not typer.confirm(f"Forget {what} in {settings.db_path}?", err=True):
        err_console.print("Nothing changed.")
        raise typer.Exit(EXIT_PARTIAL)
    with _gazzetta(ctx) as gazzetta:
        report = gazzetta.reset(until=day, everything=everything)
    table = Table(title="Reset")
    table.add_column("What")
    table.add_column("Removed", justify="right")
    for name, count in report.counts.items():
        table.add_row(name, str(count))
    console.print(table)
    if everything and day is None:
        console.print("Run `gazzetta sync --backfill-days 90` to fill the database again.")
    for error in report.errors:
        err_console.print(f"[red]error[/] {error}", highlight=False)
    if report.errors:
        raise typer.Exit(EXIT_PARTIAL)


# ---------------------------------------------------------------------------------- feedback
def _feedback(ctx: typer.Context, url: str, polarity: Polarity) -> None:
    with _gazzetta(ctx) as gazzetta:
        try:
            example = record_feedback(gazzetta.storage, url, polarity, now=utcnow(), extractor=gazzetta.extractor())
        except ValueError as exc:
            err_console.print(str(exc), highlight=False)
            raise typer.Exit(EXIT_PARTIAL) from None
    verb = "Liked" if polarity is Polarity.POSITIVE else "Disliked"
    warning = "" if example.text else " (no text found: only the title will be used)"
    console.print(f"{verb}: {example.title}{warning}", highlight=False)


@feedback_app.command("like")
def feedback_like(ctx: typer.Context, url: Annotated[str, typer.Argument(help="Article URL.")]) -> None:
    """More articles like this one."""
    _feedback(ctx, url, Polarity.POSITIVE)


@feedback_app.command("dislike")
def feedback_dislike(ctx: typer.Context, url: Annotated[str, typer.Argument(help="Article URL.")]) -> None:
    """Fewer articles like this one."""
    _feedback(ctx, url, Polarity.NEGATIVE)


# ---------------------------------------------------------------------------------- evaluate / profile
def _metrics_row(table: Table, metrics: Metrics) -> None:
    table.add_row(
        metrics.name,
        str(metrics.days),
        f"{metrics.recall:.3f}",
        f"{metrics.precision:.3f}",
        f"{metrics.ndcg:.3f}",
        f"{metrics.hit_rate:.2f}",
        f"{metrics.hits}/{metrics.relevant}",
    )


def _metrics_table(title: str, k: int) -> Table:
    table = Table(title=title)
    for name in ("Strategy", "Days", f"Recall@{k}", f"Precision@{k}", f"nDCG@{k}", "Hit rate", "Found"):
        table.add_column(name, justify="left" if name == "Strategy" else "right")
    return table


def _print_evaluation(report: EvaluationReport) -> None:
    coverage = report.saved_in_freshrss / report.saved_in_window if report.saved_in_window else 0.0
    console.print(
        f"Backtest {report.first_day} → {report.last_day} with {report.model}: "
        f"{report.days_evaluated}/{report.days_total} days with at least one saved article.\n"
        f"Saved links in the window: {report.saved_in_window}, found in your feeds: {report.saved_in_freshrss} "
        f"({coverage:.0%}). Only those can be recommended.",
        highlight=False,
    )
    table = _metrics_table(f"Top {report.k} per day", report.k)
    for metrics in report.metrics:
        _metrics_row(table, metrics)
    console.print(table)
    tuning = report.tuning
    if tuning is None:
        return
    test = _metrics_table(
        f"Weights tuned on {tuning.train_days} days, tested on the next {tuning.test_days}", report.k
    )
    _metrics_row(test, tuning.default_test)
    _metrics_row(test, tuning.tuned_test)
    console.print(test)
    snippet = "\n".join(f"{name} = {value}" for name, value in tuning.weights.items())
    console.print(f"Suggested weights (config.toml):\n\n[ranking.weights]\n{snippet}\n", highlight=False, markup=False)


@app.command(name="evaluate")
def evaluate_command(
    ctx: typer.Context,
    days: Annotated[int, typer.Option("--days", min=7, help="Length of the backtest window.")] = 56,
    until: Annotated[
        datetime | None, typer.Option("--until", formats=["%Y-%m-%d"], help="Last day (default: yesterday).")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Embedding model to try instead of the configured one.")
    ] = None,
    tune: Annotated[bool, typer.Option("--tune", help="Search the best score weights.")] = False,
    k: Annotated[int | None, typer.Option("--k", min=1, help="Picks per day (default: ranking.daily_count).")] = None,
    horizon: Annotated[int, typer.Option("--horizon", min=1, help="Days a save may follow the item.")] = 14,
) -> None:
    """Backtest the ranking on your own history (what you later saved to appletune)."""
    settings = _settings(ctx)
    if model:
        settings = settings.model_copy(update={"embedding": settings.embedding.model_copy(update={"model": model})})
    zone = get_zone(settings.timezone)
    last_day = until.date() if until else local_today(zone) - timedelta(days=1)
    first_day = last_day - timedelta(days=days - 1)
    with Gazzetta(settings) as gazzetta, console.status("Evaluating…") as status:
        report = evaluate(
            gazzetta.storage,
            gazzetta.embedder,
            settings,
            first_day=first_day,
            last_day=last_day,
            zone=zone,
            k=k,
            horizon_days=horizon,
            tune=tune,
            blogroll=gazzetta.blogroll(),
            progress=lambda message: status.update(f"Evaluating {message}"),
        )
    if report.days_evaluated == 0:
        err_console.print(
            "No day in the window has an item you later saved: sync more history "
            "(gazzetta sync --backfill-days 90) or widen --days."
        )
        raise typer.Exit(EXIT_PARTIAL)
    _print_evaluation(report)


@app.command()
def profile(
    ctx: typer.Context,
    clusters: Annotated[int, typer.Option("--clusters", min=1, max=30, help="Number of interest clusters.")] = 8,
    days: Annotated[int, typer.Option("--days", min=1, help="Window for the real precision of the picks.")] = 30,
) -> None:
    """What gazzetta knows about you: examples, favourite feeds, interest clusters, precision."""
    with _gazzetta(ctx) as gazzetta, console.status("Building the interest model…"):
        storage = gazzetta.storage
        counts = storage.count_examples_by_source()
        total_items, oldest, newest = storage.item_stats()
        now = utcnow()
        model = gazzetta.build_model(now)
        groups = interest_clusters(model.positives, model.positive_vectors, clusters=clusters)
        feeds = top_feeds(model.affinity, storage.feeds())
        today = local_today(gazzetta.zone, now)
        precision = pick_precision(storage, first_day=today - timedelta(days=days), last_day=today - timedelta(days=1))

    span = f"{oldest:%Y-%m-%d} → {newest:%Y-%m-%d}" if oldest and newest else "none yet"
    console.print(f"Items from FreshRSS: {total_items} ({span})", highlight=False)
    examples = Table(title="Labelled examples")
    examples.add_column("Source")
    examples.add_column("Count", justify="right")
    for source, count in sorted(counts.items()):
        examples.add_row(source, str(count))
    console.print(examples)

    if feeds:
        table = Table(title="Feeds you save the most from")
        table.add_column("Feed", overflow="fold")
        table.add_column("Saved", justify="right")
        table.add_column("Affinity", justify="right")
        for feed in feeds:
            table.add_row(Text(feed.title), str(feed.saved), f"{feed.rate:.3f}")
        console.print(table)

    if groups:
        table = Table(title=f"Interests ({len(model.positives)} positives)", show_lines=True)
        table.add_column("Size", justify="right")
        table.add_column("Keywords", overflow="fold")
        table.add_column("Examples", overflow="fold")
        for group in groups:
            table.add_row(str(group.size), Text(", ".join(group.terms)), Text("\n".join(group.examples)))
        console.print(table)

    if precision.total:
        console.print(
            f"Real precision over the last {days} days: {precision.hits}/{precision.total} picks saved or starred "
            f"({precision.ratio:.0%})",
            highlight=False,
        )
    else:
        console.print(f"No picks in the last {days} days yet.")


# ---------------------------------------------------------------------------------- feed collection
def _collection(ctx: typer.Context) -> FeedCollection:
    """Load the feed collection, turning a broken file into exit code 2."""
    settings = _settings(ctx)
    path = settings.sources.feeds.file or resolve_config_path(_state(ctx).config_path).with_name("feeds.toml")
    if not settings.sources.feeds.enabled:
        err_console.print("[yellow]sources.feeds.enabled is false: sync ignores the collection[/]")
    try:
        return FeedCollection.load(path)
    except ConfigFileError as exc:
        err_console.print(f"[bold red]Configuration error:[/] {exc}", highlight=False)
        raise typer.Exit(EXIT_CONFIG) from None


@feeds_app.command("add")
def feeds_add(
    ctx: typer.Context,
    url: Annotated[str, typer.Argument(help="Feed URL, or the URL of a site that announces its feed.")],
    title: Annotated[str | None, typer.Option("--title", "-t", help="Title to show instead of the feed's.")] = None,
    category: Annotated[
        list[str] | None, typer.Option("--category", "-c", help="Category, as in exclude_categories (repeatable).")
    ] = None,
    no_check: Annotated[bool, typer.Option("--no-check", help="Add the URL as is, without downloading it.")] = False,
) -> None:
    """Add a feed to the collection, after checking that it is RSS or Atom."""
    collection = _collection(ctx)
    settings = _settings(ctx)
    if no_check:
        if "://" not in url:
            err_console.print("[bold red]With --no-check the URL must be absolute (https://...)[/]")
            raise typer.Exit(EXIT_CONFIG)
        feed = CollectedFeed(url=url.strip())
    else:
        with make_http_client(user_agent=settings.user_agent, timeout=settings.http_timeout) as http:
            try:
                feed = discover_feed(http, url)
            except (httpx.HTTPError, ValueError) as exc:
                err_console.print(f"[bold red]Not added:[/] {exc}", highlight=False)
                raise typer.Exit(EXIT_PARTIAL) from None
    feed = with_details(feed, title=title, categories=category or [], added=local_today(get_zone(settings.timezone)))
    if not collection.add(feed):
        console.print(f"Already in the collection: {feed.url}", highlight=False)
        return
    collection.save()
    console.print(f"Added {feed.label} ({feed.url}) to {collection.path}", highlight=False)


@feeds_app.command("import")
def feeds_import(
    ctx: typer.Context,
    opml: Annotated[
        Path, typer.Argument(help="OPML file, e.g. exported from FreshRSS or another reader.", dir_okay=False)
    ],
    category: Annotated[
        list[str] | None, typer.Option("--category", "-c", help="Category added to every feed (repeatable).")
    ] = None,
    check: Annotated[
        bool, typer.Option("--check", help="Download every feed first and leave out the ones that cannot be read.")
    ] = False,
) -> None:
    """Add the feeds of an OPML file to the collection; feeds already there are skipped."""
    collection = _collection(ctx)
    settings = _settings(ctx)
    try:
        feeds = parse_opml(opml.read_bytes())
    except (OSError, ValueError) as exc:
        err_console.print(f"[bold red]Cannot import {opml}:[/] {exc}", highlight=False)
        raise typer.Exit(EXIT_PARTIAL) from None
    if not feeds:
        err_console.print(f"No feeds found in {opml}", highlight=False)
        raise typer.Exit(EXIT_PARTIAL)
    unreadable: list[str] = []
    if check:
        kept: list[CollectedFeed] = []
        with make_http_client(user_agent=settings.user_agent, timeout=settings.http_timeout) as http:
            for feed in feeds:
                try:
                    fetched = fetch_feed(http, feed, utcnow())
                except (httpx.HTTPError, ValueError) as exc:
                    unreadable.append(f"{feed.url}: {exc}")
                    continue
                kept.append(feed if feed.title else replace(feed, title=fetched.title))
        feeds = kept
    today = local_today(get_zone(settings.timezone))
    extra = category or []
    added = collection.add_many(
        with_details(feed, title=None, categories=[*feed.categories, *extra], added=today) for feed in feeds
    )
    if added:
        collection.save()
    already = len(feeds) - len(added)
    console.print(
        f"Imported {len(added)} feeds into {collection.path} ({already} already there, {len(unreadable)} unreadable)",
        highlight=False,
    )
    for problem in unreadable:
        err_console.print(f"[yellow]skipped[/] {problem}", highlight=False)
    if unreadable:
        raise typer.Exit(EXIT_PARTIAL)


@feeds_app.command("remove")
def feeds_remove(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Feed URL or exact title (case-insensitive).")],
) -> None:
    """Remove a feed from the collection. Its items already stored stay in the database."""
    collection = _collection(ctx)
    removed = collection.remove(ref)
    if removed is None:
        err_console.print(f"[bold red]No feed matches[/] {ref!r} in {collection.path}", highlight=False)
        raise typer.Exit(EXIT_PARTIAL)
    collection.save()
    console.print(f"Removed {removed.label} ({removed.url})", highlight=False)


@feeds_app.command("list")
def feeds_list(ctx: typer.Context) -> None:
    """Show the feeds of the collection."""
    collection = _collection(ctx)
    if not collection.feeds:
        console.print(f"No feeds in {collection.path}: add one with `gazzetta feeds add URL`.", highlight=False)
        return
    table = Table(title=f"Feed collection ({collection.path})")
    table.add_column("Title")
    table.add_column("URL", overflow="fold")
    table.add_column("Categories")
    table.add_column("Added")
    for feed in collection.feeds:
        added = feed.added.isoformat() if feed.added else ""
        table.add_row(Text(feed.label), Text(feed.url), Text(", ".join(feed.categories)), added)
    console.print(table)


if __name__ == "__main__":  # pragma: no cover
    app()
