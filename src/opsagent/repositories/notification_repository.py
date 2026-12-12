from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.schedule import NotificationOutbox


DELIVERY_LEASE = timedelta(minutes=5)


def claim_due_notification() -> NotificationOutbox | None:
    with Session(get_engine(), expire_on_commit=False) as session, session.begin():
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        notification = session.scalar(
            select(NotificationOutbox)
            .where(NotificationOutbox.sent_at.is_(None), NotificationOutbox.available_at <= now)
            .order_by(NotificationOutbox.available_at, NotificationOutbox.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if notification is not None:
            notification.lease_token = str(uuid4())
            notification.available_at = now + DELIVERY_LEASE
            notification.attempts += 1
        return notification


def finish_delivery(notification: NotificationOutbox, *, error: str | None = None) -> bool:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if error is None:
        result = {"sent_at": now}
    else:
        delay = min(300, 5 * 2 ** min(notification.attempts - 1, 6))
        result = {"available_at": now + timedelta(seconds=delay)}

    with Session(get_engine()) as session, session.begin():
        updated = session.execute(
            update(NotificationOutbox)
            .where(
                NotificationOutbox.id == notification.id,
                NotificationOutbox.lease_token == notification.lease_token,
                NotificationOutbox.sent_at.is_(None),
            )
            .values(lease_token=None, last_error=error, **result)
        )
        return updated.rowcount == 1
