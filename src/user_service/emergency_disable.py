"""Transactional emergency user disable operation for the Cloud Run Job."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from user_service.persistence import (
    IdentityActionOutboxModel,
    UserModel,
    WorkspaceMemberModel,
    WorkspaceModel,
)


async def emergency_disable(
    session: AsyncSession,
    target_user_id: int,
    successor_by_workspace: dict[int, int],
) -> list[int]:
    """Disable a user and transfer or archive affected workspaces atomically.

    The caller supplies a complete successor map for workspaces where the target
    is the only administrator and other members remain. Workspaces are locked in
    ascending ID order to avoid deadlocks between concurrent operations.
    """
    participant_ids = sorted({target_user_id, *successor_by_workspace.values()})
    participants = list(
        await session.scalars(
            select(UserModel)
            .where(UserModel.id.in_(participant_ids))
            .order_by(UserModel.id)
            .with_for_update()
        )
    )
    target = next(
        (
            participant
            for participant in participants
            if participant.id == target_user_id
        ),
        None,
    )
    if target is None:
        raise LookupError("USER_NOT_FOUND")
    if target.status == "DISABLED":
        return []

    workspace_ids = list(
        await session.scalars(
            select(WorkspaceMemberModel.workspace_id)
            .join(
                WorkspaceModel,
                WorkspaceModel.id == WorkspaceMemberModel.workspace_id,
            )
            .where(
                WorkspaceMemberModel.user_id == target_user_id,
                WorkspaceMemberModel.left_at.is_(None),
                WorkspaceModel.status == "ACTIVE",
            )
            .order_by(WorkspaceMemberModel.workspace_id)
        )
    )
    locked_workspaces = {}
    for workspace_id in workspace_ids:
        workspace = await session.scalar(
            select(WorkspaceModel)
            .where(WorkspaceModel.id == workspace_id, WorkspaceModel.status == "ACTIVE")
            .with_for_update()
        )
        if workspace is not None:
            locked_workspaces[workspace_id] = workspace

    changed_workspaces: list[int] = []
    for workspace_id in sorted(locked_workspaces):
        members = list(
            await session.scalars(
                select(WorkspaceMemberModel)
                .where(
                    WorkspaceMemberModel.workspace_id == workspace_id,
                    WorkspaceMemberModel.left_at.is_(None),
                )
                .with_for_update()
            )
        )
        target_member = next(
            (member for member in members if member.user_id == target_user_id), None
        )
        if target_member is None:
            continue
        if len(members) == 1:
            locked_workspaces[workspace_id].status = "ARCHIVED"
            locked_workspaces[workspace_id].archived_at = datetime.now(UTC)
            target_member.left_at = datetime.now(UTC)
            target_member.is_administrator = False
            changed_workspaces.append(workspace_id)
            continue

        administrators = [member for member in members if member.is_administrator]
        if target_member.is_administrator and len(administrators) == 1:
            successor_id = successor_by_workspace.get(workspace_id)
            if successor_id is None:
                raise ValueError("SUCCESSOR_REQUIRED")
            if successor_id == target_user_id:
                raise ValueError("SUCCESSOR_IS_TARGET")
            successor = next(
                (member for member in members if member.user_id == successor_id), None
            )
            if successor is None:
                raise ValueError("SUCCESSOR_NOT_MEMBER")
            successor_user = await session.scalar(
                select(UserModel).where(
                    UserModel.id == successor_id,
                    UserModel.status == "ACTIVE",
                )
            )
            if successor_user is None:
                raise ValueError("SUCCESSOR_NOT_ACTIVE")
            successor.is_administrator = True
        target_member.left_at = datetime.now(UTC)
        target_member.is_administrator = False
        changed_workspaces.append(workspace_id)

    target.status = "DISABLED"
    await session.execute(
        insert(IdentityActionOutboxModel)
        .values(
            user_id=target_user_id,
            action_type="DISABLE_IDENTITY",
            idempotency_key=f"disable:{target_user_id}",
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    await session.execute(
        insert(IdentityActionOutboxModel)
        .values(
            user_id=target_user_id,
            action_type="REVOKE_REFRESH_TOKENS",
            idempotency_key=f"revoke-refresh:{target_user_id}",
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    await session.commit()
    return changed_workspaces
