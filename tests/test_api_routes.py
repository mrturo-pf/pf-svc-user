"""Route-level tests for success paths and stable error mapping."""

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from user_service.api import InMemoryUserRepository, app
from user_service.api_types import (
    InvitationCreateResponse,
    WorkspaceResponse,
)
from user_service.database import (
    invitation_repository_dependency,
    repository_dependency,
    workspace_repository_dependency,
)

client = TestClient(app, headers={"X-PF-Proxy-Token": "Bearer test-token"})
HEADERS = {"X-PF-User-ID": "1"}
WORKSPACE = WorkspaceResponse(id=1, name="Home", status="ACTIVE", is_administrator=True)
INVITATION = InvitationCreateResponse(
    id=3,
    workspace_id=1,
    normalized_email="guest@example.com",
    expires_at="2030-01-01T00:00:00Z",  # type: ignore[arg-type]
    token="t" * 43,
)
TOKEN_BODY = {"token": "t" * 43, "email": "guest@example.com", "email_verified": True}


class StubRepository:
    """Repository stub that returns or raises one configured outcome."""

    def __init__(self, outcome: object) -> None:
        """Store the outcome every repository method will produce."""
        self.outcome = outcome

    async def _respond(self, *_args: Any, **_kwargs: Any) -> Any:
        """Return the outcome, raising it when it is an exception."""
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    create = list_for_user = get = archive = members = _respond
    promote = demote = remove = leave = accept = deactivate_self = _respond


@pytest.fixture
def override() -> Iterator[Any]:
    """Install a stub for one dependency and restore the app afterwards."""
    previous: dict[Any, Any] = {}

    def install(dependency: Any, outcome: object) -> None:
        previous.setdefault(dependency, app.dependency_overrides.get(dependency))
        app.dependency_overrides[dependency] = lambda: StubRepository(outcome)

    yield install
    for dependency, original in previous.items():
        if original is None:
            app.dependency_overrides.pop(dependency, None)
        else:
            app.dependency_overrides[dependency] = original


NO_WORKSPACE = LookupError("WORKSPACE_NOT_FOUND")
NO_MEMBER = LookupError("MEMBER_NOT_FOUND")
NO_INVITATION = LookupError("INVITATION_NOT_FOUND")
ADMIN_REQUIRED = PermissionError("WORKSPACE_ADMIN_REQUIRED")
TRANSFER_REQUIRED = PermissionError("WORKSPACE_ADMIN_TRANSFER_REQUIRED")
MEMBERS = "/workspaces/1/members"
TARGET = f"{MEMBERS}/2"

WORKSPACE_CASES = [
    ("post", "/workspaces", {"name": "Home"}, WORKSPACE, 201),
    ("get", "/workspaces", None, [WORKSPACE], 200),
    ("get", "/workspaces/1", None, WORKSPACE, 200),
    ("get", "/workspaces/1", None, NO_WORKSPACE, 404),
    ("patch", "/workspaces/1/archive", None, WORKSPACE, 200),
    ("patch", "/workspaces/1/archive", None, NO_WORKSPACE, 404),
    ("patch", "/workspaces/1/archive", None, ADMIN_REQUIRED, 403),
    ("get", MEMBERS, None, [], 200),
    ("get", MEMBERS, None, NO_WORKSPACE, 404),
    ("get", MEMBERS, None, ADMIN_REQUIRED, 403),
    ("post", f"{TARGET}/promote", None, None, 204),
    ("post", f"{TARGET}/promote", None, NO_MEMBER, 404),
    ("post", f"{TARGET}/promote", None, ADMIN_REQUIRED, 403),
    ("post", f"{TARGET}/demote", None, None, 204),
    ("post", f"{TARGET}/demote", None, NO_MEMBER, 404),
    ("post", f"{TARGET}/demote", None, TRANSFER_REQUIRED, 409),
    ("delete", TARGET, None, None, 204),
    ("delete", TARGET, None, NO_MEMBER, 404),
    ("post", f"{MEMBERS}/leave", None, None, 204),
    ("post", f"{MEMBERS}/leave", None, NO_WORKSPACE, 404),
    ("post", f"{MEMBERS}/leave", None, TRANSFER_REQUIRED, 409),
]

INVITE = ("post", "/workspaces/1/invitations", {"email": "guest@example.com"})
ACCEPT = ("post", "/invitations/accept", TOKEN_BODY)
INVITATION_CASES = [
    (*INVITE, INVITATION, 201),
    (*INVITE, NO_WORKSPACE, 404),
    (*ACCEPT, 7, 200),
    (*ACCEPT, NO_INVITATION, 404),
    (*ACCEPT, PermissionError("EMAIL_NOT_VERIFIED"), 403),
]


def _status_and_detail(outcome: object, status: int) -> tuple[int, Any]:
    """Return the expected status and error detail for one stubbed outcome."""
    return status, str(outcome) if isinstance(outcome, Exception) else None


def _call(method: str, url: str, body: Any) -> Any:
    """Issue one request carrying the trusted user context."""
    return client.request(method, url, json=body, headers=HEADERS)


@pytest.mark.parametrize(
    ("method", "url", "body", "outcome", "status"),
    WORKSPACE_CASES + INVITATION_CASES,
)
def test_routes_map_outcomes(
    override: Any, method: str, url: str, body: Any, outcome: object, status: int
) -> None:
    """Routes return success bodies and stable error codes."""
    override(workspace_repository_dependency, outcome)
    override(invitation_repository_dependency, outcome)

    response = _call(method, url, body)

    expected_status, detail = _status_and_detail(outcome, status)
    assert response.status_code == expected_status
    if detail is not None:
        assert response.json() == {"detail": detail}


@pytest.mark.parametrize(
    ("error", "status"),
    [(LookupError("USER_NOT_FOUND"), 404), (PermissionError("BLOCKED"), 409)],
)
def test_self_deactivation_maps_repository_errors(
    override: Any, error: Exception, status: int
) -> None:
    """Self-deactivation failures keep stable HTTP codes."""
    override(repository_dependency, error)

    response = client.post(
        "/me/deactivate",
        json={"confirm": True},
        headers={**HEADERS, "X-PF-Auth-Time": str(int(time.time()))},
    )

    assert response.status_code == status
    assert response.json() == {"detail": str(error)}


@pytest.mark.asyncio
async def test_in_memory_repository_rejects_unknown_user_deactivation() -> None:
    """The in-memory test repository mirrors the not-found contract."""
    with pytest.raises(LookupError, match="USER_NOT_FOUND"):
        await InMemoryUserRepository().deactivate_self(1)
