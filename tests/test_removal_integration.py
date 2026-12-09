"""PostgreSQL integration tests for protected membership removals."""

import os

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from user_service.persistence import (
    SqlAlchemyWorkspaceRepository,
    UserModel,
    WorkspaceMemberModel,
    WorkspaceModel,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)


@pytest.mark.asyncio
async def test_remove_rejects_last_member_and_last_administrator() -> None:
    """Removal returns stable errors and preserves active memberships."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    user_uids = (
        "remove-last-member-user",
        "remove-last-admin-user",
        "remove-admin-member-user",
    )
    workspace_names = ("Last member removal test", "Last administrator removal test")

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
                delete(UserModel).where(UserModel.identity_uid.in_(user_uids))
            )
            users = [
                UserModel(identity_uid=uid, email=f"{uid}@example.com", status="ACTIVE")
                for uid in user_uids
            ]
            session.add_all(users)
            await session.flush()
            last_member_workspace, last_admin_workspace = [
                WorkspaceModel(name=name, status="ACTIVE", created_by=users[0].id)
                for name in workspace_names
            ]
            session.add_all([last_member_workspace, last_admin_workspace])
            await session.flush()
            session.add_all(
                [
                    WorkspaceMemberModel(
                        workspace_id=last_member_workspace.id,
                        user_id=users[0].id,
                        is_administrator=True,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=last_admin_workspace.id,
                        user_id=users[1].id,
                        is_administrator=True,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=last_admin_workspace.id,
                        user_id=users[2].id,
                        is_administrator=False,
                    ),
                ]
            )
            await session.commit()
            last_member_workspace_id = last_member_workspace.id
            last_admin_workspace_id = last_admin_workspace.id
            last_member_id, last_admin_id = users[0].id, users[1].id

            repository = SqlAlchemyWorkspaceRepository(session)
            with pytest.raises(PermissionError, match="WORKSPACE_LAST_MEMBER"):
                await repository.remove(
                    last_member_id, last_member_workspace_id, last_member_id
                )
            await session.rollback()
            with pytest.raises(
                PermissionError, match="WORKSPACE_ADMIN_TRANSFER_REQUIRED"
            ):
                await repository.remove(
                    last_admin_id, last_admin_workspace_id, last_admin_id
                )
            await session.rollback()

            remaining = list(
                await session.scalars(
                    select(WorkspaceMemberModel).where(
                        WorkspaceMemberModel.workspace_id.in_(
                            [last_member_workspace_id, last_admin_workspace_id]
                        ),
                        WorkspaceMemberModel.left_at.is_(None),
                    )
                )
            )
            assert len(remaining) == 3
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
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid.in_(user_uids))
            )
            await session.commit()
        await engine.dispose()
