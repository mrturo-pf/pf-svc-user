"""Contract tests for the proxy-caller check (IMP-036).

Contract for the middleware in ``user_service.api``; it must keep these exact names:

* Every route except ``GET /health`` (also ``/docs``, ``/redoc``, ``/openapi.json``,
  ``HEAD`` and ``OPTIONS``) requires ``X-PF-Proxy-Token: Bearer <jwt>``.
* The verifier is ``user_service.api.id_token.verify_oauth2_token(token, request,
  audience=<constant>, clock_skew_in_seconds=PROXY_CLOCK_SKEW_SECONDS)``, where
  ``id_token`` is the module attribute created by ``from google.oauth2 import
  id_token``. These tests replace that attribute (no network).
* Module-level constants in ``user_service.api``: ``PROXY_SERVICE_ACCOUNT_EMAIL``,
  ``PROXY_TOKEN_AUDIENCE``, ``PROXY_CLOCK_SKEW_SECONDS`` (10) and
  ``PROXY_CERT_FETCH_TIMEOUT_SECONDS`` (5). The tests monkeypatch the first two; they
  are code constants, never environment variables.
* A verifier bug is logged on ``user_service.api`` by exception class name only.
* Errors keep the existing shape ``{"detail": "<CODE>"}``.

  ====  ==================================  =====================================
  Code  Detail                              When
  ====  ==================================  =====================================
  503   PROXY_IDENTITY_NOT_CONFIGURED       a constant is empty or not a string
  401   PROXY_AUTH_REQUIRED                 header missing or not ``Bearer <jwt>``
  401   PROXY_AUTH_INVALID                  verifier raises, or email_verified
                                            is not ``True``
  503   PROXY_AUTH_UNAVAILABLE              verifier raises ``TransportError``
  403   CALLER_NOT_PERMITTED                valid token of another email
  ====  ==================================  =====================================
"""

import os
import re
import time
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from google.auth.exceptions import TransportError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from support import Seeder
from user_service import api
from user_service.api import app
from user_service.database import (
    invitation_repository_dependency,
    repository_dependency,
    workspace_repository_dependency,
)
from user_service.persistence import UserModel

PROXY_EMAIL = "pf-proxy@pf-test.iam.gserviceaccount.com"
AUDIENCE = "https://pf-svc-user-test.example.invalid"
PROXY_JWT = "jwt.proxy.ok"
OTHER_JWT = "jwt.other.ok"
OTHER_EMAIL = "attacker@pf-test.iam.gserviceaccount.com"
HEADER = "X-PF-Proxy-Token"
FORGED = {
    "X-PF-User-ID": "1",
    "X-PF-User-Email": "victim@example.com",
    "X-PF-Principal-Type": "user",
    "X-PF-Auth-Time": str(int(time.time())),
}
_DB_REQUIRED = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)


def _protected_routes() -> list[tuple[str, str]]:
    """Return (method, concrete path) for every API route except GET /health."""
    routes = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.path == "/health":
            continue
        url = re.sub(r"\{[^}]+\}", "1", route.path)
        routes.extend(
            (method, url) for method in sorted(route.methods - {"HEAD", "OPTIONS"})
        )
    return routes


PROTECTED = _protected_routes()
ROUTE_IDS = [f"{method} {url}" for method, url in PROTECTED]


class SpyRepository:
    """Repository stand-in that records every method call and returns an empty list."""

    def __init__(self, calls: list[str]) -> None:
        """Share one call log between the three repository dependencies."""
        self._calls = calls

    def __getattr__(self, name: str) -> Any:
        """Return an async recorder for any repository method."""

        async def record(*_args: Any, **_kwargs: Any) -> list[Any]:
            self._calls.append(name)
            return []

        return record


class Verifier:
    """Fake ``google.oauth2.id_token`` that maps a token to claims or an exception."""

    def __init__(self) -> None:
        """Register the two well-known tokens."""
        self.calls: list[dict[str, Any]] = []
        self.outcomes: dict[str, Any] = {
            PROXY_JWT: {"email": PROXY_EMAIL, "email_verified": True},
            OTHER_JWT: {"email": OTHER_EMAIL, "email_verified": True},
        }
        self.verify_oauth2_token = self._verify

    def _verify(
        self,
        token: str,
        request: Any,
        audience: Any = None,
        clock_skew_in_seconds: int = 0,
    ) -> Any:
        """Record the call, then return the claims or raise the registered error."""
        self.calls.append(
            {
                "token": token,
                "request": request,
                "audience": audience,
                "clock_skew_in_seconds": clock_skew_in_seconds,
            }
        )
        outcome = self.outcomes.get(token, ValueError(f"bad token {token}"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def verifier(monkeypatch: pytest.MonkeyPatch) -> Verifier:
    """Install valid constants and the fake verifier on ``user_service.api``."""
    fake = Verifier()
    # raising=False: the seam does not exist yet; the tests must fail on behavior.
    monkeypatch.setattr(api, "id_token", fake, raising=False)
    monkeypatch.setattr(api, "PROXY_SERVICE_ACCOUNT_EMAIL", PROXY_EMAIL, raising=False)
    monkeypatch.setattr(api, "PROXY_TOKEN_AUDIENCE", AUDIENCE, raising=False)
    return fake


@pytest.fixture
def clean_overrides() -> Any:
    """Drop dependency overrides left by other modules and restore them afterwards."""
    saved = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)


@pytest.fixture
def repo_calls(clean_overrides: None) -> list[str]:
    """Replace the three repository dependencies with one recording spy."""
    calls: list[str] = []
    for dependency in (
        repository_dependency,
        workspace_repository_dependency,
        invitation_repository_dependency,
    ):
        app.dependency_overrides[dependency] = lambda: SpyRepository(calls)
    return calls


@pytest.fixture
def client(verifier: Verifier, repo_calls: list[str]) -> TestClient:
    """Return a client that reports a server error as a 500 instead of raising."""
    return TestClient(app, raise_server_exceptions=False)


def _bearer(token: str) -> dict[str, str]:
    """Build the dedicated proxy-token header."""
    return {HEADER: f"Bearer {token}"}


def _send(client: TestClient, method: str, url: str, headers: dict[str, str]) -> Any:
    """Send one request with an empty JSON body (the check runs before validation)."""
    return client.request(method, url, json={}, headers=headers)


@pytest.mark.parametrize(("method", "url"), PROTECTED, ids=ROUTE_IDS)
def test_business_routes_reject_non_proxy_token_without_repository_call(
    client: TestClient,
    verifier: Verifier,
    repo_calls: list[str],
    method: str,
    url: str,
) -> None:
    """A valid token of another identity is refused and no repository is touched."""
    response = _send(client, method, url, {**FORGED, **_bearer(OTHER_JWT)})

    assert response.status_code == 403
    assert response.json() == {"detail": "CALLER_NOT_PERMITTED"}
    assert repo_calls == []
    assert [call["token"] for call in verifier.calls] == [OTHER_JWT]


@_DB_REQUIRED
@pytest.mark.asyncio
async def test_introspection_rejects_non_proxy_token_and_provisions_nothing(
    verifier: Verifier, clean_overrides: None, seed: Seeder
) -> None:
    """Forged introspection claims from a non-proxy caller create no USR_ user."""
    email = await seed.allow("forged-intro")
    identity_uid = f"forged-uid-{seed.suffix}"
    payload = {"identity_uid": identity_uid, "email": email, "email_verified": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.post(
            "/internal/v1/identity/introspect",
            json=payload,
            headers=_bearer(OTHER_JWT),
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "CALLER_NOT_PERMITTED"}
    assert await _users_with_uid(identity_uid) == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {HEADER: ""},
        {HEADER: PROXY_JWT},
        {HEADER: "Basic abc"},
        {HEADER: "Bearer "},
        {"Authorization": f"Bearer {PROXY_JWT}"},
    ],
    ids=["absent", "empty", "no-scheme", "basic", "empty-bearer", "authorization-only"],
)
def test_missing_proxy_token_is_401(
    client: TestClient, verifier: Verifier, repo_calls: list[str], headers: dict
) -> None:
    """A missing or malformed dedicated header is PROXY_AUTH_REQUIRED."""
    response = client.get("/workspaces", headers={"X-PF-User-ID": "1", **headers})

    assert response.status_code == 401
    assert response.json() == {"detail": "PROXY_AUTH_REQUIRED"}
    assert verifier.calls == []
    assert repo_calls == []


def test_invalid_proxy_token_is_401(
    client: TestClient, verifier: Verifier, repo_calls: list[str]
) -> None:
    """A token the verifier rejects is PROXY_AUTH_INVALID and is never echoed."""
    response = client.get(
        "/workspaces", headers={"X-PF-User-ID": "1", **_bearer("jwt.forged")}
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "PROXY_AUTH_INVALID"}
    assert len(verifier.calls) == 1
    assert repo_calls == []
    assert "jwt.forged" not in response.text


@pytest.mark.parametrize(
    "claims",
    [
        {"email": PROXY_EMAIL, "email_verified": False},
        {"email": PROXY_EMAIL},
        {"email": PROXY_EMAIL, "email_verified": "true"},
    ],
    ids=["false", "missing", "string-true"],
)
def test_unverified_email_proxy_claims_is_401(
    client: TestClient, verifier: Verifier, repo_calls: list[str], claims: dict
) -> None:
    """Proxy email without email_verified is exactly True is PROXY_AUTH_INVALID."""
    verifier.outcomes["jwt.unverified"] = claims

    response = client.get(
        "/workspaces", headers={"X-PF-User-ID": "1", **_bearer("jwt.unverified")}
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "PROXY_AUTH_INVALID"}
    assert repo_calls == []


def test_transport_error_is_503(
    client: TestClient, verifier: Verifier, repo_calls: list[str]
) -> None:
    """A certificate-fetch failure is PROXY_AUTH_UNAVAILABLE, not an invalid token."""
    verifier.outcomes["jwt.transport"] = TransportError("certs unreachable")

    response = client.get(
        "/workspaces", headers={"X-PF-User-ID": "1", **_bearer("jwt.transport")}
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "PROXY_AUTH_UNAVAILABLE"}
    assert repo_calls == []


@pytest.mark.parametrize(
    "email", [PROXY_EMAIL, PROXY_EMAIL.upper()], ids=["exact", "upper-case"]
)
def test_proxy_token_is_accepted_on_business_route(
    client: TestClient, verifier: Verifier, repo_calls: list[str], email: str
) -> None:
    """Positive control: the verified proxy identity reaches the route."""
    verifier.outcomes["jwt.proxy.case"] = {"email": email, "email_verified": True}

    response = client.get(
        "/workspaces", headers={"X-PF-User-ID": "1", **_bearer("jwt.proxy.case")}
    )

    assert [call["token"] for call in verifier.calls] == ["jwt.proxy.case"]
    assert response.status_code == 200
    assert response.json() == []
    assert repo_calls == ["list_for_user"]


def test_verifier_receives_configured_audience(
    client: TestClient, verifier: Verifier
) -> None:
    """The audience is the PROXY_TOKEN_AUDIENCE constant and the bare JWT is sent."""
    client.get("/workspaces", headers={"X-PF-User-ID": "1", **_bearer(PROXY_JWT)})

    assert len(verifier.calls) == 1
    assert verifier.calls[0]["audience"] == AUDIENCE
    assert verifier.calls[0]["token"] == PROXY_JWT


def test_verifier_allows_ten_seconds_of_clock_skew(
    client: TestClient, verifier: Verifier
) -> None:
    """A fresh token must not be rejected for a few seconds of clock drift."""
    client.get("/workspaces", headers={"X-PF-User-ID": "1", **_bearer(PROXY_JWT)})

    assert len(verifier.calls) == 1
    # getattr: a missing constant is an assertion mismatch, not an AttributeError.
    assert getattr(api, "PROXY_CLOCK_SKEW_SECONDS", None) == 10
    assert verifier.calls[0]["clock_skew_in_seconds"] == 10


class _StubSession:
    """Session stand-in that records the timeout of the one HTTP call."""

    def __init__(self) -> None:
        """Start with no recorded call."""
        self.timeouts: list[Any] = []

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        """Record the timeout and return a minimal response."""
        self.timeouts.append(kwargs.get("timeout"))
        return httpx.Response(200, content=b"{}")

    def close(self) -> None:
        """Satisfy ``Request.__del__``."""


def test_certificate_fetch_uses_a_bounded_timeout(
    client: TestClient, verifier: Verifier
) -> None:
    """The request handed to the verifier bounds the certificate fetch to 5 s."""
    client.get("/workspaces", headers={"X-PF-User-ID": "1", **_bearer(PROXY_JWT)})
    request = verifier.calls[0]["request"]
    stub = _StubSession()
    request.session = stub

    try:
        request("https://certs.example.invalid/certs", method="GET")
    except Exception:  # noqa: BLE001 - only the recorded timeout matters here
        pass

    assert getattr(api, "PROXY_CERT_FETCH_TIMEOUT_SECONDS", None) == 5
    assert stub.timeouts == [5]


def test_verifier_bug_is_logged_by_class_name_only(
    client: TestClient,
    verifier: Verifier,
    repo_calls: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected verifier error is 401 and leaves one safe warning."""
    verifier.outcomes["jwt.bug"] = RuntimeError("secret-token-text")

    with caplog.at_level("DEBUG", logger="user_service.api"):
        response = client.get(
            "/workspaces", headers={"X-PF-User-ID": "1", **_bearer("jwt.bug")}
        )

    assert response.status_code == 401
    assert response.json() == {"detail": "PROXY_AUTH_INVALID"}
    assert repo_calls == []
    records = [
        r
        for r in caplog.records
        if r.name == "user_service.api" and r.levelname == "WARNING"
    ]
    assert len(records) == 1
    text = records[0].getMessage()
    assert "RuntimeError" in text
    for forbidden in ("jwt.bug", "secret-token-text", PROXY_EMAIL):
        assert forbidden not in text


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_routes_require_the_proxy_token(
    client: TestClient, verifier: Verifier, path: str
) -> None:
    """Generated documentation is not public: it needs the proxy token."""
    denied = client.get(path)

    assert denied.status_code == 401
    assert denied.json() == {"detail": "PROXY_AUTH_REQUIRED"}
    assert client.get(path, headers=_bearer(PROXY_JWT)).status_code == 200


@pytest.mark.parametrize(
    ("method", "url"),
    [("HEAD", "/health"), ("OPTIONS", "/health"), ("GET", "/health/")],
    ids=["head", "options", "trailing-slash"],
)
def test_health_variants_require_the_proxy_token(
    client: TestClient, verifier: Verifier, method: str, url: str
) -> None:
    """Only plain GET /health is public; its variants need the proxy token."""
    response = client.request(method, url, follow_redirects=False)

    assert response.status_code == 401
    if method != "HEAD":  # a HEAD response has no body
        assert response.json() == {"detail": "PROXY_AUTH_REQUIRED"}
    assert verifier.calls == []


def test_health_stays_public_without_token(
    client: TestClient, verifier: Verifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /health needs no token, even when the proxy identity is misconfigured."""
    monkeypatch.setattr(api, "PROXY_SERVICE_ACCOUNT_EMAIL", "", raising=False)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert verifier.calls == []


@pytest.mark.parametrize(
    "constant", ["PROXY_SERVICE_ACCOUNT_EMAIL", "PROXY_TOKEN_AUDIENCE"]
)
@pytest.mark.parametrize(
    "value", ["", None, 123], ids=["empty", "none", "not-a-string"]
)
def test_unset_proxy_identity_config_rejects_every_protected_route(
    client: TestClient,
    verifier: Verifier,
    repo_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    constant: str,
    value: Any,
) -> None:
    """An invalid constant is PROXY_IDENTITY_NOT_CONFIGURED; the verifier never runs."""
    monkeypatch.setattr(api, constant, value, raising=False)

    for method, url in PROTECTED:
        response = _send(client, method, url, {**FORGED, **_bearer(PROXY_JWT)})
        assert response.status_code == 503, f"{method} {url}"
        assert response.json() == {"detail": "PROXY_IDENTITY_NOT_CONFIGURED"}

    assert verifier.calls == []
    assert repo_calls == []


@_DB_REQUIRED
@pytest.mark.asyncio
async def test_forged_auth_time_deactivation_from_non_proxy_caller_leaves_user_active(
    verifier: Verifier, clean_overrides: None, seed: Seeder
) -> None:
    """A forged fresh X-PF-Auth-Time from a non-proxy caller deactivates nobody."""
    user_id = await seed.user("victim")
    headers = {
        "X-PF-User-ID": str(user_id),
        "X-PF-Auth-Time": str(int(time.time())),
        **_bearer(OTHER_JWT),
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.post(
            "/me/deactivate", json={"confirm": True}, headers=headers
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "CALLER_NOT_PERMITTED"}
    assert await _user_status(user_id) == "ACTIVE"


@pytest.mark.parametrize(
    "outcome",
    [
        ValueError("jwt.secret.value rejected"),
        TransportError("jwt.secret.value unreachable"),
        {"email": OTHER_EMAIL, "email_verified": True},
        {"email": PROXY_EMAIL, "email_verified": False},
    ],
    ids=["invalid", "transport", "other-identity", "unverified"],
)
def test_token_never_appears_in_response_body(
    client: TestClient, verifier: Verifier, outcome: Any
) -> None:
    """No rejection body or header echoes the token or the configured proxy email."""
    verifier.outcomes["jwt.secret.value"] = outcome

    response = client.get(
        "/workspaces", headers={"X-PF-User-ID": "1", **_bearer("jwt.secret.value")}
    )

    assert response.status_code in {401, 403, 503}
    assert "jwt.secret.value" not in response.text
    assert PROXY_EMAIL not in response.text
    assert "jwt.secret.value" not in str(dict(response.headers))


async def _users_with_uid(identity_uid: str) -> list[int]:
    """Return the ids of every USR_ user with this identity UID."""
    return await _rows(
        select(UserModel.id).where(UserModel.identity_uid == identity_uid)
    )


async def _user_status(user_id: int) -> str:
    """Read the committed status of one user."""
    return (await _rows(select(UserModel.status).where(UserModel.id == user_id)))[0]


async def _rows(statement: Any) -> list[Any]:
    """Run a select on a fresh engine and return its scalar rows."""
    engine = create_async_engine(os.environ["PF_SVC_USER_DATABASE_URL"])
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            return list(await session.scalars(statement))
    finally:
        await engine.dispose()
