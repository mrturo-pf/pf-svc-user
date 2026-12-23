"""PostgreSQL tests for workspace, invitation, and user repository branches."""

import os
from typing import Any

import pytest
from sqlalchemy import func, update

from support import Seeder
from user_service import emergency_disable as emergency_module
from user_service.api_types import (
    IntrospectionRequest,
    InvitationAcceptRequest,
    InvitationCreateRequest,
)
from user_service.persistence import (
    SqlAlchemyInvitationRepository,
    SqlAlchemyUserRepository,
    SqlAlchemyWorkspaceRepository,
    WorkspaceModel,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)

MISSING_ID = 2_000_000_000


async def seed_members_and_outsider(seed: Seeder) -> tuple[int, int, int, int]:
    """Seed an administrator, a plain member, an outsider and their workspace."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    outsider = await seed.user("outsider")
    workspace_id = await seed.workspace([(admin, True), (member, False)])
    return admin, member, outsider, workspace_id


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
    admin, member, outsider, workspace_id = await seed_members_and_outsider(seed)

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
    admin, member, outsider, workspace_id = await seed_members_and_outsider(seed)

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
