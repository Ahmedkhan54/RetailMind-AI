"""Focused tests for MySQL/TiDB TLS certificate-path validation.

These tests never open a database connection and never contain real key
material: the PEM files below are short placeholders written to a temporary
directory so path validation can be exercised on any machine.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import src.auth.api as auth_api
from src.auth.service import AuthenticationError

CA_BODY = "-----BEGIN CERTIFICATE-----\nMIIB-placeholder-not-a-real-certificate\n-----END CERTIFICATE-----\n"
PRIVATE_KEY_BODY = "-----BEGIN PRIVATE KEY-----\nSUPERSECRETKEYMATERIAL\n-----END PRIVATE KEY-----\n"


@pytest.fixture(autouse=True)
def clean_tls_environment(monkeypatch):
    """Isolate every test from the developer's real environment and pool."""
    monkeypatch.delenv("MYSQL_SSL_CA", raising=False)
    monkeypatch.setattr(auth_api, "_POOL", None)
    yield


def write_ca(directory: Path, name: str = "ca.pem", body: str = CA_BODY) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return path


def test_explicit_ca_path_is_used(monkeypatch, tmp_path):
    ca = write_ca(tmp_path)
    monkeypatch.setenv("MYSQL_SSL_CA", f"  {ca}  ")

    assert auth_api.resolve_mysql_ssl_ca(tmp_path) == str(ca)


def test_home_relative_ca_path_is_expanded(monkeypatch, tmp_path):
    ca = write_ca(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MYSQL_SSL_CA", "~/ca.pem")

    resolved = Path(auth_api.resolve_mysql_ssl_ca(tmp_path))

    assert resolved == ca
    assert resolved.is_file()


def test_missing_configured_ca_is_rejected_with_actionable_message(monkeypatch, tmp_path):
    missing = tmp_path / "not-mounted.pem"
    monkeypatch.setenv("MYSQL_SSL_CA", str(missing))

    with pytest.raises(AuthenticationError) as caught:
        auth_api.resolve_mysql_ssl_ca(tmp_path)

    message = str(caught.value)
    assert "MYSQL_SSL_CA" in message
    assert str(missing) in message
    assert "/etc/secrets/tidb-ca.pem" in message
    assert "BEGIN CERTIFICATE" not in message


def test_private_key_file_is_rejected(monkeypatch, tmp_path):
    key = write_ca(tmp_path, "client-key.pem", PRIVATE_KEY_BODY)
    monkeypatch.setenv("MYSQL_SSL_CA", str(key))

    with pytest.raises(AuthenticationError) as caught:
        auth_api.resolve_mysql_ssl_ca(tmp_path)

    message = str(caught.value)
    assert "private key" in message
    assert str(key) in message
    # The file contents must never travel into an error surfaced to the UI.
    assert "SUPERSECRETKEYMATERIAL" not in message


def test_non_pem_file_is_rejected(monkeypatch, tmp_path):
    junk = write_ca(tmp_path, "notes.pem", "this is not a certificate\n")
    monkeypatch.setenv("MYSQL_SSL_CA", str(junk))

    with pytest.raises(AuthenticationError) as caught:
        auth_api.resolve_mysql_ssl_ca(tmp_path)

    assert "not a PEM CA certificate" in str(caught.value)


def test_mounted_secret_file_is_used_without_env(monkeypatch, tmp_path):
    mount_dir = tmp_path / "secrets"
    mounted = write_ca(mount_dir, "tidb-ca.pem")
    monkeypatch.setattr(auth_api, "MYSQL_SSL_CA_MOUNT_DIR", mount_dir)

    assert auth_api.resolve_mysql_ssl_ca(tmp_path) == str(mounted)


def test_local_development_certificate_is_still_supported(monkeypatch, tmp_path):
    project = tmp_path / "project"
    local_ca = write_ca(project / "certs", "tidb-ca.pem")
    monkeypatch.setattr(auth_api, "MYSQL_SSL_CA_MOUNT_DIR", tmp_path / "empty-secrets")

    assert auth_api.resolve_mysql_ssl_ca(project) == str(local_ca)


def test_missing_everywhere_raises_actionable_error(monkeypatch, tmp_path):
    monkeypatch.setattr(auth_api, "MYSQL_SSL_CA_MOUNT_DIR", tmp_path / "empty-secrets")

    with pytest.raises(AuthenticationError) as caught:
        auth_api.resolve_mysql_ssl_ca(tmp_path)

    message = str(caught.value)
    assert "MYSQL_SSL_CA" in message
    assert "/etc/secrets/tidb-ca.pem" in message
    assert "certs/tidb-ca.pem" in message


class StubConnection:
    def __init__(self) -> None:
        self.pinged = False

    def ping(self, **_kwargs) -> bool:
        self.pinged = True
        return True

    def close(self) -> None:
        return None


class RecordingPool:
    """Captures the options a real MySQLConnectionPool would receive."""

    last: "RecordingPool | None" = None

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.connection = StubConnection()
        type(self).last = self

    def get_connection(self) -> StubConnection:
        return self.connection


def configure_mysql_environment(monkeypatch, host: str) -> None:
    monkeypatch.setenv("MYSQL_HOST", host)
    monkeypatch.setenv("MYSQL_PORT", "4000")
    monkeypatch.setenv("MYSQL_USER", "retailmind")
    monkeypatch.setenv("MYSQL_PASSWORD", "not-a-real-password")
    monkeypatch.setenv("MYSQL_DATABASE", "retail_sales_db")


def test_remote_host_connects_with_verified_tls(monkeypatch, tmp_path):
    ca = write_ca(tmp_path)
    configure_mysql_environment(monkeypatch, "gateway01.example.invalid")
    monkeypatch.setenv("MYSQL_SSL_CA", str(ca))
    monkeypatch.setattr(auth_api, "MySQLConnectionPool", RecordingPool)

    auth_api.database_connection()

    pool = RecordingPool.last
    assert pool is not None
    assert pool.kwargs["ssl_ca"] == str(ca)
    assert pool.kwargs["ssl_verify_cert"] is True
    assert pool.kwargs["ssl_verify_identity"] is True
    assert pool.connection.pinged is True


def test_loopback_host_keeps_the_existing_unencrypted_path(monkeypatch):
    configure_mysql_environment(monkeypatch, "127.0.0.1")
    monkeypatch.setattr(auth_api, "MySQLConnectionPool", RecordingPool)

    auth_api.database_connection()

    pool = RecordingPool.last
    assert pool is not None
    assert "ssl_ca" not in pool.kwargs
    assert "ssl_verify_cert" not in pool.kwargs


def test_remote_host_without_ca_fails_before_pooling(monkeypatch, tmp_path):
    configure_mysql_environment(monkeypatch, "gateway01.example.invalid")
    monkeypatch.setattr(auth_api, "MYSQL_SSL_CA_MOUNT_DIR", tmp_path / "empty-secrets")
    monkeypatch.setattr(auth_api, "_PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(auth_api, "MySQLConnectionPool", RecordingPool)
    RecordingPool.last = None

    with pytest.raises(AuthenticationError):
        auth_api.database_connection()

    assert RecordingPool.last is None
