"""Shared test configuration: provision PostgreSQL for integration tests.

When ``PF_SVC_USER_DATABASE_URL`` is already set, that database is used as-is.
Otherwise a disposable PostgreSQL container is started and the ``USR_`` schema is
created by replaying the ``pf-db`` Alembic migrations that own it (0026, then
0030), so the tests exercise the real DDL (constraints and partial indexes)
instead of a copy.
``pf-db`` is read from ``PF_DB_PATH`` (default: the sibling ``../pf-db`` checkout).
"""

import asyncio
import importlib.util
import os
import sys
import types
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from support import Seeder

_DATABASE_URL_ENV = "PF_SVC_USER_DATABASE_URL"
_SCHEMA_MIGRATIONS = (
    "0026_user_identity_workspace_schema.py",
    "0030_invitation_pending_uniqueness.py",
)
_STATE: dict[str, object] = {"container": None, "message": ""}


def _pf_db_path() -> Path:
    """Resolve the pf-db checkout that owns the USR_ schema."""
    configured = os.getenv("PF_DB_PATH")
    base = Path(configured) if configured else Path(__file__).parents[2] / "pf-db"
    return base if base.is_absolute() else (Path.cwd() / base).resolve()


def _schema_statements(pf_db: Path) -> list[str]:
    """Collect the SQL the pf-db migrations execute, in order, without Alembic."""
    statements: list[str] = []
    op = types.SimpleNamespace(execute=statements.append)
    stub = types.ModuleType("alembic")
    stub.op = op  # type: ignore[attr-defined]
    previous = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        for index, name in enumerate(_SCHEMA_MIGRATIONS):
            path = pf_db / "alembic" / "versions" / name
            spec = importlib.util.spec_from_file_location(f"pf_db_usr_{index}", path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.upgrade()
    finally:
        if previous is None:
            del sys.modules["alembic"]
        else:
            sys.modules["alembic"] = previous
    return statements


async def _apply_schema(database_url: str, statements: list[str]) -> None:
    """Create the USR_ schema in the disposable database."""
    connection = await asyncpg.connect(database_url.replace("+asyncpg", "", 1))
    try:
        for statement in statements:
            await connection.execute(statement)
    finally:
        await connection.close()


def pytest_configure(config: pytest.Config) -> None:
    """Start a disposable PostgreSQL when no database URL is configured."""
    if os.getenv(_DATABASE_URL_ENV):
        _STATE["message"] = f"{_DATABASE_URL_ENV} provided; using it"
        return
    try:
        try:
            from testcontainers.community.postgres import PostgresContainer
        except ImportError:  # testcontainers < 4.15 only ships the old path
            from testcontainers.postgres import PostgresContainer

        statements = _schema_statements(_pf_db_path())
        container = PostgresContainer("postgres:16-alpine", driver="asyncpg")
        container.start()
    except Exception as error:  # noqa: BLE001
        _STATE["message"] = f"integration database unavailable: {error!r}"
        return
    _STATE["container"] = container
    database_url = container.get_connection_url()
    asyncio.run(_apply_schema(database_url, statements))
    os.environ[_DATABASE_URL_ENV] = database_url
    _STATE["message"] = "disposable PostgreSQL started for integration tests"


def pytest_report_header(config: pytest.Config) -> str:
    """Report how the integration database was provisioned (or why not)."""
    return f"pf-svc-user integration database: {_STATE['message']}"


def pytest_unconfigure(config: pytest.Config) -> None:
    """Stop the disposable PostgreSQL and clear the URL it provided."""
    container = _STATE["container"]
    if container is not None:
        container.stop()  # type: ignore[attr-defined]
        os.environ.pop(_DATABASE_URL_ENV, None)
        _STATE["container"] = None


@pytest.fixture(autouse=True)
def proxy_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the fake verifier accept the proxy identity; no production flag exists."""
    from user_service import api

    claims = {"email": api.PROXY_SERVICE_ACCOUNT_EMAIL, "email_verified": True}
    monkeypatch.setattr(api.id_token, "verify_oauth2_token", lambda *_a, **_k: claims)


@pytest_asyncio.fixture
async def seed() -> AsyncIterator[Seeder]:
    """Provide a seeder bound to the integration database."""
    engine = create_async_engine(os.environ["PF_SVC_USER_DATABASE_URL"])
    seeder = Seeder(async_sessionmaker(engine, expire_on_commit=False))
    try:
        yield seeder
    finally:
        await seeder.cleanup()
        await engine.dispose()
