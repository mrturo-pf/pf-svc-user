"""Unit tests for database wiring, the Identity Platform client, and the job."""

import importlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from user_service import database, identity_platform, job
from user_service.emergency_disable import emergency_disable
from user_service.persistence import (
    SqlAlchemyInvitationRepository,
    SqlAlchemyUserRepository,
    SqlAlchemyWorkspaceRepository,
)


class ScriptedSession:
    """Async session stub replaying queued query results."""

    def __init__(
        self, scalars: list[Any] | None = None, scalar: list[Any] | None = None
    ):
        """Queue the results each call will return, in order."""
        self._scalars = list(scalars or [])
        self._scalar = list(scalar or [])
        self.commits = 0
        self.rollbacks = 0

    async def scalars(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        """Return the next queued multi-row result."""
        return self._scalars.pop(0)

    async def scalar(self, *_args: Any, **_kwargs: Any) -> Any:
        """Return the next queued single-row result."""
        return self._scalar.pop(0)

    async def execute(self, *_args: Any, **_kwargs: Any) -> None:
        """Accept a statement without running it."""

    async def commit(self) -> None:
        """Count commits."""
        self.commits += 1

    async def rollback(self) -> None:
        """Count rollbacks."""
        self.rollbacks += 1


class FakeContext:
    """Async context manager yielding a fixed value."""

    def __init__(self, value: Any) -> None:
        """Store the value to yield."""
        self.value = value

    async def __aenter__(self) -> Any:
        """Yield the stored value."""
        return self.value

    async def __aexit__(self, *_exc: object) -> None:
        """Never suppress exceptions."""


@pytest.mark.parametrize(
    ("query", "expected_args", "expected_query"),
    [
        ("", {}, {}),
        ("?sslmode=disable", {"ssl": False}, {}),
        ("?sslmode=require&channel_binding=require", {"ssl": True}, {}),
    ],
)
def test_create_database_engine_translates_libpq_options(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    expected_args: dict[str, bool],
    expected_query: dict[str, str],
) -> None:
    """libpq-only URL options become asyncpg connect arguments."""
    captured: dict[str, Any] = {}

    def fake_create(url: Any, **kwargs: Any) -> str:
        captured.update(url=url, **kwargs)
        return "engine"

    monkeypatch.setattr(database, "create_async_engine", fake_create)

    engine = database.create_database_engine(
        f"postgresql+asyncpg://u:p@localhost/db{query}"
    )

    assert engine == "engine"
    assert captured["connect_args"] == expected_args
    assert dict(captured["url"].query) == expected_query
    assert captured["pool_pre_ping"] is True


def test_create_database_engine_applies_connection_budget_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine is bounded by the pf-db connection budget (5 + 0 overflow)."""
    captured: dict[str, Any] = {}

    def fake_create(url: Any, **kwargs: Any) -> str:
        captured.update(url=url, **kwargs)
        return "engine"

    monkeypatch.setattr(database, "create_async_engine", fake_create)

    database.create_database_engine("postgresql+asyncpg://u:p@localhost/db")

    assert captured["pool_size"] == 5
    assert captured["max_overflow"] == 0
    assert captured["pool_recycle"] == 300
    assert captured["pool_pre_ping"] is True


@pytest.fixture
def fresh_database_module() -> Iterator[Any]:
    """Reload the module so tests do not share engines.

    Reloading resets the module-level engine cache `_engines`, which
    `session_factory()` fills lazily, before and after each test.
    """
    importlib.reload(database)
    yield database
    importlib.reload(database)


def test_session_factory_shares_one_engine(
    monkeypatch: pytest.MonkeyPatch, fresh_database_module: Any
) -> None:
    """Every request reuses one lazily created engine instead of building its own."""
    created: list[object] = []

    def fake_create(_url: Any, **_kwargs: Any) -> object:
        created.append(object())
        return created[-1]

    monkeypatch.setattr(fresh_database_module, "create_async_engine", fake_create)
    monkeypatch.setenv("PF_SVC_USER_DATABASE_URL", "postgresql+asyncpg://u:p@h/db")

    first = fresh_database_module.session_factory()
    second = fresh_database_module.session_factory()

    assert len(created) == 1, f"engine built {len(created)} times, expected 1"
    assert first.kw["bind"] is second.kw["bind"] is created[0]


def test_session_factory_requires_url_even_after_engine_exists(
    monkeypatch: pytest.MonkeyPatch, fresh_database_module: Any
) -> None:
    """A cached engine never hides a missing URL."""
    monkeypatch.setattr(
        fresh_database_module, "create_async_engine", lambda *_a, **_k: object()
    )
    monkeypatch.setenv("PF_SVC_USER_DATABASE_URL", "postgresql+asyncpg://u:p@h/db")
    fresh_database_module.session_factory()
    monkeypatch.delenv("PF_SVC_USER_DATABASE_URL")

    with pytest.raises(
        RuntimeError,
        match="Missing required environment variable: PF_SVC_USER_DATABASE_URL",
    ):
        fresh_database_module.session_factory()


def test_session_factory_requires_dedicated_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing service URL fails clearly instead of falling back."""
    monkeypatch.delenv("PF_SVC_USER_DATABASE_URL", raising=False)

    with pytest.raises(RuntimeError, match="PF_SVC_USER_DATABASE_URL"):
        database.session_factory()


def test_session_factory_builds_sessionmaker(
    monkeypatch: pytest.MonkeyPatch, fresh_database_module: Any
) -> None:
    """A configured URL yields a session factory without connecting."""
    monkeypatch.setenv(
        "PF_SVC_USER_DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db"
    )

    factory = fresh_database_module.session_factory()

    assert factory.kw["expire_on_commit"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dependency", "repository_type"),
    [
        (database.repository_dependency, SqlAlchemyUserRepository),
        (database.workspace_repository_dependency, SqlAlchemyWorkspaceRepository),
        (database.invitation_repository_dependency, SqlAlchemyInvitationRepository),
    ],
)
async def test_repository_dependencies_wrap_one_session(
    monkeypatch: pytest.MonkeyPatch, dependency: Any, repository_type: type
) -> None:
    """Each dependency yields its repository bound to a request-scoped session."""
    session = object()
    monkeypatch.setattr(
        database, "session_factory", lambda: lambda: FakeContext(session)
    )

    repositories = [repository async for repository in dependency()]

    assert len(repositories) == 1
    assert isinstance(repositories[0], repository_type)
    assert repositories[0].session is session


class FakeAuthorizedSession:
    """Records Identity Platform requests instead of calling the network."""

    posts: list[dict[str, Any]] = []

    def __init__(self, credentials: object) -> None:
        """Remember the credentials used."""
        self.credentials = credentials

    def post(self, url: str, json: dict[str, Any], timeout: int) -> Any:
        """Record one request and return a successful response."""
        FakeAuthorizedSession.posts.append(
            {"url": url, "json": json, "timeout": timeout}
        )
        return SimpleNamespace(raise_for_status=lambda: None)


def test_identity_platform_client_disables_and_revokes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client sends the minimal administrative updates through ADC."""
    FakeAuthorizedSession.posts = []
    monkeypatch.setattr(identity_platform, "default", lambda scopes: ("creds", None))
    monkeypatch.setattr(identity_platform, "AuthorizedSession", FakeAuthorizedSession)
    monkeypatch.setattr(identity_platform.time, "time", lambda: 1234.9)

    client = identity_platform.IdentityPlatformClient("project-1")
    client.disable_user("uid-1")
    client.revoke_refresh_tokens("uid-1")

    disable, revoke = FakeAuthorizedSession.posts
    assert disable["url"].endswith("/projects/project-1/accounts:update")
    assert disable["json"] == {"localId": "uid-1", "disableUser": True}
    assert revoke["json"] == {"localId": "uid-1", "validSince": 1234}
    assert disable["timeout"] == revoke["timeout"] == 30


def _action(action_type: str) -> SimpleNamespace:
    """Build an outbox action stand-in."""
    return SimpleNamespace(
        id=1,
        user_id=9,
        action_type=action_type,
        status="PENDING",
        attempts=0,
        available_at=None,
        processed_at=None,
        last_error=None,
    )


@pytest.mark.asyncio
async def test_process_batch_returns_zero_without_ready_actions() -> None:
    """An empty claim commits nothing and reports zero processed actions."""
    session = ScriptedSession(scalars=[[]])

    assert await job.process_batch(session, object(), 10) == 0  # type: ignore[arg-type]
    assert session.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identity_uid", "action_type", "error"),
    [
        (None, "DISABLE_IDENTITY", "USER_NOT_FOUND"),
        ("uid-1", "UNKNOWN", "UNSUPPORTED_ACTION:UNKNOWN"),
    ],
)
async def test_process_batch_marks_unprocessable_actions_failed(
    identity_uid: str | None, action_type: str, error: str
) -> None:
    """Missing users and unsupported actions are retried later, never dropped."""
    action = _action(action_type)
    session = ScriptedSession(scalars=[[action]], scalar=[identity_uid])

    processed = await job.process_batch(session, object(), 10)  # type: ignore[arg-type]

    assert processed == 0
    assert action.status == "FAILED"
    assert action.last_error == error
    assert action.attempts == 1


@pytest.mark.asyncio
async def test_run_processes_one_batch_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job entrypoint wires the engine, client, and batch size together."""
    disposed: list[bool] = []
    seen: dict[str, Any] = {}

    class FakeEngine:
        async def dispose(self) -> None:
            disposed.append(True)

    async def fake_process_batch(session: object, client: object, size: int) -> int:
        seen.update(session=session, client=client, size=size)
        return 2

    monkeypatch.setenv("PF_SVC_USER_DATABASE_URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "project-1")
    monkeypatch.setenv("PF_SVC_USER_OUTBOX_BATCH_SIZE", "7")
    monkeypatch.setattr(job, "create_database_engine", lambda _url: FakeEngine())
    monkeypatch.setattr(
        job, "async_sessionmaker", lambda _engine, **_kw: lambda: FakeContext("session")
    )
    monkeypatch.setattr(
        job, "IdentityPlatformClient", lambda project: f"client:{project}"
    )
    monkeypatch.setattr(job, "process_batch", fake_process_batch)

    await job.run()

    assert seen == {"session": "session", "client": "client:project-1", "size": 7}
    assert disposed == [True]


def _member(user_id: int, administrator: bool = False) -> SimpleNamespace:
    """Build a workspace-member stand-in."""
    return SimpleNamespace(
        user_id=user_id, is_administrator=administrator, left_at=None
    )


@pytest.mark.asyncio
async def test_emergency_disable_rejects_unknown_user() -> None:
    """A user that does not exist cannot be disabled."""
    session = ScriptedSession(scalars=[[]])

    with pytest.raises(LookupError, match="USER_NOT_FOUND"):
        await emergency_disable(session, 5, {})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_emergency_disable_is_idempotent_for_disabled_user() -> None:
    """Disabling an already disabled user changes nothing."""
    target = SimpleNamespace(id=5, status="DISABLED")
    session = ScriptedSession(scalars=[[target]])

    assert await emergency_disable(session, 5, {}) == []  # type: ignore[arg-type]
    assert session.commits == 0


@pytest.mark.asyncio
async def test_emergency_disable_skips_workspace_when_membership_vanished() -> None:
    """A membership that ended before the lock was taken is not changed."""
    target = SimpleNamespace(id=5, status="ACTIVE")
    workspace = SimpleNamespace(status="ACTIVE")
    session = ScriptedSession(
        scalars=[[target], [10], []],
        scalar=[workspace],
    )

    assert await emergency_disable(session, 5, {}) == []  # type: ignore[arg-type]
    assert target.status == "DISABLED"
    assert session.commits == 1
