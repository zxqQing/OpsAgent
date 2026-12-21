import asyncio
from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.session import SessionKey, SessionRecord, SessionSummary


async def upsert_session(
    key: SessionKey, title: str, created_at: datetime, updated_at: datetime,
) -> None:
    """首次写入会话摘要，后续只推进最近活动时间。"""
    statement = insert(SessionRecord).values(
        project_id=key[0],
        id=key[1],
        title=title,
        created_at=created_at.astimezone(timezone.utc).replace(tzinfo=None),
        updated_at=updated_at.astimezone(timezone.utc).replace(tzinfo=None),
    )
    statement = statement.on_duplicate_key_update(
        updated_at=func.greatest(SessionRecord.updated_at, statement.inserted.updated_at),
    )

    def save() -> None:
        with Session(get_engine()) as db, db.begin():
            db.execute(statement)

    await asyncio.to_thread(save)


async def touch_session(key: SessionKey, updated_at: datetime) -> None:
    def touch() -> None:
        with Session(get_engine()) as db, db.begin():
            db.execute(
                update(SessionRecord)
                .where(SessionRecord.project_id == key[0], SessionRecord.id == key[1])
                .values(updated_at=func.greatest(
                    SessionRecord.updated_at, updated_at.astimezone(timezone.utc).replace(tzinfo=None),
                ))
            )

    await asyncio.to_thread(touch)


def _summary(record: SessionRecord) -> SessionSummary:
    return SessionSummary(
        project_id=record.project_id,
        session_id=record.id,
        title=record.title,
        updated_at=record.updated_at.replace(tzinfo=timezone.utc),
    )


async def list_sessions(project_id: str | None) -> list[SessionSummary]:
    statement = select(SessionRecord).order_by(SessionRecord.updated_at.desc(), SessionRecord.id.desc())
    if project_id is None:
        statement = statement.order_by(SessionRecord.project_id).limit(5)
    else:
        statement = statement.where(SessionRecord.project_id == project_id)

    def load() -> list[SessionSummary]:
        with Session(get_engine()) as db:
            return [_summary(record) for record in db.scalars(statement)]

    return await asyncio.to_thread(load)


async def get_session_summary(key: SessionKey) -> SessionSummary | None:
    def load() -> SessionSummary | None:
        with Session(get_engine()) as db:
            record = db.get(SessionRecord, key)
            return _summary(record) if record is not None else None

    return await asyncio.to_thread(load)
