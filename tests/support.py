"""Shared helpers for PostgreSQL integration tests."""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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


class Seeder:
    """Create uniquely named rows and remove exactly those rows afterwards."""

    def __init__(self, factory: async_sessionmaker) -> None:
        """Bind the seeder to a session factory."""
        self.factory = factory
        self.user_ids: list[int] = []
        self.workspace_ids: list[int] = []
        self.allowlist_emails: list[str] = []
        self.suffix = uuid.uuid4().hex[:12]

    def email(self, label: str) -> str:
        """Return a unique normalized email for this test."""
        return f"{label}-{self.suffix}@example.com"

    async def allow(self, label: str) -> str:
        """Allowlist a unique email for JIT provisioning and return it."""
        email = self.email(label)
        async with self.factory() as session:
            session.add(
                RegistrationAllowlistModel(normalized_email=email, is_active=True)
            )
            await session.commit()
        self.allowlist_emails.append(email)
        return email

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
            user_ids = select(UserModel.id).where(
                UserModel.identity_uid.like(f"%-{self.suffix}")
            )
            await session.execute(
                delete(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.user_id.in_(user_ids)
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
            await session.execute(delete(UserModel).where(UserModel.id.in_(user_ids)))
            await session.execute(
                delete(RegistrationAllowlistModel).where(
                    RegistrationAllowlistModel.normalized_email.in_(
                        self.allowlist_emails
                    )
                )
            )
            await session.commit()


async def snapshot(factory: async_sessionmaker, workspace_ids: Sequence[int]) -> dict:
    """Capture the committed state of the given workspaces and their users."""
    async with factory() as session:
        workspaces = {
            row.id: row.status
            for row in await session.scalars(
                select(WorkspaceModel).where(WorkspaceModel.id.in_(workspace_ids))
            )
        }
        members = {
            (row.workspace_id, row.user_id): (
                row.is_administrator,
                row.left_at is not None,
            )
            for row in await session.scalars(
                select(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id.in_(workspace_ids)
                )
            )
        }
        user_ids = {user_id for _, user_id in members}
        users = {
            row.id: row.status
            for row in await session.scalars(
                select(UserModel).where(UserModel.id.in_(user_ids))
            )
        }
        outbox = len(
            list(
                await session.scalars(
                    select(IdentityActionOutboxModel.id).where(
                        IdentityActionOutboxModel.user_id.in_(user_ids)
                    )
                )
            )
        )
    return {
        "workspaces": workspaces,
        "members": members,
        "users": users,
        "outbox": outbox,
    }


def assert_workspace_invariants(state: dict) -> None:
    """Assert every non-archived workspace keeps an active member and administrator."""
    for workspace_id, status in state["workspaces"].items():
        if status == "ARCHIVED":
            continue
        active = [
            administrator
            for (member_workspace, _), (administrator, left) in state["members"].items()
            if member_workspace == workspace_id and not left
        ]
        assert active, f"workspace {workspace_id} has no active member"
        assert any(active), f"workspace {workspace_id} has no active administrator"
