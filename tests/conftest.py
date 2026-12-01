"""Shared pytest fixtures for ZOS unit, integration, and e2e tests."""

from __future__ import annotations

import atexit
import logging
import os
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import AsyncConnection, sql
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool

from zos.db import open_pool, run_migrations

logger = logging.getLogger(__name__)

DEFAULT_TEST_DB_URL = "postgresql://zos:zos@127.0.0.1:55432/zos_test"
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

_ISOLATED_ADMIN_URL: str | None = None
_ISOLATED_DB_NAME: str | None = None
_ISOLATED_DB_URL: str | None = None


def _replace_dbname(url: str, dbname: str) -> str:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(path=f"/{dbname}"))


def _apply_migrations_sync(db_url: str) -> None:
    """Apply SQL migrations synchronously onto a newly created isolated test database."""
    migration_files = sorted(p for p in MIGRATIONS_DIR.glob("*.sql") if p.is_file())
    with psycopg.connect(db_url, autocommit=False) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        conn.commit()
        applied = {
            row[0]
            for row in conn.execute("SELECT filename FROM schema_migrations").fetchall()
        }
        for path in migration_files:
            if path.name in applied:
                continue
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (path.name,))
            conn.commit()


def _cleanup_isolated_db() -> None:
    global _ISOLATED_ADMIN_URL, _ISOLATED_DB_NAME, _ISOLATED_DB_URL
    admin_url = _ISOLATED_ADMIN_URL
    db_name = _ISOLATED_DB_NAME
    _ISOLATED_ADMIN_URL = None
    _ISOLATED_DB_NAME = None
    _ISOLATED_DB_URL = None
    if not admin_url or not db_name:
        return
    try:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
    except Exception as exc:
        logger.warning("Failed dropping temporary test database '%s': %s", db_name, exc)


atexit.register(_cleanup_isolated_db)


def pytest_unconfigure(config: pytest.Config) -> None:
    _cleanup_isolated_db()


def _ensure_isolated_test_database() -> str:
    """Lazily create a per-pytest-session database so concurrent runs never collide."""
    global _ISOLATED_ADMIN_URL, _ISOLATED_DB_NAME, _ISOLATED_DB_URL
    if _ISOLATED_DB_URL is not None:
        return _ISOLATED_DB_URL

    base_url = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)
    if os.environ.get("ZOS_TEST_DISABLE_DB_ISOLATION") == "1":
        _ISOLATED_DB_URL = base_url
        return _ISOLATED_DB_URL

    db_name = f"zos_test_{os.getpid()}_{secrets.token_hex(3)}"
    try:
        with psycopg.connect(base_url, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        isolated_url = _replace_dbname(base_url, db_name)
        _apply_migrations_sync(isolated_url)
    except Exception as exc:
        logger.warning(
            "Could not create isolated test database '%s' (%s); falling back to %s",
            db_name,
            exc,
            base_url,
        )
        _ISOLATED_DB_URL = base_url
        return _ISOLATED_DB_URL

    _ISOLATED_ADMIN_URL = base_url
    _ISOLATED_DB_NAME = db_name
    _ISOLATED_DB_URL = isolated_url
    os.environ["TEST_DATABASE_URL"] = isolated_url
    return _ISOLATED_DB_URL


def get_test_database_url() -> str:
    return _ensure_isolated_test_database()


@pytest.fixture
async def db_pool() -> AsyncIterator[AsyncConnectionPool[AsyncConnection[DictRow]]]:
    """Open a pool against an isolated test DB, ensure schema is migrated, and truncate tables."""
    url = get_test_database_url()
    async with open_pool(url, min_size=1, max_size=5) as pool:
        await run_migrations(pool, MIGRATIONS_DIR)
        async with pool.connection() as conn:
            await conn.execute("TRUNCATE principals RESTART IDENTITY CASCADE")
            await conn.execute("TRUNCATE dcr_rejected_attempts RESTART IDENTITY")
            await conn.execute("DELETE FROM allowed_redirect_hosts")
            await conn.execute(
                """
                INSERT INTO allowed_redirect_hosts (host, source)
                VALUES ('chatgpt.com', 'default'), ('claude.ai', 'default'), ('agent.meta.ai', 'default')
                ON CONFLICT (host) DO NOTHING
                """
            )
            await conn.commit()
        yield pool
