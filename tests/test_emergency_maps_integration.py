"""PostgreSQL tests for emergency-disable successor maps and rollback."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from support import Seeder, assert_workspace_invariants, snapshot
from user_service.emergency_disable import emergency_disable
from user_service.persistence import (
    IdentityActionOutboxModel,
    UserModel,
    WorkspaceMemberModel,
    WorkspaceModel,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)

MISSING_ID = 2_000_000_000


@dataclass
class Scenario:
    """Two workspaces the target solely administers, plus candidate successors."""

    target: int
    good: int
    disabled: int
    outsider: int
    departed: int
    first: int
    second: int

    @property
    def workspace_ids(self) -> list[int]:
        """Return both workspace IDs in ascending (processing) order."""
        return [self.first, self.second]


async def build_scenario(seed: Seeder) -> Scenario:
    """Seed a target that is the sole administrator of two shared workspaces."""
    target = await seed.user("target")
    good = await seed.user("good")
    disabled = await seed.user("disabled", status="DISABLED")
    outsider = await seed.user("outsider")
    departed = await seed.user("departed")
    first = await seed.workspace([(target, True), (good, False)])
    second = await seed.workspace(
        [(target, True), (good, False), (disabled, False), (departed, False)]
    )
    async with seed.factory() as session:
        await session.execute(
            update(WorkspaceMemberModel)
            .where(
                WorkspaceMemberModel.workspace_id == second,
                WorkspaceMemberModel.user_id == departed,
            )
            .values(left_at=datetime.now(UTC))
        )
        await session.commit()
    return Scenario(target, good, disabled, outsider, departed, first, second)


async def disable_and_expect(
    seed: Seeder, scenario: Scenario, successors: dict[int, int], code: str
) -> None:
    """Assert a rejected disable and that nothing was committed."""
    before = await snapshot(seed.factory, scenario.workspace_ids)
    async with seed.factory() as session:
        with pytest.raises(ValueError, match=code):
            await emergency_disable(session, scenario.target, successors)
        await session.rollback()
    after = await snapshot(seed.factory, scenario.workspace_ids)
    assert after == before
    assert after["users"][scenario.target] == "ACTIVE"
    assert after["outbox"] == 0
    assert after["members"][(scenario.first, scenario.target)] == (True, False)
    assert after["members"][(scenario.second, scenario.target)] == (True, False)
    assert set(after["workspaces"].values()) == {"ACTIVE"}
    assert_workspace_invariants(after)


REJECTIONS: list[tuple[str, Callable[[Scenario], dict[int, int]], str]] = [
    ("empty-map", lambda s: {}, "SUCCESSOR_REQUIRED"),
    (
        "incomplete-map-misses-second",
        lambda s: {s.first: s.good},
        "SUCCESSOR_REQUIRED",
    ),
    (
        "incomplete-map-misses-first",
        lambda s: {s.second: s.good},
        "SUCCESSOR_REQUIRED",
    ),
    (
        "inactive-successor-after-valid-workspace",
        lambda s: {s.first: s.good, s.second: s.disabled},
        "SUCCESSOR_NOT_ACTIVE",
    ),
    (
        "non-member-successor-after-valid-workspace",
        lambda s: {s.first: s.good, s.second: s.outsider},
        "SUCCESSOR_NOT_MEMBER",
    ),
    (
        "departed-member-successor",
        lambda s: {s.first: s.good, s.second: s.departed},
        "SUCCESSOR_NOT_MEMBER",
    ),
    (
        "unknown-user-successor",
        lambda s: {s.first: s.good, s.second: MISSING_ID},
        "SUCCESSOR_NOT_MEMBER",
    ),
    (
        "successor-member-of-other-workspace-only",
        lambda s: {s.first: s.disabled, s.second: s.good},
        "SUCCESSOR_NOT_MEMBER",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("successors", "code"),
    [(build, code) for _, build, code in REJECTIONS],
    ids=[label for label, _, _ in REJECTIONS],
)
async def test_emergency_disable_rejects_bad_maps_and_rolls_back_everything(
    seed: Seeder,
    successors: Callable[[Scenario], dict[int, int]],
    code: str,
) -> None:
    """A rejected map leaves the earlier workspace, user, and outbox untouched."""
    scenario = await build_scenario(seed)

    await disable_and_expect(seed, scenario, successors(scenario), code)


@pytest.mark.asyncio
async def test_emergency_disable_ignores_map_entries_for_unaffected_workspaces(
    seed: Seeder,
) -> None:
    """Extra entries (non-member, non-admin, archived, unknown) change nothing."""
    target = await seed.user("target")
    successor = await seed.user("successor")
    other_admin = await seed.user("other-admin")
    stranger = await seed.user("stranger")
    needed = await seed.workspace([(target, True), (successor, False)])
    plain_member = await seed.workspace([(other_admin, True), (target, False)])
    not_member = await seed.workspace([(other_admin, True), (stranger, False)])
    archived = await seed.workspace(
        [(target, True), (successor, False)], status="ARCHIVED"
    )
    ids = [needed, plain_member, not_member, archived]
    before = await snapshot(seed.factory, ids)

    async with seed.factory() as session:
        changed = await emergency_disable(
            session,
            target,
            {
                needed: successor,
                plain_member: stranger,
                not_member: MISSING_ID,
                archived: successor,
                MISSING_ID: successor,
            },
        )

    after = await snapshot(seed.factory, ids)
    assert sorted(changed) == sorted([needed, plain_member])
    assert after["members"][(needed, successor)] == (True, False)
    assert after["members"][(needed, target)] == (False, True)
    assert after["members"][(plain_member, target)] == (False, True)
    assert after["members"][(plain_member, other_admin)] == (True, False)
    for untouched in (not_member, archived):
        for key, value in before["members"].items():
            if key[0] == untouched:
                assert after["members"][key] == value
    assert after["workspaces"] == before["workspaces"]
    assert after["users"][target] == "DISABLED"
    assert_workspace_invariants(after)


@pytest.mark.asyncio
async def test_emergency_disable_accepts_distinct_and_repeated_successors(
    seed: Seeder,
) -> None:
    """Different or repeated successors across workspaces keep every invariant."""
    target = await seed.user("target")
    first_successor = await seed.user("first-successor")
    second_successor = await seed.user("second-successor")
    shared = await seed.workspace([(target, True), (first_successor, False)])
    other = await seed.workspace(
        [(target, True), (first_successor, False), (second_successor, False)]
    )
    sole = await seed.workspace([(target, True)])
    two_admins = await seed.workspace([(target, True), (second_successor, True)])
    ids = [shared, other, sole, two_admins]

    async with seed.factory() as session:
        changed = await emergency_disable(
            session, target, {shared: first_successor, other: first_successor}
        )

    state = await snapshot(seed.factory, ids)
    assert sorted(changed) == sorted(ids)
    assert state["workspaces"] == {
        shared: "ACTIVE",
        other: "ACTIVE",
        sole: "ARCHIVED",
        two_admins: "ACTIVE",
    }
    assert state["members"][(shared, first_successor)] == (True, False)
    assert state["members"][(other, first_successor)] == (True, False)
    assert state["members"][(other, second_successor)] == (False, False)
    assert state["members"][(two_admins, second_successor)] == (True, False)
    assert all(
        state["members"][(workspace, target)] == (False, True) for workspace in ids
    )
    assert state["users"][target] == "DISABLED"
    assert state["outbox"] == 2
    assert_workspace_invariants(state)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT: emergency_disable accepts the target as its own successor "
        "(emergency_disable.py lines 105-118): the target is an ACTIVE member, "
        "so it is promoted and then demoted/removed, leaving the workspace "
        "with active members but no administrator."
    ),
)
@pytest.mark.asyncio
async def test_emergency_disable_rejects_target_as_its_own_successor(
    seed: Seeder,
) -> None:
    """Naming the target as successor must be rejected, not orphan the workspace."""
    scenario = await build_scenario(seed)

    await disable_and_expect(
        seed,
        scenario,
        {scenario.first: scenario.target, scenario.second: scenario.good},
        "SUCCESSOR_",
    )


@pytest.mark.asyncio
async def test_emergency_disable_is_idempotent_for_a_disabled_target(
    seed: Seeder,
) -> None:
    """A repeated disable changes nothing and enqueues no extra actions."""
    target = await seed.user("target")
    successor = await seed.user("successor")
    workspace = await seed.workspace([(target, True), (successor, False)])

    async with seed.factory() as session:
        assert await emergency_disable(session, target, {workspace: successor}) == [
            workspace
        ]
    first = await snapshot(seed.factory, [workspace])
    async with seed.factory() as session:
        assert await emergency_disable(session, target, {workspace: successor}) == []
    assert await snapshot(seed.factory, [workspace]) == first
    assert first["outbox"] == 2


@pytest.mark.asyncio
async def test_emergency_disable_unknown_target_changes_nothing(seed: Seeder) -> None:
    """An unknown target raises USER_NOT_FOUND and writes no outbox rows."""
    async with seed.factory() as session:
        with pytest.raises(LookupError, match="USER_NOT_FOUND"):
            await emergency_disable(session, MISSING_ID, {})
        await session.rollback()
        outbox = list(
            await session.scalars(
                select(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.user_id == MISSING_ID
                )
            )
        )
        workspaces = list(
            await session.scalars(
                select(WorkspaceModel).where(WorkspaceModel.id == MISSING_ID)
            )
        )
        users = list(
            await session.scalars(select(UserModel).where(UserModel.id == MISSING_ID))
        )
    assert outbox == workspaces == users == []
