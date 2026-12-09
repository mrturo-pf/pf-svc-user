"""PostgreSQL integration tests for the local user repository."""

import asyncio
import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from user_service.emergency_disable import emergency_disable
from user_service.api_types import (
    InvitationAcceptRequest,
    InvitationCreateRequest,
    IntrospectionRequest,
    WorkspaceCreateRequest,
)
from user_service.job import process_batch
from user_service.persistence import (
    IdentityActionOutboxModel,
    RegistrationAllowlistModel,
    SqlAlchemyInvitationRepository,
    SqlAlchemyUserRepository,
    SqlAlchemyWorkspaceRepository,
    UserModel,
    WorkspaceMemberModel,
    WorkspaceInvitationModel,
    WorkspaceModel,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("PF_SVC_USER_DATABASE_URL"),
    reason="PF_SVC_USER_DATABASE_URL is required for PostgreSQL integration tests",
)


@pytest.mark.asyncio
async def test_jit_provisioning_is_idempotent_and_never_reactivates() -> None:
    """JIT persists one normalized user and preserves a disabled status."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_uid = "integration-test-user"

    try:
        async with session_factory() as session:
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid == identity_uid)
            )
            await session.execute(delete(RegistrationAllowlistModel))
            session.add(
                RegistrationAllowlistModel(
                    normalized_email="owner@example.com", is_active=True
                )
            )
            await session.commit()
            request = IntrospectionRequest(
                identity_uid=identity_uid,
                email=" Owner@Example.COM ",
                email_verified=True,
            )
            repository = SqlAlchemyUserRepository(session)

            first = await repository.introspect(request)
            second = await repository.introspect(request)

            assert first.user_id == second.user_id
            assert first.status == second.status == "ACTIVE"
            row = (
                await session.execute(
                    select(UserModel).where(UserModel.identity_uid == identity_uid)
                )
            ).scalar_one()
            assert row.email == "owner@example.com"

            await session.execute(
                update(UserModel)
                .where(UserModel.identity_uid == identity_uid)
                .values(status="DISABLED")
            )
            await session.commit()

            disabled = await repository.introspect(request)
            assert disabled.status == "DISABLED"
            assert disabled.provisioned is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_workspace_crud_enforces_membership_and_archival() -> None:
    """Workspace lifecycle and membership visibility are transactional."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with session_factory() as session:
            await session.execute(delete(WorkspaceInvitationModel))
            await session.execute(delete(WorkspaceMemberModel))
            await session.execute(delete(WorkspaceModel))
            await session.execute(delete(WorkspaceInvitationModel))
            await session.execute(delete(WorkspaceMemberModel))
            await session.execute(delete(WorkspaceModel))
            await session.execute(delete(IdentityActionOutboxModel))
            await session.execute(delete(UserModel))
            await session.execute(delete(RegistrationAllowlistModel))
            session.add(
                RegistrationAllowlistModel(
                    normalized_email="owner@example.com", is_active=True
                )
            )
            await session.commit()
            user = await SqlAlchemyUserRepository(session).introspect(
                IntrospectionRequest(
                    identity_uid="workspace-integration-owner",
                    email="owner@example.com",
                    email_verified=True,
                )
            )
            repository = SqlAlchemyWorkspaceRepository(session)
            workspace = await repository.create(
                user.user_id, WorkspaceCreateRequest(name="  Family finances  ")
            )

            assert workspace.name == "Family finances"
            assert workspace.is_administrator is True
            assert [
                item.id for item in await repository.list_for_user(user.user_id)
            ] == [workspace.id]
            assert await repository.get(user.user_id, workspace.id) == workspace

            archived = await repository.archive(user.user_id, workspace.id)
            assert archived.status == "ARCHIVED"
            assert archived.name == "Family finances"
            assert await repository.list_for_user(user.user_id) == []
            with pytest.raises(LookupError, match="WORKSPACE_NOT_FOUND"):
                await repository.get(user.user_id + 999, workspace.id)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_invitation_requires_matching_verified_email_and_is_single_use() -> None:
    """Invitations normalize email and cannot be accepted twice."""
    engine = create_async_engine(os.environ["PF_SVC_USER_DATABASE_URL"])
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(delete(WorkspaceInvitationModel))
            await session.execute(delete(WorkspaceMemberModel))
            await session.execute(delete(WorkspaceModel))
            await session.execute(delete(WorkspaceInvitationModel))
            await session.execute(delete(WorkspaceMemberModel))
            await session.execute(delete(WorkspaceModel))
            await session.execute(delete(IdentityActionOutboxModel))
            await session.execute(delete(UserModel))
            await session.execute(delete(RegistrationAllowlistModel))
            session.add_all(
                [
                    RegistrationAllowlistModel(
                        normalized_email="owner@example.com", is_active=True
                    ),
                    RegistrationAllowlistModel(
                        normalized_email="invitee@example.com", is_active=True
                    ),
                ]
            )
            await session.commit()
            users = SqlAlchemyUserRepository(session)
            owner = await users.introspect(
                IntrospectionRequest(
                    identity_uid="invite-owner",
                    email="owner@example.com",
                    email_verified=True,
                )
            )
            invitee = await users.introspect(
                IntrospectionRequest(
                    identity_uid="invite-target",
                    email="invitee@example.com",
                    email_verified=True,
                )
            )
            workspace = await SqlAlchemyWorkspaceRepository(session).create(
                owner.user_id, WorkspaceCreateRequest(name="Invitations")
            )
            repository = SqlAlchemyInvitationRepository(session)
            invitation = await repository.create(
                owner.user_id,
                workspace.id,
                InvitationCreateRequest(email=" Invitee@Example.COM "),
            )
            assert invitation.normalized_email == "invitee@example.com"
            with pytest.raises(LookupError, match="INVITATION_NOT_FOUND"):
                await repository.accept(
                    invitee.user_id,
                    InvitationAcceptRequest(
                        token=invitation.token,
                        email="other@example.com",
                        email_verified=True,
                    ),
                )
            assert (
                await repository.accept(
                    invitee.user_id,
                    InvitationAcceptRequest(
                        token=invitation.token,
                        email="invitee@example.com",
                        email_verified=True,
                    ),
                )
                == workspace.id
            )
            with pytest.raises(LookupError, match="INVITATION_NOT_FOUND"):
                await repository.accept(
                    invitee.user_id,
                    InvitationAcceptRequest(
                        token=invitation.token,
                        email="invitee@example.com",
                        email_verified=True,
                    ),
                )
    finally:
        await engine.dispose()


class FakeIdentityPlatformClient:
    """Deterministic Identity Platform fake for worker integration tests."""

    def __init__(self, fail_once: bool = False) -> None:
        """Configure whether the first disable operation should fail."""
        self.fail_once = fail_once
        self.disabled: list[str] = []
        self.revoked: list[str] = []

    def disable_user(self, identity_uid: str) -> None:
        """Record a disable operation or raise the configured transient failure."""
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("temporary identity outage")
        self.disabled.append(identity_uid)

    def revoke_refresh_tokens(self, identity_uid: str) -> None:
        """Record a refresh-token revocation."""
        self.revoked.append(identity_uid)


@pytest.mark.asyncio
async def test_outbox_worker_retries_failed_identity_actions() -> None:
    """Worker retries failures and completes both identity actions."""
    engine = create_async_engine(os.environ["PF_SVC_USER_DATABASE_URL"])
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(delete(WorkspaceInvitationModel))
            await session.execute(delete(WorkspaceMemberModel))
            await session.execute(delete(WorkspaceModel))
            await session.execute(delete(IdentityActionOutboxModel))
            await session.execute(delete(UserModel))
            await session.execute(delete(RegistrationAllowlistModel))
            session.add(
                RegistrationAllowlistModel(
                    normalized_email="worker@example.com", is_active=True
                )
            )
            await session.commit()
            user = await SqlAlchemyUserRepository(session).introspect(
                IntrospectionRequest(
                    identity_uid="outbox-worker-user",
                    email="worker@example.com",
                    email_verified=True,
                )
            )
            session.add_all(
                [
                    IdentityActionOutboxModel(
                        user_id=user.user_id,
                        action_type="DISABLE_IDENTITY",
                        idempotency_key="test-disable-worker",
                        available_at=datetime.now(UTC),
                    ),
                    IdentityActionOutboxModel(
                        user_id=user.user_id,
                        action_type="REVOKE_REFRESH_TOKENS",
                        idempotency_key="test-revoke-worker",
                        available_at=datetime.now(UTC),
                    ),
                ]
            )
            await session.commit()
            fake = FakeIdentityPlatformClient(fail_once=True)
            assert await process_batch(session, fake, 10) == 1
            failed = list(
                await session.scalars(
                    select(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.status == "FAILED"
                    )
                )
            )
            assert len(failed) == 1
            failed[0].available_at = datetime.now(UTC)
            await session.commit()
            assert await process_batch(session, fake, 10) == 1
            statuses = set(
                await session.scalars(select(IdentityActionOutboxModel.status))
            )
            assert statuses == {"COMPLETED"}
            assert fake.disabled == ["outbox-worker-user"]
            assert fake.revoked == ["outbox-worker-user"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_outbox_workers_claim_one_action_once() -> None:
    """Concurrent workers claim one pending action without duplicate processing."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_uid = "outbox-concurrency-user"
    idempotency_key = "test-concurrency-disable"

    try:
        async with session_factory() as session:
            await session.execute(
                delete(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.idempotency_key == idempotency_key
                )
            )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid == identity_uid)
            )
            user = UserModel(
                identity_uid=identity_uid,
                email="outbox-concurrency@example.com",
                status="ACTIVE",
            )
            session.add(user)
            await session.flush()
            session.add(
                IdentityActionOutboxModel(
                    user_id=user.id,
                    action_type="DISABLE_IDENTITY",
                    idempotency_key=idempotency_key,
                    available_at=datetime.now(UTC),
                )
            )
            await session.commit()

        async def run_worker() -> tuple[int, FakeIdentityPlatformClient]:
            async with session_factory() as session:
                client = FakeIdentityPlatformClient()
                processed = await process_batch(session, client, 10)
                return processed, client

        results = await asyncio.gather(run_worker(), run_worker())
        assert sorted(result[0] for result in results) == [0, 1]
        assert sum(len(result[1].disabled) for result in results) == 1

        async with session_factory() as session:
            action = await session.scalar(
                select(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.idempotency_key == idempotency_key
                )
            )
            assert action is not None
            assert action.status == "COMPLETED"
    finally:
        async with session_factory() as session:
            await session.execute(
                delete(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.idempotency_key == idempotency_key
                )
            )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid == identity_uid)
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_emergency_disable_transfers_admin_across_workspaces() -> None:
    """Emergency disable transfers ownership in every affected workspace."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_uids = (
        "emergency-target-user",
        "emergency-successor-user",
        "emergency-other-user",
    )
    workspace_names = ("Emergency workspace A", "Emergency workspace B")

    try:
        async with session_factory() as session:
            await session.execute(
                delete(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id.in_(
                        select(WorkspaceModel.id).where(
                            WorkspaceModel.name.in_(workspace_names)
                        )
                    )
                )
            )
            await session.execute(
                delete(WorkspaceModel).where(WorkspaceModel.name.in_(workspace_names))
            )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid.in_(identity_uids))
            )
            users = [
                UserModel(identity_uid=uid, email=f"{uid}@example.com", status="ACTIVE")
                for uid in identity_uids
            ]
            session.add_all(users)
            await session.flush()
            workspaces = [
                WorkspaceModel(name=name, status="ACTIVE", created_by=users[0].id)
                for name in workspace_names
            ]
            session.add_all(workspaces)
            await session.flush()
            session.add_all(
                [
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=users[0].id,
                        is_administrator=True,
                    )
                    for workspace in workspaces
                ]
                + [
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=user.id,
                        is_administrator=False,
                    )
                    for workspace in workspaces
                    for user in users[1:]
                ]
            )
            await session.commit()
            target_id, successor_id, _ = (user.id for user in users)
            workspace_ids = [workspace.id for workspace in workspaces]

            changed = await emergency_disable(
                session,
                target_id,
                {workspace_id: successor_id for workspace_id in workspace_ids},
            )

            target = await session.scalar(
                select(UserModel).where(UserModel.id == target_id)
            )
            successor_memberships = list(
                await session.scalars(
                    select(WorkspaceMemberModel).where(
                        WorkspaceMemberModel.user_id == successor_id,
                        WorkspaceMemberModel.workspace_id.in_(workspace_ids),
                        WorkspaceMemberModel.left_at.is_(None),
                    )
                )
            )
            actions = list(
                await session.scalars(
                    select(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.user_id == target_id
                    )
                )
            )
            assert sorted(changed) == sorted(workspace_ids)
            assert target is not None and target.status == "DISABLED"
            assert len(successor_memberships) == 2
            assert all(member.is_administrator for member in successor_memberships)
            assert {action.action_type for action in actions} == {
                "DISABLE_IDENTITY",
                "REVOKE_REFRESH_TOKENS",
            }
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
                    select(UserModel).where(UserModel.identity_uid.in_(identity_uids))
                )
            )
            for user in users:
                await session.execute(
                    delete(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.user_id == user.id
                    )
                )
                await session.delete(user)
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_emergency_disable_validates_successors_and_archives_sole_member() -> (
    None
):
    """Emergency disable validates successors and archives a sole-member workspace."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_uids = (
        "emergency-validation-target",
        "emergency-validation-successor",
        "emergency-validation-inactive",
        "emergency-validation-outsider",
    )
    workspace_names = (
        "Emergency validation shared workspace",
        "Emergency validation sole workspace",
    )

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
                delete(UserModel).where(UserModel.identity_uid.in_(identity_uids))
            )
            users = [
                UserModel(identity_uid=uid, email=f"{uid}@example.com", status="ACTIVE")
                for uid in identity_uids
            ]
            users[2].status = "DISABLED"
            session.add_all(users)
            await session.flush()
            shared, sole = [
                WorkspaceModel(name=name, status="ACTIVE", created_by=users[0].id)
                for name in workspace_names
            ]
            session.add_all([shared, sole])
            await session.flush()
            session.add_all(
                [
                    WorkspaceMemberModel(
                        workspace_id=shared.id,
                        user_id=users[0].id,
                        is_administrator=True,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=shared.id,
                        user_id=users[1].id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=shared.id,
                        user_id=users[2].id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=sole.id, user_id=users[0].id, is_administrator=True
                    ),
                ]
            )
            await session.commit()
            target_id, successor_id, inactive_id, outsider_id = (
                user.id for user in users
            )
            shared_id, sole_id = shared.id, sole.id

            for successor_map, error_code in (
                ({}, "SUCCESSOR_REQUIRED"),
                ({shared_id: inactive_id}, "SUCCESSOR_NOT_ACTIVE"),
                ({shared_id: outsider_id}, "SUCCESSOR_NOT_MEMBER"),
            ):
                with pytest.raises(ValueError, match=error_code):
                    await emergency_disable(session, target_id, successor_map)
                await session.rollback()

            changed = await emergency_disable(
                session, target_id, {shared_id: successor_id}
            )
            shared_row = await session.scalar(
                select(WorkspaceModel).where(WorkspaceModel.id == shared_id)
            )
            sole_row = await session.scalar(
                select(WorkspaceModel).where(WorkspaceModel.id == sole_id)
            )
            target = await session.scalar(
                select(UserModel).where(UserModel.id == target_id)
            )
            successor = await session.scalar(
                select(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id == shared_id,
                    WorkspaceMemberModel.user_id == successor_id,
                    WorkspaceMemberModel.left_at.is_(None),
                )
            )
            assert sorted(changed) == sorted([shared_id, sole_id])
            assert shared_row is not None and shared_row.status == "ACTIVE"
            assert sole_row is not None and sole_row.status == "ARCHIVED"
            assert target is not None and target.status == "DISABLED"
            assert successor is not None and successor.is_administrator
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
                    select(UserModel).where(UserModel.identity_uid.in_(identity_uids))
                )
            )
            for user in users:
                await session.execute(
                    delete(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.user_id == user.id
                    )
                )
                await session.delete(user)
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_self_deactivation_preserves_membership_and_rejects_sole_admin() -> None:
    """Self-deactivation leaves ownership intact and rejects sole admins."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_uids = (
        "self-member-user",
        "self-member-admin",
        "self-admin-user",
        "self-admin-other",
    )
    workspace_names = (
        "Self-deactivation member workspace",
        "Self-deactivation admin workspace A",
        "Self-deactivation admin workspace B",
    )

    try:
        async with session_factory() as session:
            await session.execute(
                delete(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id.in_(
                        select(WorkspaceModel.id).where(
                            WorkspaceModel.name.in_(workspace_names)
                        )
                    )
                )
            )
            await session.execute(
                delete(WorkspaceModel).where(WorkspaceModel.name.in_(workspace_names))
            )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid.in_(identity_uids))
            )
            users = [
                UserModel(identity_uid=uid, email=f"{uid}@example.com", status="ACTIVE")
                for uid in identity_uids
            ]
            session.add_all(users)
            await session.flush()
            workspaces = [
                WorkspaceModel(name=name, status="ACTIVE", created_by=users[1].id)
                for name in workspace_names
            ]
            session.add_all(workspaces)
            await session.flush()
            member_workspace, admin_workspace_a, admin_workspace_b = workspaces
            session.add_all(
                [
                    WorkspaceMemberModel(
                        workspace_id=member_workspace.id,
                        user_id=users[0].id,
                        is_administrator=False,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=member_workspace.id,
                        user_id=users[1].id,
                        is_administrator=True,
                    ),
                ]
                + [
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=users[2].id,
                        is_administrator=True,
                    )
                    for workspace in (admin_workspace_a, admin_workspace_b)
                ]
            )
            session.add_all(
                [
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=users[3].id,
                        is_administrator=False,
                    )
                    for workspace in (admin_workspace_a, admin_workspace_b)
                ]
            )
            await session.commit()
            member_user_id, _, admin_user_id, _ = (user.id for user in users)
            admin_workspace_ids = [admin_workspace_a.id, admin_workspace_b.id]

            await SqlAlchemyUserRepository(session).deactivate_self(member_user_id)
            member_user = await session.scalar(
                select(UserModel).where(UserModel.id == member_user_id)
            )
            remaining_member = await session.scalar(
                select(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id == member_workspace.id,
                    WorkspaceMemberModel.user_id == users[1].id,
                    WorkspaceMemberModel.left_at.is_(None),
                )
            )
            assert member_user is not None and member_user.status == "DISABLED"
            assert remaining_member is not None and remaining_member.is_administrator

            with pytest.raises(
                PermissionError, match="WORKSPACE_ADMIN_TRANSFER_REQUIRED"
            ):
                await SqlAlchemyUserRepository(session).deactivate_self(admin_user_id)
            admin_user = await session.scalar(
                select(UserModel).where(UserModel.id == admin_user_id)
            )
            active_admin_memberships = list(
                await session.scalars(
                    select(WorkspaceMemberModel).where(
                        WorkspaceMemberModel.user_id == admin_user_id,
                        WorkspaceMemberModel.workspace_id.in_(admin_workspace_ids),
                        WorkspaceMemberModel.left_at.is_(None),
                    )
                )
            )
            assert admin_user is not None and admin_user.status == "ACTIVE"
            assert len(active_admin_memberships) == 2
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
                    select(UserModel).where(UserModel.identity_uid.in_(identity_uids))
                )
            )
            for user in users:
                await session.execute(
                    delete(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.user_id == user.id
                    )
                )
                await session.delete(user)
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_membership_changes_preserve_workspace_invariants() -> None:
    """Concurrent admin/member changes preserve one member and one administrator."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_uids = (
        "workspace-race-admin-a",
        "workspace-race-admin-b",
        "workspace-race-member",
    )
    workspace_name = "Concurrent workspace invariant test"

    try:
        async with session_factory() as session:
            await session.execute(
                delete(WorkspaceInvitationModel).where(
                    WorkspaceInvitationModel.workspace_id.in_(
                        select(WorkspaceModel.id).where(
                            WorkspaceModel.name == workspace_name
                        )
                    )
                )
            )
            await session.execute(
                delete(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id.in_(
                        select(WorkspaceModel.id).where(
                            WorkspaceModel.name == workspace_name
                        )
                    )
                )
            )
            await session.execute(
                delete(WorkspaceModel).where(WorkspaceModel.name == workspace_name)
            )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid.in_(identity_uids))
            )
            users = [
                UserModel(identity_uid=uid, email=f"{uid}@example.com", status="ACTIVE")
                for uid in identity_uids
            ]
            session.add_all(users)
            await session.flush()
            workspace = WorkspaceModel(
                name=workspace_name, status="ACTIVE", created_by=users[0].id
            )
            session.add(workspace)
            await session.flush()
            session.add_all(
                [
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=users[0].id,
                        is_administrator=True,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=users[1].id,
                        is_administrator=True,
                    ),
                    WorkspaceMemberModel(
                        workspace_id=workspace.id,
                        user_id=users[2].id,
                        is_administrator=False,
                    ),
                ]
            )
            await session.commit()
            workspace_id = workspace.id
            user_a, user_b, user_member = (user.id for user in users)

        async def demote_admin():
            async with session_factory() as session:
                return await SqlAlchemyWorkspaceRepository(session).demote(
                    user_a, workspace_id, user_b
                )

        async def remove_member():
            async with session_factory() as session:
                return await SqlAlchemyWorkspaceRepository(session).remove(
                    user_b, workspace_id, user_member
                )

        results = await asyncio.gather(
            demote_admin(), remove_member(), return_exceptions=True
        )
        assert all(
            result is None or isinstance(result, PermissionError) for result in results
        )

        async with session_factory() as session:
            members = list(
                await session.scalars(
                    select(WorkspaceMemberModel).where(
                        WorkspaceMemberModel.workspace_id == workspace_id,
                        WorkspaceMemberModel.left_at.is_(None),
                    )
                )
            )
            assert members
            assert any(member.is_administrator for member in members)
    finally:
        async with session_factory() as session:
            workspace = await session.scalar(
                select(WorkspaceModel).where(WorkspaceModel.name == workspace_name)
            )
            if workspace is not None:
                await session.execute(
                    delete(WorkspaceMemberModel).where(
                        WorkspaceMemberModel.workspace_id == workspace.id
                    )
                )
                await session.execute(
                    delete(WorkspaceInvitationModel).where(
                        WorkspaceInvitationModel.workspace_id == workspace.id
                    )
                )
                await session.delete(workspace)
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid.in_(identity_uids))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_self_deactivation_disables_user_and_enqueues_actions() -> None:
    """Self-deactivation preserves ownership while creating durable outbox actions."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    identity_uid = "self-deactivation-user"
    idempotency_keys = (
        "disable:self-deactivation-user",
        "revoke-refresh:self-deactivation-user",
    )

    try:
        async with session_factory() as session:
            await session.execute(
                delete(IdentityActionOutboxModel).where(
                    IdentityActionOutboxModel.idempotency_key.in_(idempotency_keys)
                )
            )
            await session.execute(
                delete(UserModel).where(UserModel.identity_uid == identity_uid)
            )
            user = UserModel(
                identity_uid=identity_uid,
                email="self-deactivation@example.com",
                status="ACTIVE",
            )
            session.add(user)
            await session.commit()
            user_id = user.id

            await SqlAlchemyUserRepository(session).deactivate_self(user_id)

            refreshed = await session.scalar(
                select(UserModel).where(UserModel.id == user_id)
            )
            actions = list(
                await session.scalars(
                    select(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.user_id == user_id
                    )
                )
            )
            assert refreshed is not None
            assert refreshed.status == "DISABLED"
            assert {action.action_type for action in actions} == {
                "DISABLE_IDENTITY",
                "REVOKE_REFRESH_TOKENS",
            }
    finally:
        async with session_factory() as session:
            user = await session.scalar(
                select(UserModel).where(UserModel.identity_uid == identity_uid)
            )
            if user is not None:
                await session.execute(
                    delete(IdentityActionOutboxModel).where(
                        IdentityActionOutboxModel.user_id == user.id
                    )
                )
                await session.delete(user)
                await session.commit()
        await engine.dispose()
