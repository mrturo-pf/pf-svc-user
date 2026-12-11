"""Shared helpers for PostgreSQL integration tests."""

from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from user_service.persistence import (
    IdentityActionOutboxModel,
    RegistrationAllowlistModel,
    UserModel,
    WorkspaceInvitationModel,
    WorkspaceMemberModel,
    WorkspaceModel,
)


async def purge_fixtures(
    session: AsyncSession,
    workspace_names: Sequence[str],
    identity_uids: Sequence[str],
) -> None:
    """Delete the named workspaces, the named users, and everything owned by them."""
    workspace_ids = select(WorkspaceModel.id).where(
        WorkspaceModel.name.in_(workspace_names)
    )
    user_ids = select(UserModel.id).where(UserModel.identity_uid.in_(identity_uids))
    for statement in (
        delete(WorkspaceInvitationModel).where(
            WorkspaceInvitationModel.workspace_id.in_(workspace_ids)
        ),
        delete(WorkspaceMemberModel).where(
            WorkspaceMemberModel.workspace_id.in_(workspace_ids)
        ),
        delete(WorkspaceModel).where(WorkspaceModel.name.in_(workspace_names)),
        delete(IdentityActionOutboxModel).where(
            IdentityActionOutboxModel.user_id.in_(user_ids)
        ),
        delete(UserModel).where(UserModel.identity_uid.in_(identity_uids)),
    ):
        await session.execute(statement)
    await session.commit()


def new_users(identity_uids: Sequence[str]) -> list[UserModel]:
    """Build active users whose email is derived from their identity UID."""
    return [
        UserModel(identity_uid=uid, email=f"{uid}@example.com", status="ACTIVE")
        for uid in identity_uids
    ]


async def wipe_user_tables(session: AsyncSession) -> None:
    """Delete every row from the USR_ tables the integration tests exercise."""
    for model in (
        WorkspaceInvitationModel,
        WorkspaceMemberModel,
        WorkspaceModel,
        IdentityActionOutboxModel,
        UserModel,
        RegistrationAllowlistModel,
    ):
        await session.execute(delete(model))
