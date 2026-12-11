"""PostgreSQL tests for workspace, invitation, and user repository branches."""

import os
import uuid
from datetime import UTC, datetime
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from user_service import emergency_disable as emergency_module
from user_service.api_types import (
    IntrospectionRequest,
    InvitationAcceptRequest,
    InvitationCreateRequest,
)
from user_service.persistence import (
    IdentityActionOutboxModel,
    SqlAlchemyInvitationRepository,
    SqlAlchemyUserRepository,
    SqlAlchemyWorkspaceRepository,
    UserModel,
    WorkspaceInvitationModel,
    WorkspaceMemberModel,
    WorkspaceModel,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)

MISSING_ID = 2_000_000_000


class Seeder:
    """Create uniquely named rows and remove exactly those rows afterwards."""

    def __init__(self, factory: async_sessionmaker) -> None:
        """Bind the seeder to a session factory."""
        self.factory = factory
        self.user_ids: list[int] = []
        self.workspace_ids: list[int] = []
        self.suffix = uuid.uuid4().hex[:12]

    def email(self, label: str) -> str:
        """Return a unique normalized email for this test."""
        return f"{label}-{self.suffix}@example.com"

    async def user(self, label: str, status: str = "ACTIVE") -> int:
        """Insert a user and return its ID."""
        async with self.factory() as session:
            user = UserModel(
                identity_uid=f"{label}-{self.suffix}",
                email=self.email(label),
                status=status,
            )
            session.add(user)
            await session.commit()
            self.user_ids.append(user.id)
            return user.id

    async def workspace(
        self,
        members: list[tuple[int, bool]],
        status: str = "ACTIVE",
    ) -> int:
        """Insert a workspace with the given (user_id, is_administrator) members."""
        async with self.factory() as session:
            workspace = WorkspaceModel(
                name=f"ws-{self.suffix}",
                status=status,
                created_by=members[0][0],
                archived_at=datetime.now(UTC) if status == "ARCHIVED" else None,
            )
            session.add(workspace)
            await session.flush()
            for user_id, administrator in members:
                session.add(
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=user_id,
                        is_administrator=administrator,
                    )
                )
            await session.commit()
            self.workspace_ids.append(workspace.id)
            return workspace.id

    async def cleanup(self) -> None:
        """Delete every row created through this seeder."""
        async with self.factory() as session:
            await session.execute(
                delete(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.user_id.in_(self.user_ids)
                )
            )
            await session.execute(
                delete(WorkspaceInvitationModel).where(
                    WorkspaceInvitationModel.workspace_id.in_(self.workspace_ids)
                )
            )
            await session.execute(
                delete(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id.in_(self.workspace_ids)
                )
            )
            await session.execute(
                delete(WorkspaceModel).where(WorkspaceModel.id.in_(self.workspace_ids))
            )
            await session.execute(
                delete(UserModel).where(UserModel.id.in_(self.user_ids))
            )
            await session.commit()


@pytest_asyncio.fixture
async def seed() -> AsyncIterator[Seeder]:
    """Provide a seeder bound to the integration database."""
    engine = create_async_engine(os.environ["PF_SVC_USER_DATABASE_URL"])
    seeder = Seeder(async_sessionmaker(engine, expire_on_commit=False))
    try:
        yield seeder
    finally:
        await seeder.cleanup()
        await engine.dispose()


@pytest.mark.asyncio
async def test_unlisted_email_cannot_register(seed: Seeder) -> None:
    """JIT provisioning refuses identities whose email is not allowlisted."""
    async with seed.factory() as session:
        request = IntrospectionRequest(
            identity_uid=f"stranger-{seed.suffix}",
            email=seed.email("stranger"),
            email_verified=True,
        )

        with pytest.raises(PermissionError, match="REGISTRATION_NOT_ALLOWED"):
            await SqlAlchemyUserRepository(session).introspect(request)


@pytest.mark.asyncio
async def test_self_deactivation_propagates_unexpected_errors(
    seed: Seeder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the successor-required invariant is translated to a permission error."""

    async def failing(*_args: Any) -> list[int]:
        raise ValueError("SUCCESSOR_NOT_MEMBER")

    monkeypatch.setattr(emergency_module, "emergency_disable", failing)
    async with seed.factory() as session:
        with pytest.raises(ValueError, match="SUCCESSOR_NOT_MEMBER"):
            await SqlAlchemyUserRepository(session).deactivate_self(1)


@pytest.mark.asyncio
async def test_archive_and_member_listing_enforce_membership(seed: Seeder) -> None:
    """Non-members see no workspace and administrators can list members."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    outsider = await seed.user("outsider")
    workspace_id = await seed.workspace([(admin, True), (member, False)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        with pytest.raises(LookupError, match="WORKSPACE_NOT_FOUND"):
            await repository.archive(outsider, workspace_id)
        with pytest.raises(PermissionError, match="WORKSPACE_ADMIN_REQUIRED"):
            await repository.archive(member, workspace_id)
        with pytest.raises(LookupError, match="WORKSPACE_NOT_FOUND"):
            await repository.members(admin, MISSING_ID)
        with pytest.raises(LookupError, match="WORKSPACE_NOT_FOUND"):
            await repository.members(outsider, workspace_id)
        members = await repository.members(admin, workspace_id)

    assert {(item.user_id, item.is_administrator) for item in members} == {
        (admin, True),
        (member, False),
    }


@pytest.mark.asyncio
async def test_promote_and_demote_preserve_an_administrator(seed: Seeder) -> None:
    """Promotion adds administrators and the last one cannot be demoted."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    workspace_id = await seed.workspace([(admin, True), (member, False)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        with pytest.raises(LookupError, match="MEMBER_NOT_FOUND"):
            await repository.promote(admin, workspace_id, MISSING_ID)
        with pytest.raises(LookupError, match="MEMBER_NOT_FOUND"):
            await repository.demote(admin, workspace_id, MISSING_ID)
        with pytest.raises(PermissionError, match="WORKSPACE_ADMIN_TRANSFER_REQUIRED"):
            await repository.demote(admin, workspace_id, admin)
        await repository.promote(admin, workspace_id, member)
        await repository.demote(admin, workspace_id, member)
        members = await repository.members(admin, workspace_id)

    assert {item.user_id: item.is_administrator for item in members} == {
        admin: True,
        member: False,
    }


@pytest.mark.asyncio
async def test_remove_reports_missing_member_and_removes_plain_member(
    seed: Seeder,
) -> None:
    """Removing an unknown member fails; removing a plain member succeeds."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    workspace_id = await seed.workspace([(admin, True), (member, False)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        with pytest.raises(LookupError, match="MEMBER_NOT_FOUND"):
            await repository.remove(admin, workspace_id, MISSING_ID)
        await repository.remove(admin, workspace_id, member)
        remaining = await repository.members(admin, workspace_id)

    assert [item.user_id for item in remaining] == [admin]


@pytest.mark.asyncio
async def test_sole_member_leaving_archives_the_workspace(seed: Seeder) -> None:
    """The last member leaving archives the workspace instead of orphaning it."""
    admin = await seed.user("admin")
    workspace_id = await seed.workspace([(admin, True)])

    async with seed.factory() as session:
        await SqlAlchemyWorkspaceRepository(session).leave(admin, workspace_id)
    async with seed.factory() as session:
        workspace = await session.get(WorkspaceModel, workspace_id)

    assert workspace is not None
    assert workspace.status == "ARCHIVED"


@pytest.mark.asyncio
async def test_leave_requires_admin_transfer_for_the_only_administrator(
    seed: Seeder,
) -> None:
    """The only administrator cannot leave while other members remain."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    workspace_id = await seed.workspace([(admin, True), (member, False)])

    async with seed.factory() as session:
        with pytest.raises(PermissionError, match="WORKSPACE_ADMIN_TRANSFER_REQUIRED"):
            await SqlAlchemyWorkspaceRepository(session).leave(admin, workspace_id)


@pytest.mark.asyncio
async def test_administrator_leaves_when_another_administrator_remains(
    seed: Seeder,
) -> None:
    """An administrator can leave once another administrator exists."""
    first = await seed.user("first")
    second = await seed.user("second")
    workspace_id = await seed.workspace([(first, True), (second, True)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        await repository.leave(first, workspace_id)
        remaining = await repository.members(second, workspace_id)

    assert [item.user_id for item in remaining] == [second]


@pytest.mark.asyncio
async def test_plain_member_can_leave_but_an_outsider_cannot(seed: Seeder) -> None:
    """Any active member may leave; non-members see the workspace as not found."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    outsider = await seed.user("outsider")
    workspace_id = await seed.workspace([(admin, True), (member, False)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        with pytest.raises(LookupError, match="WORKSPACE_NOT_FOUND"):
            await repository.leave(outsider, workspace_id)
        await repository.leave(member, workspace_id)
        remaining = await repository.members(admin, workspace_id)

    assert [item.user_id for item in remaining] == [admin]


@pytest.mark.asyncio
async def test_invitation_creation_requires_active_administered_workspace(
    seed: Seeder,
) -> None:
    """Only administrators of active workspaces can create invitations."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    active_id = await seed.workspace([(admin, True), (member, False)])
    archived_id = await seed.workspace([(admin, True)], status="ARCHIVED")
    request = InvitationCreateRequest(email=seed.email("guest"))

    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        with pytest.raises(LookupError, match="WORKSPACE_NOT_FOUND"):
            await repository.create(member, active_id, request)
        with pytest.raises(LookupError, match="WORKSPACE_NOT_FOUND"):
            await repository.create(admin, archived_id, request)


@pytest.mark.asyncio
async def test_invitation_acceptance_rejects_unverified_mismatched_or_archived(
    seed: Seeder,
) -> None:
    """Acceptance requires a verified, matching, active invitee and workspace."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    other = await seed.user("other")
    workspace_id = await seed.workspace([(admin, True)])

    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        invitation = await repository.create(
            admin, workspace_id, InvitationCreateRequest(email=seed.email("guest"))
        )
        accept = InvitationAcceptRequest(
            token=invitation.token, email=seed.email("guest"), email_verified=True
        )

        with pytest.raises(PermissionError, match="EMAIL_NOT_VERIFIED"):
            await repository.accept(
                guest, accept.model_copy(update={"email_verified": False})
            )
        with pytest.raises(LookupError, match="INVITATION_NOT_FOUND"):
            await repository.accept(other, accept)

        await session.execute(
            update(WorkspaceModel)
            .where(WorkspaceModel.id == workspace_id)
            .values(status="ARCHIVED", archived_at=func.now())
        )
        await session.commit()
        with pytest.raises(LookupError, match="INVITATION_NOT_FOUND"):
            await repository.accept(guest, accept)
