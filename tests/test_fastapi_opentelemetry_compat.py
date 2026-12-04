from __future__ import annotations

import pytest

import opentelemetry._logs as otel_logs
from opentelemetry._logs import LoggerProvider, NoOpLogger

from fastapi import FastAPI

import api as retailmind_api  # noqa: F401  (applies the compatibility shim)


class _CompatLoggerProvider(LoggerProvider):
    """A non-no-op provider so FastAPI keeps request telemetry logging enabled."""

    def get_logger(self, name, version=None, schema_url=None, attributes=None):
        return NoOpLogger(name, version=version, schema_url=schema_url, attributes=attributes)


def test_opentelemetry_logger_factory_accepts_fastapi_positional_call() -> None:
    """FastAPI 0.162.x calls get_logger(name, version, provider, schema_url=...)."""
    provider = _CompatLoggerProvider()
    logger = otel_logs.get_logger(
        "fastapi",
        "0.1.0",
        provider,
        schema_url="https://opentelemetry.io/schemas/1.44.0",
    )
    assert logger is not None


def test_fastapi_request_succeeds_with_enabled_telemetry_logging() -> None:
    httpx = pytest.importorskip("httpx")  # noqa: F841  (starlette TestClient needs it)
    from starlette.testclient import TestClient

    provider = _CompatLoggerProvider()
    app = FastAPI(title="RetailMind compat", version="0.1.0", telemetry={"logger_provider": provider})

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
