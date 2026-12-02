"""Contract tests for the first pf-svc-user slice."""

from fastapi.testclient import TestClient

from user_service.api import InMemoryUserRepository, app
from user_service.database import repository_dependency


test_repository = InMemoryUserRepository()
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
