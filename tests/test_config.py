from pathlib import Path

import pytest
from pydantic import ValidationError

from gazeta.config import load_settings, resolve_config_path


def write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def test_defaults_without_any_file() -> None:
    settings = load_settings()
    assert settings.ranking.daily_count == 10
    assert settings.locale == "it"
    assert not settings.freshrss.configured
    assert settings.db_path.name == "gazeta.sqlite3"


def test_example_config_is_valid() -> None:
    example = Path(__file__).parents[1] / "src" / "gazeta" / "data" / "config.example.toml"
    settings = load_settings(example)
    assert settings.embedding.model.startswith("sentence-transformers/")
    assert settings.delivery.markdown.enabled


def test_toml_values_and_environment_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = write(
        tmp_path / "config.toml",
        """
        data_dir = "~/gazeta-data"
        [freshrss]
        url = "https://rss.example.lan"
        username = "me"
        [ranking]
        daily_count = 7
        [ranking.weights]
        knn = 2.0
        """,
    )
    monkeypatch.setenv("GAZETA_FRESHRSS__API_PASSWORD", "s3cret")
    monkeypatch.setenv("GAZETA_RANKING__DAILY_COUNT", "12")
    settings = load_settings(config)
    assert settings.freshrss.configured
    assert settings.freshrss.api_password.get_secret_value() == "s3cret"
    assert "s3cret" not in repr(settings)
    assert settings.ranking.daily_count == 12  # the environment wins over the file
    assert settings.ranking.weights.knn == 2.0
    assert settings.ranking.weights.clf == 1.0  # untouched siblings keep their defaults
    assert settings.data_dir == Path("~/gazeta-data").expanduser()


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    config = write(tmp_path / "config.toml", "[ranking]\ndaily_cuont = 5\n")
    with pytest.raises(ValidationError):
        load_settings(config)


def test_invalid_exploration_ranks(tmp_path: Path) -> None:
    config = write(tmp_path / "config.toml", "[ranking]\nexploration_ranks = [30, 10]\n")
    with pytest.raises(ValidationError):
        load_settings(config)


def test_explicit_missing_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "nope.toml")


def test_config_lookup_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = tmp_path / "explicit.toml"
    monkeypatch.setenv("GAZETA_CONFIG", str(tmp_path / "from-env.toml"))
    assert resolve_config_path(explicit) == explicit
    assert resolve_config_path() == tmp_path / "from-env.toml"
    monkeypatch.delenv("GAZETA_CONFIG")
    assert resolve_config_path() == Path("~/.config/gazeta/config.toml").expanduser()


def test_kobo_queue_path_is_expanded(tmp_path: Path) -> None:
    config = write(tmp_path / "config.toml", '[delivery.kobo]\nqueue_file = "~/kobo/queue.txt"\n')
    assert load_settings(config).delivery.kobo.queue_file == Path("~/kobo/queue.txt").expanduser()
