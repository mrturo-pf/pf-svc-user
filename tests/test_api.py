"""Contract tests for the first pf-svc-user slice."""

import time

from fastapi.testclient import TestClient

from user_service.api import InMemoryUserRepository, app
from user_service.database import repository_dependency


test_repository = InMemoryUserRepository(allowlisted_emails={"owner@example.com"})
app.dependency_overrides[repository_dependency] = lambda: test_repository
client = TestClient(app)


def test_health_is_public() -> None:
    """Health returns liveness without authentication."""
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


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
