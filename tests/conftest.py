"""Shared pytest fixtures for ZOS unit, integration, and e2e tests."""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import secrets
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import AsyncConnection, sql
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool

from zos.db import open_pool, run_migrations
from zos.modules.storage import ModuleStorageProvisioner, module_role_and_schema

logger = logging.getLogger(__name__)

DEFAULT_TEST_DB_URL = "postgresql://zos:zos@127.0.0.1:55432/zos_test"
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
# Distinct test-only advisory lock key serializing cluster-global `mod_<slug>` role DDL
# across concurrent pytest processes sharing one Postgres server (never used in production).
_TEST_MODULE_ROLE_LOCK_KEY = 0x5A4F535F54455354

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


@pytest.fixture(autouse=True)
def _isolate_cluster_global_module_roles(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Serialize tests that create/drop cluster-global Postgres `mod_<slug>` roles across processes.

    Each pytest session gets its own isolated Postgres database, but Postgres roles are
    cluster-global. Without this guard, two concurrent pytest processes provisioning or
    purging `mod_inbox` / `mod_echo` collide on `ALTER ROLE` passwords and `DROP ROLE`
    (`DependentObjectsStillExist`). Acquiring a lightweight test-only advisory lock on the
    admin DB only when a test actually invokes `ModuleStorageProvisioner` keeps all other
    tests fully parallel while preventing role DDL races and cleaning up lingering schema
    ownership in our isolated DB before releasing the lock.
    """
    lock_conn: psycopg.Connection[Any] | None = None
    touched_roles: set[tuple[str, str]] = set()

    orig_provision = ModuleStorageProvisioner.provision_postgres
    orig_purge = ModuleStorageProvisioner.purge_storage

    def _acquire_role_lock() -> None:
        nonlocal lock_conn
        if lock_conn is not None:
            return
        admin_url = _ISOLATED_ADMIN_URL or os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)
        try:
            conn = psycopg.connect(admin_url, autocommit=True)
            conn.execute("SELECT pg_advisory_lock(%s)", (_TEST_MODULE_ROLE_LOCK_KEY,))
            lock_conn = conn
        except Exception as exc:
            logger.warning("Could not acquire test module-role advisory lock: %s", exc)

    async def _wrapped_provision(self: ModuleStorageProvisioner, *args: Any, **kwargs: Any) -> str:
        _acquire_role_lock()
        slug = kwargs.get("slug") or (args[1] if len(args) > 1 else None)
        base_url = kwargs.get("base_database_url") or (args[2] if len(args) > 2 else None)
        if isinstance(slug, str) and isinstance(base_url, str):
            touched_roles.add((base_url, slug))
        return await orig_provision(self, *args, **kwargs)

    async def _wrapped_purge(self: ModuleStorageProvisioner, *args: Any, **kwargs: Any) -> None:
        _acquire_role_lock()
        slug = kwargs.get("slug") or (args[1] if len(args) > 1 else None)
        if isinstance(slug, str) and _ISOLATED_DB_URL:
            touched_roles.add((_ISOLATED_DB_URL, slug))
        await orig_purge(self, *args, **kwargs)

    monkeypatch.setattr(ModuleStorageProvisioner, "provision_postgres", _wrapped_provision)
    monkeypatch.setattr(ModuleStorageProvisioner, "purge_storage", _wrapped_purge)

    try:
        yield
    finally:
        if touched_roles:
            for db_dsn, slug in touched_roles:
                try:
                    role_name, schema_name = module_role_and_schema(slug)
                    with psycopg.connect(db_dsn, autocommit=True) as conn:
                        conn.execute(
                            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name))
                        )
                        has_role = conn.execute(
                            "SELECT 1 FROM pg_roles WHERE rolname = %s",
                            (role_name,),
                        ).fetchone()
                        if has_role is not None:
                            conn.execute(
                                sql.SQL("DROP OWNED BY {} CASCADE").format(sql.Identifier(role_name))
                            )
                except Exception:
                    # DB may have been a per-test disposable DB already dropped by the test itself.
                    pass
        if lock_conn is not None:
            with contextlib.suppress(Exception):
                lock_conn.execute("SELECT pg_advisory_unlock(%s)", (_TEST_MODULE_ROLE_LOCK_KEY,))
            with contextlib.suppress(Exception):
                lock_conn.close()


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
