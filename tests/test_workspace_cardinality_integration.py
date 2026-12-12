"""PostgreSQL tests for zero, one, and many workspaces and administrators."""

import os

import pytest
from sqlalchemy import select

from support import Seeder, assert_workspace_invariants, snapshot
from user_service.api_types import IntrospectionRequest
from user_service.emergency_disable import emergency_disable
from user_service.persistence import (
    IdentityActionOutboxModel,
    SqlAlchemyUserRepository,
    SqlAlchemyWorkspaceRepository,
    UserModel,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)


async def outbox_types(seed: Seeder, user_id: int) -> set[str]:
    """Return the identity action types queued for a user."""
    async with seed.factory() as session:
        return set(
            await session.scalars(
                select(IdentityActionOutboxModel.action_type).where(
                    IdentityActionOutboxModel.user_id == user_id
                )
            )
        )


async def user_status(seed: Seeder, user_id: int) -> str:
    """Return the committed status of a user."""
    async with seed.factory() as session:
        status = await session.scalar(
            select(UserModel.status).where(UserModel.id == user_id)
        )
    assert status is not None
    return status


# Zero workspaces ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_without_workspaces_is_provisioned_and_lists_nothing(
    seed: Seeder,
) -> None:
    """JIT works for a brand-new user whose workspace list is empty."""
    email = await seed.allow("newcomer")

    async with seed.factory() as session:
        introspected = await SqlAlchemyUserRepository(session).introspect(
            IntrospectionRequest(
                identity_uid=f"newcomer-{seed.suffix}", email=email, email_verified=True
            )
        )
        listed = await SqlAlchemyWorkspaceRepository(session).list_for_user(
            introspected.user_id
        )

    assert introspected.status == "ACTIVE" and introspected.provisioned is True
    assert listed == []


@pytest.mark.asyncio
async def test_user_whose_memberships_ended_or_archived_lists_nothing(
    seed: Seeder,
) -> None:
    """Left memberships and archived workspaces do not count as workspaces."""
    user = await seed.user("user")
    other = await seed.user("other")
    left = await seed.workspace([(other, True), (user, False)])
    await seed.workspace([(user, True)], status="ARCHIVED")

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        await repository.leave(user, left)
        assert await repository.list_for_user(user) == []


@pytest.mark.asyncio
async def test_self_deactivation_without_workspaces_needs_no_transfer(
    seed: Seeder,
) -> None:
    """A user with no workspaces deactivates and queues both identity actions."""
    user = await seed.user("user")

    async with seed.factory() as session:
        await SqlAlchemyUserRepository(session).deactivate_self(user)

    assert await user_status(seed, user) == "DISABLED"
    assert await outbox_types(seed, user) == {
        "DISABLE_IDENTITY",
        "REVOKE_REFRESH_TOKENS",
    }


@pytest.mark.asyncio
async def test_emergency_disable_with_empty_map_for_user_without_workspaces(
    seed: Seeder,
) -> None:
    """An empty map is complete when the target administers nothing."""
    user = await seed.user("user")

    async with seed.factory() as session:
        assert await emergency_disable(session, user, {}) == []

    assert await user_status(seed, user) == "DISABLED"
    assert await outbox_types(seed, user) == {
        "DISABLE_IDENTITY",
        "REVOKE_REFRESH_TOKENS",
    }


# Many workspaces ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_many_workspaces_list_only_own_in_stable_id_order(seed: Seeder) -> None:
    """Listing returns exactly the caller's workspaces ordered by ID."""
    user = await seed.user("user")
    peer = await seed.user("peer")
    outsider = await seed.user("outsider")
    own = [
        await seed.workspace([(user, index % 2 == 0), (peer, index % 2 == 1)])
        for index in range(6)
    ]
    peer_only = await seed.workspace([(peer, True)])
    await seed.workspace([(outsider, True)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        first = await repository.list_for_user(user)
        second = await repository.list_for_user(user)
        peer_ids = {item.id for item in await repository.list_for_user(peer)}

    assert [item.id for item in first] == own == sorted(own)
    assert first == second
    assert [item.is_administrator for item in first] == [
        index % 2 == 0 for index in range(6)
    ]
    assert peer_only not in {item.id for item in first}
    assert peer_ids == {*own, peer_only}


@pytest.mark.asyncio
async def test_operations_on_one_workspace_do_not_affect_the_others(
    seed: Seeder,
) -> None:
    """Leave, archive, and demote each change only their own workspace."""
    user = await seed.user("user")
    peer = await seed.user("peer")
    workspaces = [await seed.workspace([(user, True), (peer, True)]) for _ in range(5)]
    leave_ws, archive_ws, demote_ws, *untouched = workspaces
    before = await snapshot(seed.factory, workspaces)

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        await repository.leave(user, leave_ws)
        await repository.archive(user, archive_ws)
        await repository.demote(user, demote_ws, peer)
        listed = [item.id for item in await repository.list_for_user(user)]

    after = await snapshot(seed.factory, workspaces)
    assert listed == [demote_ws, *untouched]
    assert after["workspaces"][archive_ws] == "ARCHIVED"
    assert after["members"][(leave_ws, user)] == (False, True)
    assert after["members"][(demote_ws, peer)] == (False, False)
    for workspace in untouched:
        assert after["workspaces"][workspace] == "ACTIVE"
        for member in (user, peer):
            assert (
                after["members"][(workspace, member)]
                == before["members"][(workspace, member)]
            )
    assert after["members"][(archive_ws, user)] == before["members"][(archive_ws, user)]
    assert_workspace_invariants(after)


# One administrator / one member -------------------------------------------------


@pytest.mark.asyncio
async def test_sole_member_who_is_sole_admin_has_only_the_archive_exit(
    seed: Seeder,
) -> None:
    """Remove and demote are rejected; leaving archives the workspace."""
    user = await seed.user("user")
    workspace = await seed.workspace([(user, True)])
    before = await snapshot(seed.factory, [workspace])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        with pytest.raises(PermissionError, match="^WORKSPACE_LAST_MEMBER$"):
            await repository.remove(user, workspace, user)
        await session.rollback()
        with pytest.raises(
            PermissionError, match="^WORKSPACE_ADMIN_TRANSFER_REQUIRED$"
        ):
            await repository.demote(user, workspace, user)
        await session.rollback()
    assert await snapshot(seed.factory, [workspace]) == before

    async with seed.factory() as session:
        await SqlAlchemyWorkspaceRepository(session).leave(user, workspace)
        assert await SqlAlchemyWorkspaceRepository(session).list_for_user(user) == []
    assert (await snapshot(seed.factory, [workspace]))["workspaces"] == {
        workspace: "ARCHIVED"
    }


@pytest.mark.asyncio
async def test_sole_admin_with_other_members_must_transfer_before_leaving(
    seed: Seeder,
) -> None:
    """Only after promoting a peer can the former sole admin leave or be demoted."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    workspace = await seed.workspace([(admin, True), (member, False)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        for action in (
            repository.leave(admin, workspace),
            repository.remove(admin, workspace, admin),
        ):
            with pytest.raises(
                PermissionError, match="^WORKSPACE_ADMIN_TRANSFER_REQUIRED$"
            ):
                await action
            await session.rollback()
        await repository.promote(admin, workspace, member)
        await repository.leave(admin, workspace)
        remaining = await repository.members(member, workspace)

    assert [(item.user_id, item.is_administrator) for item in remaining] == [
        (member, True)
    ]


# Several administrators ---------------------------------------------------------


@pytest.mark.asyncio
async def test_any_admin_can_demote_another_but_never_the_last(seed: Seeder) -> None:
    """Demotion works between admins and stops at the last administrator."""
    first = await seed.user("first")
    second = await seed.user("second")
    third = await seed.user("third")
    workspace = await seed.workspace([(first, True), (second, True), (third, True)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        await repository.demote(second, workspace, first)
        await repository.demote(third, workspace, second)
        with pytest.raises(
            PermissionError, match="^WORKSPACE_ADMIN_TRANSFER_REQUIRED$"
        ):
            await repository.demote(third, workspace, third)
        await session.rollback()
        with pytest.raises(PermissionError, match="^WORKSPACE_ADMIN_REQUIRED$"):
            await repository.demote(first, workspace, third)
        await session.rollback()

    state = await snapshot(seed.factory, [workspace])
    assert [
        state["members"][(workspace, user)][0] for user in (first, second, third)
    ] == [
        False,
        False,
        True,
    ]
    assert_workspace_invariants(state)


@pytest.mark.asyncio
async def test_admin_can_leave_or_be_removed_while_another_admin_remains(
    seed: Seeder,
) -> None:
    """Leaving and removal preserve at least one administrator."""
    first = await seed.user("first")
    second = await seed.user("second")
    third = await seed.user("third")
    workspace = await seed.workspace([(first, True), (second, True), (third, True)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        await repository.leave(first, workspace)
        await repository.remove(second, workspace, third)
        with pytest.raises(PermissionError, match="^WORKSPACE_LAST_MEMBER$"):
            await repository.remove(second, workspace, second)
        await session.rollback()

    state = await snapshot(seed.factory, [workspace])
    assert state["members"][(workspace, first)] == (False, True)
    assert state["members"][(workspace, third)] == (False, True)
    assert state["members"][(workspace, second)] == (True, False)
    assert_workspace_invariants(state)


@pytest.mark.asyncio
async def test_promote_is_idempotent_and_requires_an_administrator(
    seed: Seeder,
) -> None:
    """Repeated promotion keeps one administrator flag; members cannot promote."""
    admin = await seed.user("admin")
    member = await seed.user("member")
    workspace = await seed.workspace([(admin, True), (member, False)])

    async with seed.factory() as session:
        repository = SqlAlchemyWorkspaceRepository(session)
        await repository.promote(admin, workspace, member)
        await repository.promote(admin, workspace, member)
        await repository.promote(admin, workspace, admin)
        await repository.demote(admin, workspace, member)
        with pytest.raises(PermissionError, match="^WORKSPACE_ADMIN_REQUIRED$"):
            await repository.promote(member, workspace, member)
        await session.rollback()

    state = await snapshot(seed.factory, [workspace])
    assert state["members"][(workspace, admin)] == (True, False)
    assert state["members"][(workspace, member)] == (False, False)
