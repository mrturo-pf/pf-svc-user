"""Async PostgreSQL session factory for pf-svc-user."""

import os
from collections.abc import AsyncIterator

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from user_service.persistence import (
    SqlAlchemyInvitationRepository,
    SqlAlchemyUserRepository,
    SqlAlchemyWorkspaceRepository,
)


_DATABASE_URL_ENV = "PF_SVC_USER_DATABASE_URL"


def create_database_engine(database_url: str):
    """Create an async engine with driver-compatible PostgreSQL options."""
    parsed_url = make_url(database_url)
    sslmode = parsed_url.query.get("sslmode")
    parsed_url = parsed_url.difference_update_query(["sslmode", "channel_binding"])
    connect_args = {"ssl": sslmode != "disable"} if sslmode is not None else {}
    return create_async_engine(
        parsed_url,
        connect_args=connect_args,
        pool_size=5,  # pf-db docs/connection-budget.md
        max_overflow=0,
        pool_recycle=300,
        pool_pre_ping=True,
    )


# One engine per URL: the pool limit only holds if the engine is shared, and a
# changed URL gets its own engine instead of being silently ignored.
# shortcut: engines are never disposed, the process lifetime owns them; upgrade if
# the URL can change at runtime
_engines: dict[str, AsyncEngine] = {}


def session_factory() -> async_sessionmaker[AsyncSession]:
    """Create a session factory from the dedicated service URL."""
    database_url = os.getenv(_DATABASE_URL_ENV)
    if not database_url:
        message = f"Missing required environment variable: {_DATABASE_URL_ENV}"
        raise RuntimeError(message)
    if database_url not in _engines:
        _engines[database_url] = create_database_engine(database_url)
    return async_sessionmaker(_engines[database_url], expire_on_commit=False)


async def repository_dependency() -> AsyncIterator[SqlAlchemyUserRepository]:
    """Yield one database-backed user repository per request."""
    factory = session_factory()
    async with factory() as session:
        yield SqlAlchemyUserRepository(session)


async def workspace_repository_dependency() -> AsyncIterator[
    SqlAlchemyWorkspaceRepository
]:
    """Yield one database-backed workspace repository per request."""
    factory = session_factory()
    async with factory() as session:
        yield SqlAlchemyWorkspaceRepository(session)


async def invitation_repository_dependency() -> AsyncIterator[
    SqlAlchemyInvitationRepository
]:
    """Yield one database-backed invitation repository per request."""
    factory = session_factory()
    async with factory() as session:
        yield SqlAlchemyInvitationRepository(session)
