"""Static contract checks for Docker, Compose, and example environment files."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_compose_defines_local_postgres_redis_and_api_with_healthchecks() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "postgres:" in compose
    assert "redis:" in compose
    assert "api:" in compose
    assert "image: postgres:16-alpine" in compose
    assert "image: redis:7-alpine" in compose
    assert "dockerfile: Dockerfile" in compose
    assert "build:" in compose
    assert compose.count("healthcheck:") == 3
    assert compose.count('- "127.0.0.1:') == 3
    assert "${POSTGRES_PASSWORD:?" in compose
    assert "${REDIS_PASSWORD:?" in compose
    assert "${ADMIN_API_KEY:?" in compose
    assert "condition: service_healthy" in compose
    assert compose.count("condition: service_healthy") == 2
    assert "postgres_data:/var/lib/postgresql/data" in compose
    assert "postgres_data:" in compose
    assert "DATABASE_URL: postgresql+psycopg://" in compose
    assert "REDIS_URL: redis://:" in compose
    assert "MAX_WEIGHTED_COST:" in compose
    assert "init: true" in compose


def test_api_service_uses_explicit_internal_dependency_hosts() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    api_block = compose.split("  api:\n", 1)[1]
    environment_block = api_block.split("    ports:\n", 1)[0]

    assert "@postgres:5432/" in environment_block
    assert "@redis:6379/0" in environment_block
    assert "DATABASE_URL: ${" not in environment_block
    assert "REDIS_URL: ${" not in environment_block


def test_dockerfile_is_multi_stage_non_root_and_has_no_baked_secrets() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM python:3.12-slim AS builder" in dockerfile
    assert "FROM python:3.12-slim AS runtime" in dockerfile
    assert "COPY --from=builder /opt/venv /opt/venv" in dockerfile
    assert "USER app" in dockerfile
    assert "useradd" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "/readyz" in dockerfile
    assert "timeout-graceful-shutdown" in dockerfile
    assert "ratelimit.loop:selector_loop_factory" in dockerfile
    # No literal secret values or env files are copied into the image.
    assert ".env" not in dockerfile.replace(".env at runtime", "")
    for variable in ("DATABASE_URL", "REDIS_URL", "ADMIN_API_KEY"):
        assert f"{variable}=" not in dockerfile
    assert "COPY . ." not in dockerfile


def test_dockerignore_excludes_secrets_and_local_artifacts() -> None:
    dockerignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8")
    lines = {line.strip() for line in dockerignore.splitlines() if line.strip()}

    assert ".env" in lines
    assert ".env.*" in lines
    assert ".git" in lines
    assert ".venv" in lines
    assert "tests" in lines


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
    assert values["POSTGRES_PORT"] == "5432"
    assert values["REDIS_PORT"] == "6379"
    assert values["API_PORT"] == "8000"
    assert values["MAX_WEIGHTED_COST"] == "10000"
