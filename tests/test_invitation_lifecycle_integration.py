"""PostgreSQL tests for invitation expiry, revocation, and single use."""

import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from support import Seeder
from user_service.api_types import InvitationAcceptRequest, InvitationCreateRequest
from user_service.persistence import (
    SqlAlchemyInvitationRepository,
    SqlAlchemyWorkspaceRepository,
    WorkspaceInvitationModel,
    WorkspaceMemberModel,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)


def accept_request(seed: Seeder, token: str, label: str) -> InvitationAcceptRequest:
    """Build a verified acceptance request for a seeded user."""
    return InvitationAcceptRequest(
        token=token, email=seed.email(label), email_verified=True
    )


async def invitation_row(seed: Seeder, invitation_id: int) -> WorkspaceInvitationModel:
    """Load the committed invitation row."""
    async with seed.factory() as session:
        row = await session.get(WorkspaceInvitationModel, invitation_id)
    assert row is not None
    return row


async def expire(seed: Seeder, invitation_id: int) -> None:
    """Move an invitation expiry into the past without waiting seven days."""
    async with seed.factory() as session:
        await session.execute(
            update(WorkspaceInvitationModel)
            .where(WorkspaceInvitationModel.id == invitation_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()


async def active_members(seed: Seeder, workspace_id: int) -> set[int]:
    """Return the active member IDs of a workspace."""
    async with seed.factory() as session:
        return set(
            await session.scalars(
                select(WorkspaceMemberModel.user_id).where(
                    WorkspaceMemberModel.workspace_id == workspace_id,
                    WorkspaceMemberModel.left_at.is_(None),
                )
            )
        )


@pytest.mark.asyncio
async def test_invitation_expires_after_seven_days_and_is_accepted_before(
    seed: Seeder,
) -> None:
    """The stored and returned expiry is seven days out and still redeemable."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])

    async with seed.factory() as session:
        invitation = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, InvitationCreateRequest(email=seed.email("guest"))
        )
    remaining = invitation.expires_at - datetime.now(UTC)
    assert timedelta(days=7) - timedelta(minutes=1) < remaining <= timedelta(days=7)
    row = await invitation_row(seed, invitation.id)
    assert row.expires_at == invitation.expires_at
    assert row.token_digest == hashlib.sha256(invitation.token.encode()).hexdigest()

    async with seed.factory() as session:
        await session.execute(
            update(WorkspaceInvitationModel)
            .where(WorkspaceInvitationModel.id == invitation.id)
            .values(expires_at=datetime.now(UTC) + timedelta(minutes=1))
        )
        await session.commit()
        accepted = await SqlAlchemyInvitationRepository(session).accept(
            guest, accept_request(seed, invitation.token, "guest")
        )
    assert accepted == workspace
    assert guest in await active_members(seed, workspace)


@pytest.mark.asyncio
async def test_expired_invitation_is_rejected_and_grants_no_membership(
    seed: Seeder,
) -> None:
    """An expired token returns the uniform not-found error, every time."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    async with seed.factory() as session:
        invitation = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, InvitationCreateRequest(email=seed.email("guest"))
        )
    await expire(seed, invitation.id)

    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        for _ in range(2):
            with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
                await repository.accept(
                    guest, accept_request(seed, invitation.token, "guest")
                )
            await session.rollback()

    assert await active_members(seed, workspace) == {admin}
    assert (await invitation_row(seed, invitation.id)).accepted_at is None


@pytest.mark.asyncio
async def test_expired_invitation_is_lazily_marked_expired(seed: Seeder) -> None:
    """Rejecting an expired invitation persists status EXPIRED."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    async with seed.factory() as session:
        invitation = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, InvitationCreateRequest(email=seed.email("guest"))
        )
    await expire(seed, invitation.id)

    async with seed.factory() as session:
        with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
            await SqlAlchemyInvitationRepository(session).accept(
                guest, accept_request(seed, invitation.token, "guest")
            )

    assert (await invitation_row(seed, invitation.id)).status == "EXPIRED"


@pytest.mark.asyncio
async def test_reinviting_after_expiry_works_and_old_token_stays_dead(
    seed: Seeder,
) -> None:
    """A fresh invitation for the same email works; the expired token does not."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    request = InvitationCreateRequest(email=f" {seed.email('guest').upper()} ")
    async with seed.factory() as session:
        old = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, request
        )
    await expire(seed, old.id)

    async with seed.factory() as session:
        new = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, request
        )
    assert new.token != old.token
    assert (await invitation_row(seed, old.id)).status == "EXPIRED"

    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
            await repository.accept(guest, accept_request(seed, old.token, "guest"))
        await session.rollback()
        assert (
            await repository.accept(guest, accept_request(seed, new.token, "guest"))
            == workspace
        )


@pytest.mark.asyncio
async def test_archiving_blocks_every_pending_invitation(seed: Seeder) -> None:
    """After archival no pending invitation can be accepted, accepted rows stay."""
    admin = await seed.user("admin")
    first = await seed.user("first")
    second = await seed.user("second")
    third = await seed.user("third")
    workspace = await seed.workspace([(admin, True)])
    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        invitations = {
            label: await repository.create(
                admin, workspace, InvitationCreateRequest(email=seed.email(label))
            )
            for label in ("first", "second", "third")
        }
        await repository.accept(
            third, accept_request(seed, invitations["third"].token, "third")
        )
        await SqlAlchemyWorkspaceRepository(session).archive(admin, workspace)

    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        for label, user in (("first", first), ("second", second)):
            with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
                await repository.accept(
                    user, accept_request(seed, invitations[label].token, label)
                )
            await session.rollback()
        accepted = await invitation_row(seed, invitations["third"].id)
        assert accepted.status == "ACCEPTED" and accepted.accepted_at is not None
    assert await active_members(seed, workspace) == {admin, third}


@pytest.mark.asyncio
async def test_archiving_revokes_pending_invitations(seed: Seeder) -> None:
    """Archival marks PENDING invitations REVOKED and keeps ACCEPTED ones."""
    admin = await seed.user("admin")
    third = await seed.user("third")
    workspace = await seed.workspace([(admin, True)])
    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        pending = [
            await repository.create(
                admin, workspace, InvitationCreateRequest(email=seed.email(label))
            )
            for label in ("first", "second")
        ]
        accepted = await repository.create(
            admin, workspace, InvitationCreateRequest(email=seed.email("third"))
        )
        await repository.accept(third, accept_request(seed, accepted.token, "third"))
        await SqlAlchemyWorkspaceRepository(session).archive(admin, workspace)

    assert [(await invitation_row(seed, item.id)).status for item in pending] == [
        "REVOKED",
        "REVOKED",
    ]
    assert (await invitation_row(seed, accepted.id)).status == "ACCEPTED"


@pytest.mark.asyncio
async def test_pending_invitation_of_archived_workspace_is_rejected_untouched(
    seed: Seeder,
) -> None:
    """The archived-workspace path rejects without mutating invitation or members."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)], status="ARCHIVED")
    token = "archived-workspace-token-" + "x" * 16
    async with seed.factory() as session:
        row = WorkspaceInvitationModel(
            workspace_id=workspace,
            invited_by=admin,
            normalized_email=seed.email("guest"),
            token_digest=hashlib.sha256(token.encode()).hexdigest(),
            status="PENDING",
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        session.add(row)
        await session.commit()
        invitation_id = row.id

    async with seed.factory() as session:
        with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
            await SqlAlchemyInvitationRepository(session).accept(
                guest, accept_request(seed, token, "guest")
            )

    stored = await invitation_row(seed, invitation_id)
    assert (stored.status, stored.accepted_at) == ("PENDING", None)
    assert await active_members(seed, workspace) == {admin}


@pytest.mark.asyncio
async def test_accepted_invitation_cannot_be_reused_even_after_leaving(
    seed: Seeder,
) -> None:
    """Single use: a second acceptance fails, also by the same user after leaving."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    async with seed.factory() as session:
        invitation = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, InvitationCreateRequest(email=seed.email("guest"))
        )
        repository = SqlAlchemyInvitationRepository(session)
        request = accept_request(seed, invitation.token, "guest")
        assert await repository.accept(guest, request) == workspace
    accepted_at = (await invitation_row(seed, invitation.id)).accepted_at

    async with seed.factory() as session:
        await SqlAlchemyWorkspaceRepository(session).leave(guest, workspace)
        repository = SqlAlchemyInvitationRepository(session)
        with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
            await repository.accept(guest, request)

    stored = await invitation_row(seed, invitation.id)
    assert (stored.status, stored.accepted_at) == ("ACCEPTED", accepted_at)
    assert await active_members(seed, workspace) == {admin}


async def pending_count(seed: Seeder, workspace_id: int) -> int:
    """Count PENDING invitations of a workspace."""
    async with seed.factory() as session:
        return len(
            list(
                await session.scalars(
                    select(WorkspaceInvitationModel.id).where(
                        WorkspaceInvitationModel.workspace_id == workspace_id,
                        WorkspaceInvitationModel.status == "PENDING",
                    )
                )
            )
        )


@pytest.mark.asyncio
async def test_reinviting_after_revoked_works(seed: Seeder) -> None:
    """A revoked invitation does not block a fresh one; its token stays dead."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    request = InvitationCreateRequest(email=seed.email("guest"))
    async with seed.factory() as session:
        old = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, request
        )
        await session.execute(
            update(WorkspaceInvitationModel)
            .where(WorkspaceInvitationModel.id == old.id)
            .values(status="REVOKED")
        )
        await session.commit()
        new = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, request
        )

    assert (await invitation_row(seed, old.id)).status == "REVOKED"
    assert (await invitation_row(seed, new.id)).status == "PENDING"
    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
            await repository.accept(guest, accept_request(seed, old.token, "guest"))
        await session.rollback()
        assert (
            await repository.accept(guest, accept_request(seed, new.token, "guest"))
            == workspace
        )


@pytest.mark.asyncio
async def test_reinviting_after_accepted_works(seed: Seeder) -> None:
    """An accepted invitation stays ACCEPTED and a new PENDING one is allowed."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    request = InvitationCreateRequest(email=seed.email("guest"))
    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        old = await repository.create(admin, workspace, request)
        await repository.accept(guest, accept_request(seed, old.token, "guest"))
        new = await repository.create(admin, workspace, request)

    accepted = await invitation_row(seed, old.id)
    assert (accepted.status, accepted.accepted_at is not None) == ("ACCEPTED", True)
    assert (await invitation_row(seed, new.id)).status == "PENDING"
    assert await pending_count(seed, workspace) == 1


@pytest.mark.asyncio
async def test_reinviting_supersedes_a_valid_pending_invitation(seed: Seeder) -> None:
    """A still-valid PENDING invitation is revoked; only the new token works."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    request = InvitationCreateRequest(email=seed.email("guest"))
    async with seed.factory() as session:
        old = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, request
        )
    async with seed.factory() as session:
        new = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, request
        )

    revoked = await invitation_row(seed, old.id)
    assert (revoked.status, revoked.accepted_at) == ("REVOKED", None)
    assert await pending_count(seed, workspace) == 1
    assert new.id != old.id and new.token != old.token
    async with seed.factory() as session:
        repository = SqlAlchemyInvitationRepository(session)
        with pytest.raises(LookupError, match="^INVITATION_NOT_FOUND$"):
            await repository.accept(guest, accept_request(seed, old.token, "guest"))
        await session.rollback()
        assert (
            await repository.accept(guest, accept_request(seed, new.token, "guest"))
            == workspace
        )


@pytest.mark.asyncio
async def test_concurrent_creates_leave_exactly_one_pending_invitation(
    seed: Seeder,
) -> None:
    """Concurrent creates for one pair all succeed; one PENDING survives."""
    admin = await seed.user("admin")
    workspace = await seed.workspace([(admin, True)])
    request = InvitationCreateRequest(email=seed.email("guest"))

    async def create() -> int:
        async with seed.factory() as session:
            created = await SqlAlchemyInvitationRepository(session).create(
                admin, workspace, request
            )
        return created.id

    ids = await asyncio.gather(*(create() for _ in range(6)))

    assert len(set(ids)) == 6
    async with seed.factory() as session:
        rows = list(
            await session.scalars(
                select(WorkspaceInvitationModel).where(
                    WorkspaceInvitationModel.workspace_id == workspace
                )
            )
        )
    assert sorted(row.status for row in rows) == ["PENDING"] + ["REVOKED"] * 5


@pytest.mark.asyncio
async def test_expired_acceptance_response_matches_other_not_found_cases(
    seed: Seeder,
) -> None:
    """Marking EXPIRED discloses nothing: the error equals an unknown token's."""
    admin = await seed.user("admin")
    guest = await seed.user("guest")
    workspace = await seed.workspace([(admin, True)])
    async with seed.factory() as session:
        invitation = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, InvitationCreateRequest(email=seed.email("guest"))
        )
    await expire(seed, invitation.id)

    errors = []
    for token in (invitation.token, "unknown-token-" + "x" * 32):
        async with seed.factory() as session:
            with pytest.raises(LookupError) as raised:
                await SqlAlchemyInvitationRepository(session).accept(
                    guest, accept_request(seed, token, "guest")
                )
        errors.append((type(raised.value), raised.value.args))
    assert errors[0] == errors[1]
    assert (await invitation_row(seed, invitation.id)).status == "EXPIRED"


@pytest.mark.asyncio
async def test_archiving_twice_keeps_revoked_rows_and_is_idempotent(
    seed: Seeder,
) -> None:
    """A repeated archive neither errors nor touches already-revoked rows."""
    admin = await seed.user("admin")
    workspace = await seed.workspace([(admin, True)])
    async with seed.factory() as session:
        invitation = await SqlAlchemyInvitationRepository(session).create(
            admin, workspace, InvitationCreateRequest(email=seed.email("guest"))
        )
        repository = SqlAlchemyWorkspaceRepository(session)
        await repository.archive(admin, workspace)
        again = await repository.archive(admin, workspace)

    assert again.status == "ARCHIVED"
    assert (await invitation_row(seed, invitation.id)).status == "REVOKED"
