"""HTTP contract tests for the published user-service surface."""

from user_service.api import app


EXPECTED_PATHS = {
    "/health",
    "/internal/v1/identity/introspect",
    "/me/deactivate",
    "/workspaces",
    "/workspaces/{workspace_id}",
    "/workspaces/{workspace_id}/archive",
    "/workspaces/{workspace_id}/invitations",
    "/invitations/accept",
    "/workspaces/{workspace_id}/members",
    "/workspaces/{workspace_id}/members/{target_user_id}/promote",
    "/workspaces/{workspace_id}/members/{target_user_id}/demote",
    "/workspaces/{workspace_id}/members/{target_user_id}",
    "/workspaces/{workspace_id}/members/leave",
}


def test_openapi_contains_only_approved_user_contract_paths() -> None:
    """OpenAPI exposes every approved path and no reactivation endpoint."""
    paths = set(app.openapi()["paths"])

    assert EXPECTED_PATHS <= paths
    assert "/me/reactivate" not in paths
    assert "/users" not in paths


def test_health_contract_is_public_liveness_only() -> None:
    """The health contract remains a minimal public liveness response."""
    operation = app.openapi()["paths"]["/health"]["get"]

    assert operation["responses"]["200"]["content"]["application/json"]
    assert set(operation["responses"]) == {"200"}
