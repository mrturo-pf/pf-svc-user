"""Cloud Run Job entrypoint for Identity Platform outbox processing."""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from user_service.database import create_database_engine
from user_service.identity_platform import IdentityPlatformClient
from user_service.persistence import IdentityActionOutboxModel, UserModel

LOGGER = logging.getLogger(__name__)


async def process_batch(
    session: AsyncSession,
    identity_client: IdentityPlatformClient,
    batch_size: int,
) -> int:
    """Claim and process one bounded batch of pending outbox actions."""
    now = datetime.now(UTC)
    actions = list(
        await session.scalars(
            select(IdentityActionOutboxModel)
            .where(
                IdentityActionOutboxModel.status.in_(["PENDING", "FAILED"]),
                IdentityActionOutboxModel.available_at <= now,
            )
            .order_by(IdentityActionOutboxModel.id)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
    )
    if not actions:
        return 0
    for action in actions:
        action.status = "PROCESSING"
        action.attempts += 1
    await session.commit()

    processed = 0
    for action in actions:
        try:
            identity_uid = await session.scalar(
                select(UserModel.identity_uid).where(UserModel.id == action.user_id)
            )
            if identity_uid is None:
                raise LookupError("USER_NOT_FOUND")
            if action.action_type == "DISABLE_IDENTITY":
                identity_client.disable_user(identity_uid)
            elif action.action_type == "REVOKE_REFRESH_TOKENS":
                identity_client.revoke_refresh_tokens(identity_uid)
            else:
                raise ValueError(f"UNSUPPORTED_ACTION:{action.action_type}")
            action.status = "COMPLETED"
            action.processed_at = datetime.now(UTC)
            action.last_error = None
            processed += 1
        except Exception as error:  # noqa: BLE001
            action.status = "FAILED"
            action.available_at = datetime.now(UTC) + timedelta(minutes=5)
            action.last_error = str(error)[:1000]
            LOGGER.exception("Identity action failed", extra={"outbox_id": action.id})
        await session.commit()
    return processed


async def run() -> None:
    """Run bounded outbox processing for one Cloud Run Job invocation."""
    database_url = os.environ["PF_SVC_USER_DATABASE_URL"]
    project_id = os.environ["GOOGLE_CLOUD_PROJECT"]
    batch_size = int(os.getenv("PF_SVC_USER_OUTBOX_BATCH_SIZE", "50"))
    engine = create_database_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            client = IdentityPlatformClient(project_id)
            processed = await process_batch(session, client, batch_size)
            LOGGER.info(
                "Identity outbox batch completed", extra={"processed": processed}
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    asyncio.run(run())
