"""持久化单个会话内的排查事件。"""

import asyncio
import json
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.memory import IncidentDraft, TroubleshootingIncident


async def get_for_turn(project_id: str, session_id: str, turn_id: str) -> TroubleshootingIncident | None:
    query = select(TroubleshootingIncident).filter_by(project_id=project_id, session_id=session_id).where(
        func.json_contains(TroubleshootingIncident.turn_ids, json.dumps(turn_id)) == 1,
    )

    def load() -> TroubleshootingIncident | None:
        with Session(get_engine()) as db:
            return db.scalars(query).one_or_none()

    return await asyncio.to_thread(load)


async def list_session(project_id: str, session_id: str) -> list[TroubleshootingIncident]:
    incident = TroubleshootingIncident
    query = (
        select(incident)
        .filter_by(project_id=project_id, session_id=session_id)
        .order_by(incident.updated_at.desc(), incident.id)
    )

    def load() -> list[TroubleshootingIncident]:
        with Session(get_engine()) as db:
            return list(db.scalars(query))

    return await asyncio.to_thread(load)


async def list_anomalies(project_id: str) -> dict[str, str]:
    incident = TroubleshootingIncident
    query = (
        select(incident.anomaly_key, func.min(incident.title))
        .where(incident.project_id == project_id, incident.anomaly_key.is_not(None))
        .group_by(incident.anomaly_key)
        .order_by(incident.anomaly_key)
    )

    def load() -> dict[str, str]:
        with Session(get_engine()) as db:
            return {key: title for key, title in db.execute(query)}

    return await asyncio.to_thread(load)


async def save_turn(
    project_id: str,
    session_id: str,
    turn_id: str,
    draft: IncidentDraft,
    evidence: list[dict[str, str]],
    previous: TroubleshootingIncident | None,
    signal: dict | None,
) -> TroubleshootingIncident:
    values = draft.model_dump(exclude={"evidence_refs"}) | {"evidence": evidence}
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    def save() -> TroubleshootingIncident:
        with Session(get_engine(), expire_on_commit=False) as db, db.begin():
            if previous is None:
                record = TroubleshootingIncident(
                    project_id=project_id, session_id=session_id, turn_ids=[turn_id],
                    created_at=now, updated_at=now,
                    resolved_at=now if draft.status == "resolved" else None,
                    **values,
                )
                db.add(record)
            else:
                query = select(TroubleshootingIncident).filter_by(
                    id=previous.id, project_id=project_id, session_id=session_id,
                ).with_for_update()
                record = db.scalars(query).one()
                if turn_id in record.turn_ids:
                    return record
                if record.revision != previous.revision:
                    raise RuntimeError("排查事件在总结期间已被更新")
                record.turn_ids = [*record.turn_ids, turn_id]
                if any(getattr(record, name) != value for name, value in values.items()):
                    for name, value in values.items():
                        setattr(record, name, value)
                    record.revision += 1
                    record.updated_at = now
                    if record.status == "resolved":
                        record.resolved_at = record.resolved_at or now
                    else:
                        record.resolved_at = None
            if signal is not None:
                record.experience_signals = (record.experience_signals or {}) | {turn_id: signal}
            db.flush()
            db.refresh(record)
            return record

    return await asyncio.to_thread(save)


async def complete_signal(incident: TroubleshootingIncident, turn_id: str, anomaly_key: str | None) -> None:
    def save() -> None:
        with Session(get_engine()) as db, db.begin():
            record = db.get(TroubleshootingIncident, incident.id, with_for_update=True)
            signals = record.experience_signals
            record.experience_signals = signals | {turn_id: signals[turn_id] | {"processed": True}}
            if anomaly_key and anomaly_key != record.anomaly_key and record.revision == incident.revision:
                record.anomaly_key = anomaly_key
                record.revision += 1

    await asyncio.to_thread(save)
