"""PostgreSQL integration tests for concurrent emergency disable operations."""

import asyncio
import os

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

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


@pytest.mark.asyncio
async def test_concurrent_emergency_disable_uses_ordered_workspace_locks() -> None:
    """Competing disables finish without deadlock and preserve workspace invariants."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    user_uids = (
        "emergency-race-target-a",
        "emergency-race-target-b",
        "emergency-race-successor-a",
        "emergency-race-successor-b",
    )
    workspace_names = ("Emergency race workspace A", "Emergency race workspace B")

    try:
        async with session_factory() as session:
            workspace_query = select(WorkspaceModel.id).where(
                WorkspaceModel.name.in_(workspace_names)
            )
            await session.execute(
                delete(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id.in_(workspace_query)
                )
            )
            await session.execute(
                delete(WorkspaceModel).where(WorkspaceModel.name.in_(workspace_names))
            )
            await session.execute(
                delete(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.user_id.in_(
                        select(UserModel.id).where(
                            UserModel.identity_uid.in_(user_uids)
                        )
                    )
                )
            )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid.in_(user_uids))
            )
            users = [
                UserModel(identity_uid=uid, email=f"{uid}@example.com", status="ACTIVE")
                for uid in user_uids
            ]
            session.add_all(users)
            await session.flush()
            workspace_a, workspace_b = [
                WorkspaceModel(name=name, status="ACTIVE", created_by=users[0].id)
                for name in workspace_names
            ]
            session.add_all([workspace_a, workspace_b])
            await session.flush()
            target_a, target_b, successor_a, successor_b = users
            session.add_all(
                [
                    WorkspaceMemberModel(
                        workspace_id=workspace_a.id,
                        user_id=target_a.id,
                        is_administrator=True,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace_a.id,
                        user_id=target_b.id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace_a.id,
                        user_id=successor_a.id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace_a.id,
                        user_id=successor_b.id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace_b.id,
                        user_id=target_b.id,
                        is_administrator=True,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace_b.id,
                        user_id=target_a.id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace_b.id,
                        user_id=successor_a.id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace_b.id,
                        user_id=successor_b.id,
                        is_administrator=False,
                    ),
                ]
            )
            await session.commit()
            target_a_id, target_b_id = target_a.id, target_b.id
            successor_a_id, successor_b_id = successor_a.id, successor_b.id
            workspace_ids = [workspace_a.id, workspace_b.id]

        async def disable_target(target_id: int, successor_id: int) -> list[int]:
            async with session_factory() as session:
                return await emergency_disable(
                    session,
                    target_id,
                    {workspace_id: successor_id for workspace_id in workspace_ids},
                )

        results = await asyncio.wait_for(
            asyncio.gather(
                disable_target(target_a_id, successor_a_id),
                disable_target(target_b_id, successor_b_id),
                return_exceptions=True,
            ),
            timeout=5,
        )
        assert all(isinstance(result, list) for result in results)
        assert all(sorted(result) == sorted(workspace_ids) for result in results)

        async with session_factory() as session:
            users = list(
                await session.scalars(
                    select(UserModel).where(UserModel.identity_uid.in_(user_uids))
                )
            )
            active_members = list(
                await session.scalars(
                    select(WorkspaceMemberModel).where(
                        WorkspaceMemberModel.workspace_id.in_(workspace_ids),
                        WorkspaceMemberModel.left_at.is_(None),
                    )
                )
            )
            assert sorted(user.status for user in users) == [
                "ACTIVE",
                "ACTIVE",
                "DISABLED",
                "DISABLED",
            ]
            for workspace_id in workspace_ids:
                members = [
                    member
                    for member in active_members
                    if member.workspace_id == workspace_id
                ]
                assert len(members) == 2
                assert any(member.is_administrator for member in members)
    finally:
        async with session_factory() as session:
            workspaces = list(
                await session.scalars(
                    select(WorkspaceModel).where(
                        WorkspaceModel.name.in_(workspace_names)
                    )
                )
            )
            workspace_ids = [workspace.id for workspace in workspaces]
            if workspace_ids:
                await session.execute(
                    delete(WorkspaceMemberModel).where(
                        WorkspaceMemberModel.workspace_id.in_(workspace_ids)
                    )
                )
                await session.execute(
                    delete(WorkspaceModel).where(WorkspaceModel.id.in_(workspace_ids))
                )
            users = list(
                await session.scalars(
                    select(UserModel).where(UserModel.identity_uid.in_(user_uids))
                )
            )
            if users:
                await session.execute(
                    delete(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.user_id.in_(
                            [user.id for user in users]
                        )
                    )
                )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid.in_(user_uids))
            )
            await session.commit()
        await engine.dispose()
