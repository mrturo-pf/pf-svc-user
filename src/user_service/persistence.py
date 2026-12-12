"""Persistence adapters for local PF user identity records."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import secrets
from typing import Protocol

from sqlalchemy import BigInteger, DateTime, String, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from user_service.api_types import (
    IntrospectionRequest,
    IntrospectionResponse,
    InvitationAcceptRequest,
    InvitationCreateRequest,
    InvitationCreateResponse,
    MemberResponse,
    WorkspaceCreateRequest,
    WorkspaceResponse,
)


class Base(DeclarativeBase):
    """Base for service-owned ORM models."""


class IdentityActionOutboxModel(Base):
    """ORM mapping for idempotent Identity Platform actions."""

    __tablename__ = "USR_IDENTITY_ACTION_OUTBOX"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(
        String(160), unique=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    processed_at: Mapped[object | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)


class UserModel(Base):
    """ORM mapping for the pf-db-owned ``USR_USER`` table."""

    __tablename__ = "USR_USER"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    identity_uid: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")


class RegistrationAllowlistModel(Base):
    """ORM mapping for the closed registration allowlist."""

    __tablename__ = "USR_REGISTRATION_ALLOWLIST"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    normalized_email: Mapped[str] = mapped_column(String(320), nullable=False)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)


class UserRepository(Protocol):
    """Port for identity lookup, provisioning, and lifecycle operations."""

    async def introspect(self, request: IntrospectionRequest) -> IntrospectionResponse:
        """Return or provision a local user identity."""
        ...

    async def deactivate_self(self, user_id: int) -> None:
        """Disable the caller and enqueue external identity actions."""
        ...


class WorkspaceRepository(Protocol):
    """Port for authorized workspace operations."""

    async def create(
        self, user_id: int, request: WorkspaceCreateRequest
    ) -> WorkspaceResponse:
        """Create a workspace and its first administrator atomically."""
        ...

    async def list_for_user(self, user_id: int) -> list[WorkspaceResponse]:
        """List active memberships for a user."""
        ...

    async def get(self, user_id: int, workspace_id: int) -> WorkspaceResponse:
        """Return a workspace visible to a user."""
        ...

    async def archive(self, user_id: int, workspace_id: int) -> WorkspaceResponse:
        """Archive a workspace when the user is an administrator."""
        ...

    async def members(self, user_id: int, workspace_id: int) -> list[MemberResponse]:
        """List members for an administrator."""
        ...

    async def promote(
        self, user_id: int, workspace_id: int, target_user_id: int
    ) -> None:
        """Promote an active member to administrator."""
        ...

    async def demote(
        self, user_id: int, workspace_id: int, target_user_id: int
    ) -> None:
        """Demote an administrator while preserving one administrator."""
        ...

    async def remove(
        self, user_id: int, workspace_id: int, target_user_id: int
    ) -> None:
        """Remove a member without violating workspace invariants."""
        ...

    async def leave(self, user_id: int, workspace_id: int) -> None:
        """Leave a workspace while preserving its invariants."""
        ...


@dataclass
class InvitationRepository(Protocol):
    """Port for workspace invitation operations."""

    async def create(
        self, user_id: int, workspace_id: int, request: InvitationCreateRequest
    ) -> InvitationCreateResponse:
        """Create an invitation for a normalized email."""
        ...

    async def accept(self, user_id: int, request: InvitationAcceptRequest) -> int:
        """Accept an invitation for the verified matching identity."""
        ...


@dataclass
class SqlAlchemyUserRepository:
    """PostgreSQL adapter for ``USR_USER`` JIT provisioning."""

    session: AsyncSession

    async def introspect(self, request: IntrospectionRequest) -> IntrospectionResponse:
        """Return an existing user or provision an allowlisted identity."""
        normalized_email = request.email.strip().lower()
        result = await self.session.execute(
            select(UserModel).where(UserModel.identity_uid == request.identity_uid)
        )
        user = result.scalar_one_or_none()
        if user is None:
            allowlist_result = await self.session.execute(
                select(RegistrationAllowlistModel.id).where(
                    RegistrationAllowlistModel.normalized_email == normalized_email,
                    RegistrationAllowlistModel.is_active.is_(True),
                )
            )
            if allowlist_result.scalar_one_or_none() is None:
                raise PermissionError("REGISTRATION_NOT_ALLOWED")
            statement = (
                insert(UserModel)
                .values(identity_uid=request.identity_uid, email=normalized_email)
                .on_conflict_do_nothing(index_elements=[UserModel.identity_uid])
            )
            await self.session.execute(statement)
            await self.session.commit()
            result = await self.session.execute(
                select(UserModel).where(UserModel.identity_uid == request.identity_uid)
            )
            user = result.scalar_one()
        return IntrospectionResponse(
            identity_uid=user.identity_uid,
            user_id=user.id,
            status=user.status,
            provisioned=user.status == "ACTIVE",
        )

    async def deactivate_self(self, user_id: int) -> None:
        """Disable a user after preserving workspace membership invariants."""
        from user_service.emergency_disable import emergency_disable

        try:
            await emergency_disable(self.session, user_id, {})
        except ValueError as error:
            await self.session.rollback()
            if str(error) == "SUCCESSOR_REQUIRED":
                raise PermissionError("WORKSPACE_ADMIN_TRANSFER_REQUIRED") from error
            raise


class WorkspaceModel(Base):
    """ORM mapping for the ``USR_WORKSPACE`` table."""

    __tablename__ = "USR_WORKSPACE"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    archived_at: Mapped[object | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class WorkspaceMemberModel(Base):
    """ORM mapping for the ``USR_WORKSPACE_MEMBER`` table."""

    __tablename__ = "USR_WORKSPACE_MEMBER"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_administrator: Mapped[bool] = mapped_column(nullable=False, default=False)
    left_at: Mapped[object | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


@dataclass
class SqlAlchemyWorkspaceRepository:
    """PostgreSQL adapter for authorized workspace operations."""

    session: AsyncSession

    async def create(
        self, user_id: int, request: WorkspaceCreateRequest
    ) -> WorkspaceResponse:
        """Create an active workspace and its first administrator atomically."""
        workspace_result = await self.session.execute(
            insert(WorkspaceModel)
            .values(name=request.name.strip(), status="ACTIVE", created_by=user_id)
            .returning(WorkspaceModel)
        )
        workspace = workspace_result.scalar_one()
        await self.session.execute(
            insert(WorkspaceMemberModel).values(
                workspace_id=workspace.id,
                user_id=user_id,
                is_administrator=True,
            )
        )
        await self.session.commit()
        return WorkspaceResponse(
            id=workspace.id,
            name=workspace.name,
            status=workspace.status,
            is_administrator=True,
        )

    async def list_for_user(self, user_id: int) -> list[WorkspaceResponse]:
        """List active workspaces for active memberships."""
        result = await self.session.execute(
            select(WorkspaceModel, WorkspaceMemberModel.is_administrator)
            .join(
                WorkspaceMemberModel,
                WorkspaceMemberModel.workspace_id == WorkspaceModel.id,
            )
            .where(
                WorkspaceMemberModel.user_id == user_id,
                WorkspaceMemberModel.left_at.is_(None),
                WorkspaceModel.status == "ACTIVE",
            )
            .order_by(WorkspaceModel.id)
        )
        return [
            WorkspaceResponse(
                id=workspace.id,
                name=workspace.name,
                status=workspace.status,
                is_administrator=is_administrator,
            )
            for workspace, is_administrator in result.all()
        ]

    async def get(self, user_id: int, workspace_id: int) -> WorkspaceResponse:
        """Return an active workspace visible to an active member."""
        result = await self.session.execute(
            select(WorkspaceModel, WorkspaceMemberModel.is_administrator)
            .join(
                WorkspaceMemberModel,
                WorkspaceMemberModel.workspace_id == WorkspaceModel.id,
            )
            .where(
                WorkspaceModel.id == workspace_id,
                WorkspaceMemberModel.user_id == user_id,
                WorkspaceMemberModel.left_at.is_(None),
            )
        )
        row = result.one_or_none()
        if row is None:
            raise LookupError("WORKSPACE_NOT_FOUND")
        workspace, is_administrator = row
        return WorkspaceResponse(
            id=workspace.id,
            name=workspace.name,
            status=workspace.status,
            is_administrator=is_administrator,
        )

    async def archive(self, user_id: int, workspace_id: int) -> WorkspaceResponse:
        """Archive an active workspace only for an administrator."""
        result = await self.session.execute(
            select(WorkspaceMemberModel.is_administrator).where(
                WorkspaceMemberModel.workspace_id == workspace_id,
                WorkspaceMemberModel.user_id == user_id,
                WorkspaceMemberModel.left_at.is_(None),
            )
        )
        is_administrator = result.scalar_one_or_none()
        if is_administrator is None:
            raise LookupError("WORKSPACE_NOT_FOUND")
        if not is_administrator:
            raise PermissionError("WORKSPACE_ADMIN_REQUIRED")
        archived = await self.session.execute(
            update(WorkspaceModel)
            .where(WorkspaceModel.id == workspace_id, WorkspaceModel.status == "ACTIVE")
            .values(status="ARCHIVED", archived_at=func.now())
        )
        if archived.rowcount:  # type: ignore[attr-defined]
            await self.session.execute(
                update(WorkspaceInvitationModel)
                .where(
                    WorkspaceInvitationModel.workspace_id == workspace_id,
                    WorkspaceInvitationModel.status == "PENDING",
                )
                .values(status="REVOKED")
            )
        await self.session.commit()
        return await self.get(user_id, workspace_id)

    async def _active_members(
        self, user_id: int, workspace_id: int
    ) -> list[WorkspaceMemberModel]:
        """Lock and return active members after verifying the caller belongs."""
        workspace = await self.session.scalar(
            select(WorkspaceModel)
            .where(WorkspaceModel.id == workspace_id, WorkspaceModel.status == "ACTIVE")
            .with_for_update()
        )
        if workspace is None:
            raise LookupError("WORKSPACE_NOT_FOUND")
        result = await self.session.execute(
            select(WorkspaceMemberModel)
            .where(
                WorkspaceMemberModel.workspace_id == workspace_id,
                WorkspaceMemberModel.left_at.is_(None),
            )
            .with_for_update()
        )
        members = list(result.scalars())
        if not any(member.user_id == user_id for member in members):
            raise LookupError("WORKSPACE_NOT_FOUND")
        return members

    async def _locked_members(
        self, user_id: int, workspace_id: int
    ) -> list[WorkspaceMemberModel]:
        """Lock and return active members after verifying caller administration."""
        members = await self._active_members(user_id, workspace_id)
        caller = next(member for member in members if member.user_id == user_id)
        if not caller.is_administrator:
            raise PermissionError("WORKSPACE_ADMIN_REQUIRED")
        return members

    async def members(self, user_id: int, workspace_id: int) -> list[MemberResponse]:
        """List active members for an administrator."""
        members = await self._locked_members(user_id, workspace_id)
        await self.session.commit()
        return [
            MemberResponse(
                user_id=member.user_id, is_administrator=member.is_administrator
            )
            for member in members
        ]

    async def promote(
        self, user_id: int, workspace_id: int, target_user_id: int
    ) -> None:
        """Promote an active member to administrator."""
        members = await self._locked_members(user_id, workspace_id)
        target = next(
            (member for member in members if member.user_id == target_user_id), None
        )
        if target is None:
            raise LookupError("MEMBER_NOT_FOUND")
        target.is_administrator = True
        await self.session.commit()

    async def demote(
        self, user_id: int, workspace_id: int, target_user_id: int
    ) -> None:
        """Demote an administrator without removing the last administrator."""
        members = await self._locked_members(user_id, workspace_id)
        target = next(
            (member for member in members if member.user_id == target_user_id), None
        )
        if target is None:
            raise LookupError("MEMBER_NOT_FOUND")
        if (
            target.is_administrator
            and sum(member.is_administrator for member in members) == 1
        ):
            raise PermissionError("WORKSPACE_ADMIN_TRANSFER_REQUIRED")
        target.is_administrator = False
        await self.session.commit()

    async def remove(
        self, user_id: int, workspace_id: int, target_user_id: int
    ) -> None:
        """Remove a member without violating member or administrator invariants."""
        members = await self._locked_members(user_id, workspace_id)
        target = next(
            (member for member in members if member.user_id == target_user_id), None
        )
        if target is None:
            raise LookupError("MEMBER_NOT_FOUND")
        if len(members) == 1:
            raise PermissionError("WORKSPACE_LAST_MEMBER")
        if (
            target.is_administrator
            and sum(member.is_administrator for member in members) == 1
        ):
            raise PermissionError("WORKSPACE_ADMIN_TRANSFER_REQUIRED")
        target.is_administrator = False
        target.left_at = datetime.now(UTC)
        await self.session.commit()

    async def leave(self, user_id: int, workspace_id: int) -> None:
        """Leave a workspace as any active member; the sole member archives it."""
        members = await self._active_members(user_id, workspace_id)
        # _active_members guarantees the caller is an active member.
        target = next(member for member in members if member.user_id == user_id)
        if len(members) == 1:
            await self.session.execute(
                update(WorkspaceModel)
                .where(WorkspaceModel.id == workspace_id)
                .values(status="ARCHIVED", archived_at=func.now())
            )
        elif (
            target.is_administrator
            and sum(member.is_administrator for member in members) == 1
        ):
            raise PermissionError("WORKSPACE_ADMIN_TRANSFER_REQUIRED")
        else:
            target.is_administrator = False
            target.left_at = datetime.now(UTC)
        await self.session.commit()


class WorkspaceInvitationModel(Base):
    """ORM mapping for the ``USR_WORKSPACE_INVITATION`` table."""

    __tablename__ = "USR_WORKSPACE_INVITATION"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    workspace_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    invited_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    normalized_email: Mapped[str] = mapped_column(String(320), nullable=False)
    token_digest: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    accepted_at: Mapped[object | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


@dataclass
class SqlAlchemyInvitationRepository:
    """PostgreSQL adapter for normalized-email invitations."""

    session: AsyncSession

    async def create(
        self, user_id: int, workspace_id: int, request: InvitationCreateRequest
    ) -> InvitationCreateResponse:
        """Create a seven-day invitation for an administrator-owned workspace."""
        admin = await self.session.scalar(
            select(WorkspaceMemberModel.is_administrator).where(
                WorkspaceMemberModel.workspace_id == workspace_id,
                WorkspaceMemberModel.user_id == user_id,
                WorkspaceMemberModel.left_at.is_(None),
                WorkspaceMemberModel.is_administrator.is_(True),
            )
        )
        if admin is not True:
            raise LookupError("WORKSPACE_NOT_FOUND")
        # FOR NO KEY UPDATE serializes concurrent creates (and archival) per
        # workspace without blocking membership inserts, so the partial unique
        # index on PENDING invitations is never hit by two repository writers.
        workspace_status = await self.session.scalar(
            select(WorkspaceModel.status)
            .where(WorkspaceModel.id == workspace_id)
            .with_for_update(key_share=True)
        )
        if workspace_status != "ACTIVE":
            raise LookupError("WORKSPACE_NOT_FOUND")

        token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        expires_at = now + timedelta(days=7)
        normalized_email = request.email.strip().lower()
        same_target = (
            WorkspaceInvitationModel.workspace_id == workspace_id,
            WorkspaceInvitationModel.normalized_email == normalized_email,
            WorkspaceInvitationModel.status == "PENDING",
        )
        await self.session.execute(
            update(WorkspaceInvitationModel)
            .where(*same_target, WorkspaceInvitationModel.expires_at <= now)
            .values(status="EXPIRED")
        )
        # Supersede a still-valid pending invitation: its token becomes dead.
        await self.session.execute(
            update(WorkspaceInvitationModel)
            .where(*same_target)
            .values(status="REVOKED")
        )
        invitation = WorkspaceInvitationModel(
            workspace_id=workspace_id,
            invited_by=user_id,
            normalized_email=normalized_email,
            token_digest=hashlib.sha256(token.encode()).hexdigest(),
            status="PENDING",
            expires_at=expires_at,
        )
        self.session.add(invitation)
        await self.session.commit()
        return InvitationCreateResponse(
            id=invitation.id,
            workspace_id=workspace_id,
            normalized_email=invitation.normalized_email,
            expires_at=expires_at,
            token=token,
        )

    async def accept(self, user_id: int, request: InvitationAcceptRequest) -> int:
        """Accept a pending, unexpired invitation with an exact verified email."""
        if not request.email_verified:
            raise PermissionError("EMAIL_NOT_VERIFIED")
        token_digest = hashlib.sha256(request.token.encode()).hexdigest()
        invitation = await self.session.scalar(
            select(WorkspaceInvitationModel)
            .where(
                WorkspaceInvitationModel.token_digest == token_digest,
                WorkspaceInvitationModel.status == "PENDING",
            )
            .with_for_update()
        )
        if invitation is None:
            raise LookupError("INVITATION_NOT_FOUND")
        if invitation.expires_at <= datetime.now(UTC):
            invitation.status = "EXPIRED"
            await self.session.commit()
            raise LookupError("INVITATION_NOT_FOUND")
        normalized_email = request.email.strip().lower()
        if normalized_email != invitation.normalized_email:
            raise LookupError("INVITATION_NOT_FOUND")
        user = await self.session.scalar(
            select(UserModel).where(
                UserModel.id == user_id,
                UserModel.email == normalized_email,
                UserModel.status == "ACTIVE",
            )
        )
        if user is None:
            raise LookupError("INVITATION_NOT_FOUND")
        workspace_status = await self.session.scalar(
            select(WorkspaceModel.status).where(
                WorkspaceModel.id == invitation.workspace_id
            )
        )
        if workspace_status != "ACTIVE":
            raise LookupError("INVITATION_NOT_FOUND")
        await self.session.execute(
            insert(WorkspaceMemberModel)
            .values(
                workspace_id=invitation.workspace_id,
                user_id=user_id,
                is_administrator=False,
            )
            .on_conflict_do_nothing()
        )
        invitation.status = "ACCEPTED"
        invitation.accepted_at = datetime.now(UTC)
        await self.session.commit()
        return invitation.workspace_id
