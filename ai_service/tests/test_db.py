from __future__ import annotations

import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI

import backend.db as db_module
from backend.db import (
    check_db_health,
    close_db_pool,
    get_ca_certificate,
    get_ca_certificate_path,
    get_db_connection,
    get_db_pool,
    init_db_pool,
    is_allow_insecure_db_ssl,
    is_production_environment,
    prepare_connection_config,
)
from backend.main import lifespan


@pytest.fixture(autouse=True)
def clean_db_state(monkeypatch):
    """Ensure a clean database state and reset pool between tests."""
    close_db_pool()
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)
    monkeypatch.delenv("ALLOW_INSECURE_DB_SSL", raising=False)
    monkeypatch.delenv("NODE_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("DB_SSL_CA", raising=False)
    monkeypatch.delenv("DB_SSL_CA_FILE", raising=False)
    monkeypatch.delenv("DB_HOST", raising=False)
    monkeypatch.delenv("DB_PORT", raising=False)
    monkeypatch.delenv("DB_NAME", raising=False)
    monkeypatch.delenv("DB_USER", raising=False)
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    monkeypatch.delenv("DB_POOL_MIN", raising=False)
    monkeypatch.delenv("DB_POOL_MAX", raising=False)
    monkeypatch.delenv("RAG_ENABLED", raising=False)
    yield
    close_db_pool()


def test_production_environment_detection(monkeypatch):
    monkeypatch.setenv("NODE_ENV", "production")
    assert is_production_environment() is True

    monkeypatch.setenv("NODE_ENV", "development")
    assert is_production_environment() is False

    monkeypatch.delenv("NODE_ENV", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert is_production_environment() is True


def test_allow_insecure_db_ssl_detection(monkeypatch):
    monkeypatch.setenv("ALLOW_INSECURE_DB_SSL", "true")
    assert is_allow_insecure_db_ssl() is True

    monkeypatch.setenv("ALLOW_INSECURE_DB_SSL", "false")
    assert is_allow_insecure_db_ssl() is False


def test_production_rejects_insecure_flag(monkeypatch):
    monkeypatch.setenv("NODE_ENV", "production")
    monkeypatch.setenv("ALLOW_INSECURE_DB_SSL", "true")

    with pytest.raises(ValueError, match="ALLOW_INSECURE_DB_SSL cannot be enabled in production"):
        prepare_connection_config()


def test_production_requires_neon_database_url(monkeypatch):
    monkeypatch.setenv("NODE_ENV", "production")

    with pytest.raises(ValueError, match="NEON_DATABASE_URL is required in production"):
        prepare_connection_config()


def test_production_requires_verify_full_sslmode(monkeypatch):
    monkeypatch.setenv("NODE_ENV", "production")

    # Missing sslmode
    neon_missing = "postgresql://user:pass@ep-test.neon.tech/neondb"
    with pytest.raises(ValueError, match="NEON_DATABASE_URL must use sslmode=verify-full"):
        prepare_connection_config(neon_url=neon_missing)

    # Insecure sslmode
    neon_require = "postgresql://user:pass@ep-test.neon.tech/neondb?sslmode=require"
    with pytest.raises(ValueError, match="NEON_DATABASE_URL must use sslmode=verify-full"):
        prepare_connection_config(neon_url=neon_require)


def test_production_accepts_verify_full(monkeypatch):
    monkeypatch.setenv("NODE_ENV", "production")
    neon_valid = "postgresql://user:pass@ep-test.neon.tech/neondb?sslmode=verify-full&sslrootcert=ignored"

    config = prepare_connection_config(neon_url=neon_valid)
    assert config["sslmode"] == "verify-full"
    assert "sslmode=" not in config["dsn"]
    assert "sslrootcert=" not in config["dsn"]
    assert "postgresql://user:pass@ep-test.neon.tech/neondb" in config["dsn"]


def test_development_rejects_non_verify_full_without_allow_insecure():
    neon_require = "postgresql://user:pass@ep-test.neon.tech/neondb?sslmode=require"
    with pytest.raises(ValueError, match="use sslmode=verify-full, or explicitly set ALLOW_INSECURE_DB_SSL=true"):
        prepare_connection_config(neon_url=neon_require, is_production=False, allow_insecure=False)


def test_development_accepts_require_with_allow_insecure():
    neon_require = "postgresql://user:pass@ep-test.neon.tech/neondb?sslmode=require"
    config = prepare_connection_config(neon_url=neon_require, is_production=False, allow_insecure=True)

    assert config["sslmode"] == "require"
    assert "sslmode=" not in config["dsn"]


def test_development_local_fallback(monkeypatch):
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", "5433")
    monkeypatch.setenv("DB_NAME", "custom_db")
    monkeypatch.setenv("DB_USER", "custom_user")
    monkeypatch.setenv("DB_PASSWORD", "custom_pass")

    config = prepare_connection_config(is_production=False)
    assert config["host"] == "127.0.0.1"
    assert config["port"] == 5433
    assert config["dbname"] == "custom_db"
    assert config["user"] == "custom_user"
    assert config["password"] == "custom_pass"


def test_pool_size_configuration(monkeypatch):
    monkeypatch.setenv("DB_POOL_MIN", "2")
    monkeypatch.setenv("DB_POOL_MAX", "8")

    config = prepare_connection_config(is_production=False)
    assert config["minconn"] == 2
    assert config["maxconn"] == 8


def test_ca_certificate_from_env_string(monkeypatch):
    dummy_pem = "-----BEGIN CERTIFICATE-----\\nMIIB...\\n-----END CERTIFICATE-----"
    monkeypatch.setenv("DB_SSL_CA", dummy_pem)

    content = get_ca_certificate()
    assert "\n" in content
    assert "\\n" not in content

    path = get_ca_certificate_path()
    assert path is not None
    assert os.path.exists(path)

    with open(path, "r", encoding="utf-8") as f:
        read_back = f.read()
    assert read_back == content

    # Clean up on close_db_pool
    close_db_pool()
    assert not os.path.exists(path)


def test_ca_certificate_from_file(monkeypatch, tmp_path):
    cert_file = tmp_path / "ca.crt"
    cert_file.write_text("DUMMY_CA_DATA", encoding="utf-8")

    monkeypatch.setenv("DB_SSL_CA_FILE", str(cert_file))
    assert get_ca_certificate() == "DUMMY_CA_DATA"
    assert get_ca_certificate_path() == str(cert_file)


def test_ca_certificate_missing_file_raises(monkeypatch):
    monkeypatch.setenv("DB_SSL_CA_FILE", "/non/existent/path/to/ca.crt")
    with pytest.raises(ValueError, match="unable to read DB_SSL_CA_FILE"):
        get_ca_certificate_path()


def test_error_sanitization_no_secrets_leaked(monkeypatch):
    secret_pass = "my-dummy-pg-password-12345"
    secret_host = "dummy-db-host.internal"
    mock_err = Exception(f"connection to server at '{secret_host}' failed with password '{secret_pass}'")

    with patch("backend.db.ThreadedConnectionPool", side_effect=mock_err):
        with pytest.raises(RuntimeError) as exc_info:
            init_db_pool(config={"minconn": 1, "maxconn": 5})

        err_msg = str(exc_info.value)
        assert secret_pass not in err_msg
        assert secret_host not in err_msg
        assert "Database connection failed" in err_msg
        assert exc_info.value.__cause__ is None


def test_init_and_get_db_pool_lifecycle():
    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.__enter__.return_value = mock_cursor
    mock_cursor.fetchone.return_value = (1,)
    mock_conn.cursor.return_value = mock_cursor
    mock_pool.getconn.return_value = mock_conn

    with patch("backend.db.ThreadedConnectionPool", return_value=mock_pool):
        pool = init_db_pool(config={"minconn": 1, "maxconn": 5})
        assert pool is mock_pool
        assert get_db_pool() is mock_pool

        # Calling init_db_pool again returns existing pool
        pool_again = init_db_pool()
        assert pool_again is mock_pool

        # Test context manager connection checkout
        with get_db_connection() as conn:
            assert conn is mock_conn
        mock_pool.putconn.assert_called_with(mock_conn)

        # Health check
        assert check_db_health() is True

        # Close pool
        close_db_pool()
        assert get_db_pool() is None
        mock_pool.closeall.assert_called_once()


def test_get_db_connection_uninitialized_raises():
    close_db_pool()
    with pytest.raises(RuntimeError, match="not initialized"):
        with get_db_connection():
            pass


def test_check_db_health_uninitialized():
    close_db_pool()
    assert check_db_health() is False


def test_check_db_health_failure():
    mock_pool = MagicMock()
    mock_pool.getconn.side_effect = Exception("Health query failure")

    with patch.object(db_module, "_pool", mock_pool):
        assert check_db_health() is False


@pytest.mark.asyncio
async def test_fastapi_lifespan_rag_disabled(monkeypatch):
    """When RAG_ENABLED is false, lifespan does not initialize the DB pool."""
    monkeypatch.setattr("backend.main.RAG_ENABLED", False)

    with patch("backend.main.check_ffmpeg", return_value=None):
        app = FastAPI()
        async with lifespan(app):
            assert get_db_pool() is None

    assert get_db_pool() is None


@pytest.mark.asyncio
async def test_fastapi_lifespan_rag_enabled(monkeypatch):
    """When RAG_ENABLED is true, lifespan opens the pool on startup and closes it on shutdown."""
    monkeypatch.setattr("backend.main.RAG_ENABLED", True)

    mock_pool = MagicMock()
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.__enter__.return_value = mock_cursor
    mock_cursor.fetchone.return_value = (1,)
    mock_conn.cursor.return_value = mock_cursor
    mock_pool.getconn.return_value = mock_conn

    with (
        patch("backend.main.check_ffmpeg", return_value=None),
        patch("backend.db.ThreadedConnectionPool", return_value=mock_pool),
    ):
        app = FastAPI()
        async with lifespan(app):
            assert get_db_pool() is mock_pool

        assert get_db_pool() is None
        mock_pool.closeall.assert_called_once()


@pytest.mark.integration
def test_live_postgres_smoke():
    """Run live database connectivity smoke test if an integration database is available."""
    live_url = os.getenv("TEST_DATABASE_URL") or os.getenv("NEON_DATABASE_URL")
    if not live_url:
        pytest.skip("No live database configured for integration smoke test")

    pool = init_db_pool(config={"dsn": live_url, "minconn": 1, "maxconn": 2})
    try:
        assert check_db_health() is True
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                assert cur.fetchone()[0] == 1
    finally:
        close_db_pool()
