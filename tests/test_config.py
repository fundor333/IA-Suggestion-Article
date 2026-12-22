from pathlib import Path

import pytest
from pydantic import ValidationError

from gazzetta.config import ConfigFileError, load_settings, resolve_config_path, secrets_path


def write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def test_defaults_without_any_file() -> None:
    settings = load_settings()
    assert settings.ranking.daily_count == 10
    assert settings.locale == "it"
    assert not settings.freshrss.configured
    assert settings.db_path.name == "gazzetta.sqlite3"


def test_example_config_is_valid() -> None:
    example = Path(__file__).parents[1] / "src" / "gazzetta" / "data" / "config.example.toml"
    settings = load_settings(example)
    assert settings.embedding.model.startswith("sentence-transformers/")
    assert settings.delivery.markdown.enabled


def test_toml_values_and_environment_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = write(
        tmp_path / "config.toml",
        """
        data_dir = "~/gazzetta-data"
        [freshrss]
        url = "https://rss.example.lan"
        username = "me"
        [ranking]
        daily_count = 7
        [ranking.weights]
        knn = 2.0
        """,
    )
    monkeypatch.setenv("GAZZETTA_FRESHRSS__API_PASSWORD", "s3cret")
    monkeypatch.setenv("GAZZETTA_RANKING__DAILY_COUNT", "12")
    settings = load_settings(config)
    assert settings.freshrss.configured
    assert settings.freshrss.api_password.get_secret_value() == "s3cret"
    assert "s3cret" not in repr(settings)
    assert settings.ranking.daily_count == 12  # the environment wins over the file
    assert settings.ranking.weights.knn == 2.0
    assert settings.ranking.weights.clf == 1.0  # untouched siblings keep their defaults
    assert settings.data_dir == Path("~/gazzetta-data").expanduser()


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
    monkeypatch.setenv("GAZZETTA_CONFIG", str(tmp_path / "from-env.toml"))
    assert resolve_config_path(explicit) == explicit
    assert resolve_config_path() == tmp_path / "from-env.toml"
    monkeypatch.delenv("GAZZETTA_CONFIG")
    assert resolve_config_path() == Path("~/.config/gazzetta/config.toml").expanduser()


def test_secrets_file_next_to_the_config(tmp_path: Path) -> None:
    config = write(tmp_path / "config.toml", '[freshrss]\nurl = "https://rss.example.lan"\nusername = "me"\n')
    write(
        tmp_path / "secrets.toml",
        '[freshrss]\napi_password = "s3cret"\n[delivery.telegram]\nbot_token = "42:token"\n',
    )
    settings = load_settings(config)
    assert settings.freshrss.configured
    assert settings.freshrss.url == "https://rss.example.lan"  # the two files are merged table by table
    assert settings.freshrss.api_password.get_secret_value() == "s3cret"
    assert settings.delivery.telegram.bot_token.get_secret_value() == "42:token"
    assert not settings.delivery.telegram.enabled
    assert "s3cret" not in repr(settings)


def test_environment_wins_over_the_secrets_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = write(tmp_path / "config.toml", '[freshrss]\napi_password = "from-config"\n')
    write(tmp_path / "secrets.toml", '[freshrss]\napi_password = "from-secrets"\n')
    assert load_settings(config).freshrss.api_password.get_secret_value() == "from-secrets"
    monkeypatch.setenv("GAZZETTA_FRESHRSS__API_PASSWORD", "from-env")
    assert load_settings(config).freshrss.api_password.get_secret_value() == "from-env"


def test_secrets_file_without_a_config_file(tmp_path: Path) -> None:
    # conftest points GAZZETTA_CONFIG to a missing file in tmp_path: secrets.toml is still read.
    write(tmp_path / "secrets.toml", '[freshrss]\napi_password = "s3cret"\n')
    assert load_settings().freshrss.api_password.get_secret_value() == "s3cret"


def test_secrets_file_is_validated(tmp_path: Path) -> None:
    config = write(tmp_path / "config.toml", "")
    write(tmp_path / "secrets.toml", '[freshrss]\napi_pasword = "typo"\n')
    with pytest.raises(ValidationError, match="api_pasword"):
        load_settings(config)
    write(tmp_path / "secrets.toml", "api_password = = 'broken'\n")
    with pytest.raises(ConfigFileError, match=r"secrets\.toml"):
        load_settings(config)


def test_feed_collection_file(tmp_path: Path) -> None:
    config = write(tmp_path / "config.toml", "")
    assert load_settings(config).sources.feeds.file == tmp_path / "feeds.toml"
    write(config, '[sources.feeds]\nfile = "~/my-feeds.toml"\n')
    assert load_settings(config).sources.feeds.file == Path("~/my-feeds.toml").expanduser()


def test_secrets_path_follows_the_config(tmp_path: Path) -> None:
    assert secrets_path(tmp_path / "conf" / "gazzetta.toml") == tmp_path / "conf" / "secrets.toml"
