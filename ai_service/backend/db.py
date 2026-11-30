from __future__ import annotations

import logging
import os
import tempfile
import urllib.parse
from contextlib import contextmanager
from typing import Any, Generator

import psycopg2
from psycopg2.pool import ThreadedConnectionPool

from backend.utils.logging_utils import log_event

logger = logging.getLogger(__name__)

_pool: ThreadedConnectionPool | None = None
_temp_ca_files: list[str] = []


def is_production_environment() -> bool:
    """Return True if running in production mode."""
    node_env = os.getenv("NODE_ENV", "").strip().lower()
    app_env = os.getenv("ENVIRONMENT", "").strip().lower()
    return node_env == "production" or app_env == "production"


def is_allow_insecure_db_ssl() -> bool:
    """Return True if ALLOW_INSECURE_DB_SSL is explicitly enabled."""
    return os.getenv("ALLOW_INSECURE_DB_SSL", "").strip().lower() == "true"


def get_ca_certificate() -> str | None:
    """Read the CA certificate from DB_SSL_CA or DB_SSL_CA_FILE."""
    if os.getenv("DB_SSL_CA"):
        return os.getenv("DB_SSL_CA", "").replace(r"\n", "\n")

    ca_file = os.getenv("DB_SSL_CA_FILE")
    if ca_file:
        try:
            with open(ca_file, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as error:
            raise ValueError(
                f"Invalid database TLS configuration: unable to read DB_SSL_CA_FILE ({error})"
            ) from None

    return None


def get_ca_certificate_path() -> str | None:
    """Return a filesystem path containing the CA certificate for libpq sslrootcert."""
    ca_content = os.getenv("DB_SSL_CA")
    if ca_content:
        normalized = ca_content.replace(r"\n", "\n")
        temp_file = tempfile.NamedTemporaryFile(
            mode="w",
            delete=False,
            suffix=".crt",
            encoding="utf-8",
        )
        temp_file.write(normalized)
        temp_file.close()
        _temp_ca_files.append(temp_file.name)
        return temp_file.name

    ca_file = os.getenv("DB_SSL_CA_FILE")
    if ca_file:
        try:
            with open(ca_file, "r", encoding="utf-8") as f:
                f.read(1)
        except Exception as error:
            raise ValueError(
                f"Invalid database TLS configuration: unable to read DB_SSL_CA_FILE ({error})"
            ) from None
        return ca_file

    return None


def prepare_connection_config(
    neon_url: str | None = None,
    is_production: bool | None = None,
    allow_insecure: bool | None = None,
) -> dict[str, Any]:
    """Parse environment settings into psycopg2 connection pool configuration."""
    if is_production is None:
        is_production = is_production_environment()
    if allow_insecure is None:
        allow_insecure = is_allow_insecure_db_ssl()

    if is_production and allow_insecure:
        raise ValueError(
            "Invalid database TLS configuration: ALLOW_INSECURE_DB_SSL cannot be enabled in production."
        )

    allow_insecure_db_ssl = not is_production and allow_insecure
    ca_path = get_ca_certificate_path()

    if neon_url is None:
        neon_url = os.getenv("NEON_DATABASE_URL")

    if neon_url:
        parsed = urllib.parse.urlsplit(neon_url)
        query_params = dict(urllib.parse.parse_qsl(parsed.query))
        ssl_mode = query_params.get("sslmode")

        if is_production and ssl_mode != "verify-full":
            raise ValueError(
                "Invalid production database TLS configuration: NEON_DATABASE_URL must use sslmode=verify-full."
            )

        if not is_production and not allow_insecure_db_ssl and ssl_mode and ssl_mode != "verify-full":
            raise ValueError(
                "Invalid database TLS configuration: use sslmode=verify-full, or explicitly set ALLOW_INSECURE_DB_SSL=true for development only."
            )

        clean_params = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query)
            if k.lower() not in {"sslmode", "sslrootcert", "sslcert", "sslkey"}
        ]
        clean_query = urllib.parse.urlencode(clean_params)
        clean_url = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, clean_query, parsed.fragment)
        )

        effective_sslmode = "require" if allow_insecure_db_ssl else "verify-full"
        config: dict[str, Any] = {
            "dsn": clean_url,
            "sslmode": effective_sslmode,
        }
        if ca_path:
            config["sslrootcert"] = ca_path
    else:
        if is_production:
            raise ValueError(
                "Invalid production database configuration: NEON_DATABASE_URL is required in production."
            )

        config = {
            "host": os.getenv("DB_HOST", "localhost"),
            "port": int(os.getenv("DB_PORT", "5432") or "5432"),
            "dbname": os.getenv("DB_NAME", "upboskills"),
            "user": os.getenv("DB_USER", "postgres"),
            "password": os.getenv("DB_PASSWORD", ""),
        }
        if ca_path:
            config["sslrootcert"] = ca_path
            config["sslmode"] = "require" if allow_insecure_db_ssl else "verify-full"

    minconn = int(os.getenv("DB_POOL_MIN", "1") or "1")
    maxconn = int(os.getenv("DB_POOL_MAX", "5") or "5")
    minconn = max(0, minconn)
    maxconn = max(minconn, maxconn, 1)

    config["minconn"] = minconn
    config["maxconn"] = maxconn
    return config


def init_db_pool(config: dict[str, Any] | None = None) -> ThreadedConnectionPool:
    """Initialize the PostgreSQL threaded connection pool and verify connectivity."""
    global _pool
    if _pool is not None:
        return _pool

    if config is None:
        config = prepare_connection_config()

    try:
        pool = ThreadedConnectionPool(**config)
        conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                cur.fetchone()
        finally:
            pool.putconn(conn)
        _pool = pool
        log_event("info", "Database pool initialized", database="connected")
        return _pool
    except ValueError:
        raise
    except Exception:
        close_db_pool()
        log_event("warn", "Database connection failed", database="unhealthy", error="database_error")
        raise RuntimeError(
            "Database connection failed: unable to establish connection to PostgreSQL."
        ) from None


def get_db_pool() -> ThreadedConnectionPool | None:
    """Return the active connection pool, or None if uninitialized."""
    return _pool


def close_db_pool() -> None:
    """Close all pool connections and clean up any temporary CA files."""
    global _pool, _temp_ca_files
    if _pool is not None:
        try:
            _pool.closeall()
        except Exception:
            pass
        _pool = None
        log_event("info", "Database pool closed", database="disconnected")

    for fpath in list(_temp_ca_files):
        try:
            if os.path.exists(fpath):
                os.remove(fpath)
        except OSError:
            pass
    _temp_ca_files.clear()


def check_db_health() -> bool:
    """Run a lightweight SELECT 1 health check against the pool."""
    pool = get_db_pool()
    if pool is None:
        return False
    conn = None
    try:
        conn = pool.getconn()
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
            result = cur.fetchone()
            return bool(result and result[0] == 1)
    except Exception:
        log_event("warn", "Database health check failed", database="unhealthy", error="database_error")
        return False
    finally:
        if conn is not None:
            try:
                pool.putconn(conn)
            except Exception:
                pass


@contextmanager
def get_db_connection() -> Generator[Any, None, None]:
    """Context manager to borrow a connection from the pool and return it on exit."""
    pool = get_db_pool()
    if pool is None:
        raise RuntimeError("Database connection pool is not initialized.")
    conn = None
    try:
        conn = pool.getconn()
        yield conn
    finally:
        if conn is not None:
            pool.putconn(conn)
