"""HTTP adapters for the PF user service."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from google.auth.exceptions import TransportError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token

from user_service.api_types import (
    HealthResponse,
    InvitationAcceptRequest,
    InvitationAcceptResponse,
    InvitationCreateRequest,
    InvitationCreateResponse,
    IntrospectionRequest,
    MemberResponse,
    IntrospectionResponse,
    SelfDeactivationRequest,
    WorkspaceCreateRequest,
    WorkspaceResponse,
)
from user_service.database import (
    invitation_repository_dependency,
    repository_dependency,
    workspace_repository_dependency,
)
from user_service.persistence import (
    InvitationRepository,
    UserRepository,
    WorkspaceRepository,
)


@dataclass(frozen=True)
class UserRecord:
    """Temporary in-memory record for local contract tests."""

    user_id: int
    identity_uid: str
    status: str = "ACTIVE"


class InMemoryUserRepository:
    """Small repository used only by explicit local contract-test overrides."""

    def __init__(self, allowlisted_emails: set[str] | None = None) -> None:
        """Initialize an empty test repository and explicit registration allowlist."""
        self._records: dict[str, UserRecord] = {}
        self._allowlisted_emails = {
            email.strip().lower() for email in (allowlisted_emails or set())
        }

    async def introspect(self, request: IntrospectionRequest) -> IntrospectionResponse:
        """Return an existing record or provision an allowlisted identity."""
        record = self._records.get(request.identity_uid)
        if record is None:
            if request.email.strip().lower() not in self._allowlisted_emails:
                raise PermissionError("REGISTRATION_NOT_ALLOWED")
            record = UserRecord(
                user_id=len(self._records) + 1,
                identity_uid=request.identity_uid,
            )
            self._records[request.identity_uid] = record
        return IntrospectionResponse(
            identity_uid=record.identity_uid,
            user_id=record.user_id,
            status=record.status,
            provisioned=record.status == "ACTIVE",
        )

    async def deactivate_self(self, user_id: int) -> None:
        """Disable one local test identity without reactivation."""
        for identity_uid, record in self._records.items():
            if record.user_id == user_id:
                self._records[identity_uid] = UserRecord(
                    user_id=record.user_id,
                    identity_uid=record.identity_uid,
                    status="DISABLED",
                )
                return
        raise LookupError("USER_NOT_FOUND")


# Public values (they already appear in the proxy workflows). Code constants: changing
# the proxy service account or this service URL requires a code change.
PROXY_SERVICE_ACCOUNT_EMAIL = (
    "pf-svc-gateway-proxy@coreassistant-474022.iam.gserviceaccount.com"
)
PROXY_TOKEN_AUDIENCE = "https://pf-svc-user-yqd4p7fzaa-uc.a.run.app"
PROXY_TOKEN_HEADER = "X-PF-Proxy-Token"
PROXY_CLOCK_SKEW_SECONDS = 10
PROXY_CERT_FETCH_TIMEOUT_SECONDS = 5

logger = logging.getLogger(__name__)


class _BoundedGoogleAuthRequest(GoogleAuthRequest):
    """Certificate-fetch transport with a short default timeout (google-auth: 120 s)."""

    def __call__(  # type: ignore[no-untyped-def]
        self, url, method="GET", body=None, headers=None, timeout=None, **kwargs
    ):
        """Delegate to google-auth, bounding the call unless a timeout is given."""
        return super().__call__(
            url,
            method,
            body,
            headers,
            PROXY_CERT_FETCH_TIMEOUT_SECONDS if timeout is None else timeout,
            **kwargs,
        )


app = FastAPI(title="pf-svc-user", version="0.1.0")


def _reject(status_code: int, detail: str) -> JSONResponse:
    """Build a stable error body without echoing any request value."""
    return JSONResponse(status_code=status_code, content={"detail": detail})


@app.middleware("http")
async def require_proxy_caller(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Allow only the verified proxy identity, before validation or any session."""
    if request.method == "GET" and request.url.path == "/health":
        return await call_next(request)
    configured = (PROXY_SERVICE_ACCOUNT_EMAIL, PROXY_TOKEN_AUDIENCE)
    if not all(isinstance(value, str) and value for value in configured):
        return _reject(503, "PROXY_IDENTITY_NOT_CONFIGURED")
    scheme, _, token = request.headers.get(PROXY_TOKEN_HEADER, "").partition(" ")
    if scheme != "Bearer" or not token.strip():
        return _reject(401, "PROXY_AUTH_REQUIRED")
    try:
        claims = await asyncio.to_thread(
            id_token.verify_oauth2_token,
            token.strip(),
            _BoundedGoogleAuthRequest(),
            audience=PROXY_TOKEN_AUDIENCE,
            clock_skew_in_seconds=PROXY_CLOCK_SKEW_SECONDS,
        )
    except TransportError:
        return _reject(503, "PROXY_AUTH_UNAVAILABLE")
    except ValueError:  # google-auth signals an invalid token with ValueError
        return _reject(401, "PROXY_AUTH_INVALID")
    except Exception as error:  # noqa: BLE001 - a verifier bug still fails closed
        logger.warning(
            "proxy token verifier failed reason=PROXY_VERIFIER_ERROR error_class=%s",
            type(error).__name__,
        )
        return _reject(401, "PROXY_AUTH_INVALID")
    email = claims.get("email") if isinstance(claims, dict) else None
    if (
        not isinstance(claims, dict)
        or claims.get("email_verified") is not True
        or not isinstance(email, str)
        or not email
    ):
        return _reject(401, "PROXY_AUTH_INVALID")
    if email.lower() != PROXY_SERVICE_ACCOUNT_EMAIL.lower():
        return _reject(403, "CALLER_NOT_PERMITTED")
    return await call_next(request)


# Captured once, at process start (module import time), to compute uptime.
_START_TIME = time.monotonic()


@app.get("/health", response_model=HealthResponse, status_code=status.HTTP_200_OK)
def health() -> HealthResponse:
    """Expose liveness without revealing dependency health."""
    return HealthResponse(uptime_seconds=round(time.monotonic() - _START_TIME, 3))


@app.post(
    "/internal/v1/identity/introspect",
    response_model=IntrospectionResponse,
    status_code=status.HTTP_200_OK,
)
async def introspect(
    request: IntrospectionRequest,
    user_repository: Annotated[
        UserRepository,
        Depends(repository_dependency),
    ],
) -> IntrospectionResponse:
    """JIT-provision and return local status for verified identity claims."""
    if not request.email_verified:
        raise HTTPException(status_code=403, detail="EMAIL_NOT_VERIFIED")
    try:
        return await user_repository.introspect(request)
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


@app.post("/me/deactivate", status_code=204)
async def deactivate_self(
    request: SelfDeactivationRequest,
    user_repository: Annotated[
        UserRepository,
        Depends(repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
    auth_time: int | None = Header(default=None, alias="X-PF-Auth-Time"),
) -> None:
    """Disable the caller after recent authentication and explicit confirmation."""
    _ = request
    current_user_id = _user_id_header(user_id)
    now = int(datetime.now(UTC).timestamp())
    if auth_time is None or auth_time < now - 300 or auth_time > now + 60:
        raise HTTPException(status_code=401, detail="AUTH_TIME_TOO_OLD")
    with _domain_errors(409):
        await user_repository.deactivate_self(current_user_id)


@contextmanager
def _domain_errors(permission_status: int) -> Iterator[None]:
    """Map repository domain errors to stable HTTP errors."""
    try:
        yield
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=permission_status, detail=str(error)) from error


def _user_id_header(user_id: int | None) -> int:
    """Read the trusted user context forwarded by the private proxy."""
    if user_id is None or user_id < 1:
        raise HTTPException(status_code=401, detail="USER_CONTEXT_REQUIRED")
    return user_id


@app.post("/workspaces", response_model=WorkspaceResponse, status_code=201)
async def create_workspace(
    request: WorkspaceCreateRequest,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> WorkspaceResponse:
    """Create a workspace with the caller as its first administrator."""
    return await workspace_repository.create(_user_id_header(user_id), request)


@app.get("/workspaces", response_model=list[WorkspaceResponse])
async def list_workspaces(
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> list[WorkspaceResponse]:
    """List active workspaces where the caller is an active member."""
    return await workspace_repository.list_for_user(_user_id_header(user_id))


@app.get("/workspaces/{workspace_id}", response_model=WorkspaceResponse)
async def get_workspace(
    workspace_id: int,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> WorkspaceResponse:
    """Return a workspace visible to the caller."""
    try:
        return await workspace_repository.get(_user_id_header(user_id), workspace_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.patch("/workspaces/{workspace_id}/archive", response_model=WorkspaceResponse)
async def archive_workspace(
    workspace_id: int,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> WorkspaceResponse:
    """Archive a workspace when the caller is an administrator."""
    with _domain_errors(403):
        return await workspace_repository.archive(
            _user_id_header(user_id), workspace_id
        )


@app.get("/workspaces/{workspace_id}/members", response_model=list[MemberResponse])
async def list_members(
    workspace_id: int,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> list[MemberResponse]:
    """List members for an administrator."""
    with _domain_errors(403):
        return await workspace_repository.members(
            _user_id_header(user_id), workspace_id
        )


@app.post(
    "/workspaces/{workspace_id}/members/{target_user_id}/promote", status_code=204
)
async def promote_member(
    workspace_id: int,
    target_user_id: int,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> None:
    """Promote a member to administrator."""
    with _domain_errors(403):
        await workspace_repository.promote(
            _user_id_header(user_id), workspace_id, target_user_id
        )


@app.post("/workspaces/{workspace_id}/members/{target_user_id}/demote", status_code=204)
async def demote_member(
    workspace_id: int,
    target_user_id: int,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> None:
    """Demote an administrator without removing the last administrator."""
    with _domain_errors(409):
        await workspace_repository.demote(
            _user_id_header(user_id), workspace_id, target_user_id
        )


@app.delete("/workspaces/{workspace_id}/members/{target_user_id}", status_code=204)
async def remove_member(
    workspace_id: int,
    target_user_id: int,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> None:
    """Remove a member without violating workspace invariants."""
    with _domain_errors(409):
        await workspace_repository.remove(
            _user_id_header(user_id), workspace_id, target_user_id
        )


@app.post("/workspaces/{workspace_id}/members/leave", status_code=204)
async def leave_workspace(
    workspace_id: int,
    workspace_repository: Annotated[
        WorkspaceRepository,
        Depends(workspace_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> None:
    """Leave a workspace while preserving membership invariants."""
    with _domain_errors(409):
        await workspace_repository.leave(_user_id_header(user_id), workspace_id)


@app.post(
    "/workspaces/{workspace_id}/invitations",
    response_model=InvitationCreateResponse,
    status_code=201,
)
async def create_invitation(
    workspace_id: int,
    request: InvitationCreateRequest,
    invitation_repository: Annotated[
        InvitationRepository,
        Depends(invitation_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> InvitationCreateResponse:
    """Create an invitation for an administrator-owned active workspace."""
    try:
        return await invitation_repository.create(
            _user_id_header(user_id), workspace_id, request
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post(
    "/invitations/accept",
    response_model=InvitationAcceptResponse,
    status_code=200,
)
async def accept_invitation(
    request: InvitationAcceptRequest,
    invitation_repository: Annotated[
        InvitationRepository,
        Depends(invitation_repository_dependency),
    ],
    user_id: int | None = Header(default=None, alias="X-PF-User-ID"),
) -> InvitationAcceptResponse:
    """Accept an invitation using a verified identity with the matching email."""
    with _domain_errors(403):
        workspace_id = await invitation_repository.accept(
            _user_id_header(user_id), request
        )
    return InvitationAcceptResponse(workspace_id=workspace_id)
