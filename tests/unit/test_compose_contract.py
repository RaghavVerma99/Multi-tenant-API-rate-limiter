"""Static contract checks for local Docker Compose and example environment files."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_compose_defines_local_postgres_and_redis_with_healthchecks() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "postgres:" in compose
    assert "redis:" in compose
    assert "image: postgres:16-alpine" in compose
    assert "image: redis:7-alpine" in compose
    assert compose.count("healthcheck:") == 2
    assert compose.count("127.0.0.1:") == 2
    assert "${POSTGRES_PASSWORD:?" in compose
    assert "${REDIS_PASSWORD:?" in compose


def test_example_environment_leaves_secrets_and_urls_empty() -> None:
    example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    values = dict(
        line.split("=", 1)
        for line in example.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )

    for variable in (
        "DATABASE_URL",
        "REDIS_URL",
        "ADMIN_API_KEY",
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
    ):
        assert values[variable] == ""
    assert values["POSTGRES_DB"] == "ratelimit"
    assert values["POSTGRES_USER"] == "ratelimit"
