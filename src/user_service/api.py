"""HTTP adapters for the PF user service."""

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, status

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


app = FastAPI(title="pf-svc-user", version="0.1.0")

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
    try:
        await user_repository.deactivate_self(current_user_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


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
    try:
        return await workspace_repository.archive(
            _user_id_header(user_id), workspace_id
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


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
    try:
        return await workspace_repository.members(
            _user_id_header(user_id), workspace_id
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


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
    try:
        await workspace_repository.promote(
            _user_id_header(user_id), workspace_id, target_user_id
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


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
    try:
        await workspace_repository.demote(
            _user_id_header(user_id), workspace_id, target_user_id
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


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
    try:
        await workspace_repository.remove(
            _user_id_header(user_id), workspace_id, target_user_id
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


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
    try:
        await workspace_repository.leave(_user_id_header(user_id), workspace_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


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
    try:
        workspace_id = await invitation_repository.accept(
            _user_id_header(user_id), request
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    return InvitationAcceptResponse(workspace_id=workspace_id)
