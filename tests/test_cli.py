import logging
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import NOW, populate_history
from gazzetta import __version__
from gazzetta.cli import EXIT_CONFIG, EXIT_PARTIAL, app
from gazzetta.config import load_settings
from gazzetta.storage import Storage
from gazzetta.timeutils import get_zone, local_today

runner = CliRunner()

CONFIG = """
data_dir = "{data_dir}"
[embedding]
model = "hashing-256"
[sources]
fetch_missing_text = false
[sources.appletune]
enabled = false
[sources.hugo_blog]
enabled = false
[sources.ghost_blog]
enabled = false
[ranking]
enrich_top_k = 0
min_text_chars = 50
window_hours = {window_hours}
"""


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """The CLI configures the root logger: undo it after each test."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    # A window wide enough to reach the synthetic history, whatever today's date is.
    hours = int((local_today(get_zone("Europe/Rome")) - NOW.date()).days * 24 + 48)
    path.write_text(CONFIG.format(data_dir=tmp_path / "data", window_hours=max(hours, 48)), encoding="utf-8")
    return path


@pytest.fixture
def populated(config: Path) -> Path:
    settings = load_settings(config)
    with Storage(settings.db_path) as storage:
        populate_history(storage, days=20)
    return config


def invoke(*args: str):
    return runner.invoke(app, list(args), catch_exceptions=False)


def test_version_and_help() -> None:
    assert invoke("--version").output.strip() == f"gazzetta {__version__}"
    result = invoke("--help")
    assert result.exit_code == 0
    assert "recommend" in result.output


def test_init_writes_the_example_config(tmp_path: Path) -> None:
    target = tmp_path / "conf" / "config.toml"
    result = invoke("--config", str(target), "init")
    assert result.exit_code == 0, result.output
    assert target.exists()
    assert "[ranking.weights]" in target.read_text(encoding="utf-8")
    again = invoke("--config", str(target), "init")
    assert "already exists" in again.output


def test_init_writes_a_private_secrets_file(tmp_path: Path) -> None:
    target = tmp_path / "conf" / "config.toml"
    secrets = target.with_name("secrets.toml")
    assert invoke("--config", str(target), "init").exit_code == 0
    assert secrets.stat().st_mode & 0o777 == 0o600
    assert "api_password" in secrets.read_text(encoding="utf-8")
    assert not load_settings(target).freshrss.api_password.get_secret_value()  # the template is valid and empty
    secrets.write_text('[freshrss]\napi_password = "s3cret"\n', encoding="utf-8")
    again = invoke("--config", str(target), "init", "--force")
    assert again.exit_code == 0, again.output
    assert "Secrets file already exists" in again.output
    assert "s3cret" in secrets.read_text(encoding="utf-8")  # --force never overwrites the secrets


def test_invalid_config_exits_with_2(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[ranking]\ndaily_count = 'many'\n", encoding="utf-8")
    assert invoke("--config", str(bad), "recommend").exit_code == EXIT_CONFIG
    broken = tmp_path / "broken.toml"
    broken.write_text("this is = = not toml", encoding="utf-8")
    result = invoke("--config", str(broken), "recommend")
    assert result.exit_code == EXIT_CONFIG
    assert "broken.toml" in result.output  # the message names the file
    assert invoke("--config", str(tmp_path / "missing.toml"), "recommend").exit_code == EXIT_CONFIG


def test_sync_requires_a_source(config: Path) -> None:
    result = invoke("--config", str(config), "sync")
    assert result.exit_code == EXIT_CONFIG
    assert "No source of articles" in result.output
    assert invoke("--config", str(config), "run").exit_code == EXIT_CONFIG


def test_recommend_dry_run_then_deliver(populated: Path) -> None:
    dry = invoke("--config", str(populated), "recommend", "--dry-run", "--count", "4", "--scores")
    assert dry.exit_code == 0, dry.output
    assert "Dry run" in dry.output
    assert invoke("--config", str(populated), "deliver").exit_code == EXIT_PARTIAL  # nothing saved yet

    saved = invoke("--config", str(populated), "recommend", "-n", "4")
    assert saved.exit_code == 0, saved.output
    delivered = invoke("--config", str(populated), "deliver")
    assert delivered.exit_code == 0, delivered.output
    assert "markdown" in delivered.output
    assert "skipped" in invoke("--config", str(populated), "deliver").output
    disabled = invoke("--config", str(populated), "deliver", "--channel", "telegram")
    assert disabled.exit_code == EXIT_PARTIAL
    assert invoke("--config", str(populated), "deliver", "--channel", "markdown", "--force").exit_code == 0


def test_recommend_without_items(config: Path) -> None:
    assert invoke("--config", str(config), "recommend").exit_code == EXIT_PARTIAL


def test_run_without_sync(populated: Path) -> None:
    result = invoke("--config", str(populated), "-q", "run", "--skip-sync", "-n", "3")
    assert result.exit_code == 0, result.output
    assert "3 articles picked" in result.output
    second = invoke("--config", str(populated), "run", "--skip-sync", "-n", "3")
    assert "reused" in second.output


def test_run_catches_up_missed_days(populated: Path) -> None:
    with populated.open("a", encoding="utf-8") as config:
        config.write("[delivery]\ncatch_up_missed_days = true\n")
    today = local_today(get_zone("Europe/Rome"))
    before = (today - timedelta(days=2)).isoformat()
    assert invoke("--config", str(populated), "recommend", "--date", before, "-n", "3").exit_code == 0
    result = invoke("--config", str(populated), "run", "--skip-sync", "-n", "3")
    assert result.exit_code == 0, result.output
    assert f"for {today - timedelta(days=1)} (missed day)" in result.output
    assert f"3 articles picked for {today}" in result.output


def test_reset_command(populated: Path) -> None:
    assert invoke("--config", str(populated), "-q", "run", "--skip-sync", "-n", "3").exit_code == 0
    declined = runner.invoke(app, ["--config", str(populated), "reset"], input="n\n")
    assert declined.exit_code == EXIT_PARTIAL
    assert "Nothing changed" in declined.output

    result = runner.invoke(app, ["--config", str(populated), "reset", "--until", "2020-01-01"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "up to 2020-01-01 included" in result.output
    assert "reused" in invoke("--config", str(populated), "run", "--skip-sync", "-n", "3").output  # still there

    assert invoke("--config", str(populated), "reset", "--yes").exit_code == 0
    assert "3 articles picked" in invoke("--config", str(populated), "run", "--skip-sync", "-n", "3").output

    wiped = invoke("--config", str(populated), "reset", "--all", "-y")
    assert wiped.exit_code == 0
    assert "sync --backfill-days" in wiped.output
    settings = load_settings(populated)
    with Storage(settings.db_path) as storage:
        assert storage.item_stats()[0] == 0


def test_feedback_commands(populated: Path) -> None:
    settings = load_settings(populated)
    with Storage(settings.db_path) as storage:
        item = storage.items_crawled_between(NOW - timedelta(days=30), NOW)[0]
    liked = invoke("--config", str(populated), "feedback", "like", item.url)
    assert liked.exit_code == 0, liked.output
    assert "Liked" in liked.output
    disliked = invoke("--config", str(populated), "feedback", "dislike", item.url)
    assert "Disliked" in disliked.output
    assert invoke("--config", str(populated), "feedback", "like", "  ").exit_code == EXIT_PARTIAL


def test_profile_and_evaluate(populated: Path) -> None:
    profile = invoke("--config", str(populated), "profile", "--clusters", "3")
    assert profile.exit_code == 0, profile.output
    assert "Labelled examples" in profile.output
    assert "Interests" in profile.output
    until = (NOW - timedelta(days=1)).date().isoformat()
    evaluation = invoke("--config", str(populated), "evaluate", "--days", "10", "--until", until, "--k", "5")
    assert evaluation.exit_code == 0, evaluation.output
    assert "Recall@5" in evaluation.output
    empty = invoke("--config", str(populated), "evaluate", "--days", "7", "--until", "2020-01-31")
    assert empty.exit_code == EXIT_PARTIAL


def test_doctor_reports_failures(config: Path) -> None:
    result = invoke("--config", str(config), "doctor", "--skip-model")
    assert result.exit_code == EXIT_PARTIAL  # FreshRSS is not configured
    assert "freshrss" in result.output
    assert "data folder" in result.output
    assert "secrets file" in result.output
