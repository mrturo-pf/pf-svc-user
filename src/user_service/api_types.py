"""HTTP contract schemas for pf-svc-user."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class HealthResponse(BaseModel):
    """Public liveness response."""

    status: str = "ok"
    service: str = "pf-svc-user"
    uptime_seconds: float


class IntrospectionRequest(BaseModel):
    """Trusted identity claims received from the gateway proxy."""

    model_config = ConfigDict(extra="forbid")

    identity_uid: str = Field(min_length=1, max_length=128)
    email: str = Field(min_length=1, max_length=320)
    email_verified: bool


class IntrospectionResponse(BaseModel):
    """Local user status returned to the gateway proxy."""

    identity_uid: str
    user_id: int | None
    status: str
    provisioned: bool


class SelfDeactivationRequest(BaseModel):
    """Explicit confirmation required for self-deactivation."""

    model_config = ConfigDict(extra="forbid")

    confirm: Literal[True]


class WorkspaceCreateRequest(BaseModel):
    """Workspace creation payload."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)


class WorkspaceResponse(BaseModel):
    """Workspace visible to an authorized member."""

    id: int
    name: str
    status: str
    is_administrator: bool


class InvitationCreateRequest(BaseModel):
    """Workspace invitation payload."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=320)


class InvitationCreateResponse(BaseModel):
    """Created invitation returned once with its opaque acceptance token."""

    id: int
    workspace_id: int
    normalized_email: str
    expires_at: datetime
    token: str


class InvitationAcceptResponse(BaseModel):
    """Invitation acceptance result."""

    workspace_id: int


class MemberResponse(BaseModel):
    """Workspace member visible to an authorized administrator."""

    user_id: int
    is_administrator: bool


class InvitationAcceptRequest(BaseModel):
    """Verified identity claims used to accept an invitation."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=32, max_length=256)
    email: str = Field(min_length=1, max_length=320)
    email_verified: bool
