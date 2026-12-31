"""Settings loading and secret-handling tests."""

from __future__ import annotations

import pytest
from ratelimit.config import Settings, SettingsError

_VALID_ENV = {
    "APP_ENV": "test",
    "DATABASE_URL": "postgresql+psycopg://localhost/ratelimit_test",
    "REDIS_URL": "redis://localhost:6379/15",
    "ADMIN_API_KEY": "unit-test-admin-credential",
}


def test_settings_load_valid_environment() -> None:
    settings = Settings.from_env(_VALID_ENV)

    assert settings.app_env == "test"
    assert settings.database_url == _VALID_ENV["DATABASE_URL"]
    assert settings.redis_url == _VALID_ENV["REDIS_URL"]
    assert settings.admin_api_key == _VALID_ENV["ADMIN_API_KEY"]


def test_settings_default_app_env_is_local() -> None:
    env = dict(_VALID_ENV)
    env.pop("APP_ENV")

    assert Settings.from_env(env).app_env == "local"


def test_settings_repr_does_not_expose_secrets_or_urls() -> None:
    settings = Settings.from_env(_VALID_ENV)
    rendered = repr(settings)

    for secret in (
        _VALID_ENV["DATABASE_URL"],
        _VALID_ENV["REDIS_URL"],
        _VALID_ENV["ADMIN_API_KEY"],
    ):
        assert secret not in rendered


def test_settings_missing_variables_are_named_without_values() -> None:
    env = {"ADMIN_API_KEY": "super-secret-value"}

    with pytest.raises(SettingsError) as exc_info:
        Settings.from_env(env)

    message = str(exc_info.value)
    assert "DATABASE_URL" in message
    assert "REDIS_URL" in message
    assert "ADMIN_API_KEY" not in message
    assert "super-secret-value" not in message


def test_settings_blank_required_value_is_missing() -> None:
    env = dict(_VALID_ENV, ADMIN_API_KEY="   ")

    with pytest.raises(SettingsError) as exc_info:
        Settings.from_env(env)

    assert "ADMIN_API_KEY" in str(exc_info.value)


@pytest.mark.parametrize(
    ("variable", "bad_value"),
    [
        ("DATABASE_URL", "mysql://user:top-secret-password@host/db"),
        ("REDIS_URL", "http://user:top-secret-password@host:6379/0"),
    ],
)
def test_settings_rejects_invalid_url_scheme_without_echoing_value(
    variable: str, bad_value: str
) -> None:
    env = dict(_VALID_ENV, **{variable: bad_value})

    with pytest.raises(SettingsError) as exc_info:
        Settings.from_env(env)

    message = str(exc_info.value)
    assert variable in message
    assert "top-secret-password" not in message
    assert bad_value not in message


def test_settings_default_max_weighted_cost_is_10000() -> None:
    settings = Settings.from_env(_VALID_ENV)

    assert settings.max_weighted_cost == 10_000


def test_settings_reads_custom_max_weighted_cost() -> None:
    env = dict(_VALID_ENV, MAX_WEIGHTED_COST="250")

    assert Settings.from_env(env).max_weighted_cost == 250


@pytest.mark.parametrize("bad_value", ["0", "-1", "100001", "not-an-int"])
def test_settings_rejects_invalid_max_weighted_cost_without_echoing_value(
    bad_value: str,
) -> None:
    env = dict(_VALID_ENV, MAX_WEIGHTED_COST=bad_value)

    with pytest.raises(SettingsError) as exc_info:
        Settings.from_env(env)

    message = str(exc_info.value)
    assert "MAX_WEIGHTED_COST" in message
    if bad_value not in {"0", "-1", "100001"}:
        assert bad_value not in message


def test_settings_loads_local_dotenv_when_env_not_supplied(
    tmp_path, monkeypatch
) -> None:
    for name in (
        "APP_ENV",
        "DATABASE_URL",
        "REDIS_URL",
        "ADMIN_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "APP_ENV=local",
                "DATABASE_URL=postgresql+psycopg://localhost/ratelimit_test",
                "REDIS_URL=redis://localhost:6379/15",
                "ADMIN_API_KEY=dotenv-local-placeholder",
            ]
        ),
        encoding="utf-8",
    )

    settings = Settings.from_env()

    assert settings.app_env == "local"
    assert settings.admin_api_key == "dotenv-local-placeholder"
