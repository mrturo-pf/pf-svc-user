"""Contract tests for the first pf-svc-user slice."""

import time

import pytest
from fastapi.testclient import TestClient

from user_service.api import InMemoryUserRepository, app
from user_service.database import (
    repository_dependency,
    workspace_repository_dependency,
)

test_repository = InMemoryUserRepository(allowlisted_emails={"owner@example.com"})
app.dependency_overrides[repository_dependency] = lambda: test_repository
client = TestClient(app, headers={"X-PF-Proxy-Token": "Bearer test-token"})


@pytest.mark.parametrize(
    "error_code",
    ["WORKSPACE_LAST_MEMBER", "WORKSPACE_ADMIN_TRANSFER_REQUIRED"],
)
def test_remove_member_maps_invariant_errors_to_conflict(error_code: str) -> None:
    """Removal invariant errors are stable HTTP conflicts."""

    class FailingWorkspaceRepository:
        async def remove(
            self, user_id: int, workspace_id: int, target_user_id: int
        ) -> None:
            raise PermissionError(error_code)

    app.dependency_overrides[workspace_repository_dependency] = lambda: (
        FailingWorkspaceRepository()
    )
    try:
        response = client.delete(
            "/workspaces/1/members/1",
            headers={"X-PF-User-ID": "1"},
        )
    finally:
        app.dependency_overrides.pop(workspace_repository_dependency, None)

    assert response.status_code == 409
    assert response.json() == {"detail": error_code}


def test_health_is_public() -> None:
    """Health returns liveness without authentication."""
    response = client.get("/health")

    body = response.json()
    assert response.status_code == 200
    assert set(body) == {"status", "service", "uptime_seconds"}
    assert body["status"] == "ok"
    assert body["service"] == "pf-svc-user"
    assert body["uptime_seconds"] >= 0


def test_introspection_jit_provisions_verified_identity() -> None:
    """Verified claims create an idempotent local identity record."""
    payload = {
        "identity_uid": "uid-123",
        "email": "owner@example.com",
        "email_verified": True,
    }

    first = client.post("/internal/v1/identity/introspect", json=payload)
    second = client.post("/internal/v1/identity/introspect", json=payload)

    assert first.status_code == 200
    assert first.json() == {
        "identity_uid": "uid-123",
        "user_id": 1,
        "status": "ACTIVE",
        "provisioned": True,
    }
    assert second.json() == first.json()


def test_introspection_rejects_unknown_identity() -> None:
    """Unknown verified identities fail closed without allowlist approval."""
    response = client.post(
        "/internal/v1/identity/introspect",
        json={
            "identity_uid": "uid-unknown",
            "email": "unknown@example.com",
            "email_verified": True,
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "REGISTRATION_NOT_ALLOWED"


def test_self_deactivation_requires_confirmation() -> None:
    """Self-deactivation rejects a missing confirmation field."""
    response = client.post(
        "/me/deactivate",
        headers={
            "X-PF-User-ID": "1",
            "X-PF-Auth-Time": str(int(time.time())),
        },
        json={},
    )

    assert response.status_code == 422


def test_reactivation_endpoint_is_not_exposed() -> None:
    """Initial release intentionally exposes no reactivation endpoint."""
    response = client.post(
        "/me/reactivate",
        headers={"X-PF-User-ID": "1"},
    )

    assert response.status_code == 404


def test_self_deactivation_requires_recent_authentication() -> None:
    """Self-deactivation requires an explicit confirmation and recent auth time."""
    now = int(time.time())
    response = client.post(
        "/me/deactivate",
        headers={
            "X-PF-User-ID": "1",
            "X-PF-Auth-Time": str(now - 301),
        },
        json={"confirm": True},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "AUTH_TIME_TOO_OLD"


def test_self_deactivation_disables_identity() -> None:
    """A confirmed recent self-deactivation disables the local identity."""
    response = client.post(
        "/me/deactivate",
        headers={
            "X-PF-User-ID": "1",
            "X-PF-Auth-Time": str(int(time.time())),
        },
        json={"confirm": True},
    )

    assert response.status_code == 204
    introspection = client.post(
        "/internal/v1/identity/introspect",
        json={
            "identity_uid": "uid-123",
            "email": "owner@example.com",
            "email_verified": True,
        },
    )
    assert introspection.json()["status"] == "DISABLED"


def test_introspection_rejects_unverified_identity() -> None:
    """Unverified identity claims fail closed."""
    response = client.post(
        "/internal/v1/identity/introspect",
        json={
            "identity_uid": "uid-unverified",
            "email": "owner@example.com",
            "email_verified": False,
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "EMAIL_NOT_VERIFIED"
