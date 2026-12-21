from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256

from sqlalchemy import case, select, text
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.orm import Session

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.memory import (
    ExperienceDraft,
    ExperienceScopeType,
    TroubleshootingExperience,
)


@asynccontextmanager
async def lock_experience_scope(project_id: str, scope_type: str, scope_key: str) -> AsyncIterator[None]:
    """同一数据库内，串行执行同一项目和作用域的经验匹配与写入。"""
    engine = get_engine()
    parts = (engine.url.database, project_id.casefold(), scope_type.casefold(), scope_key.casefold())
    lock_name = sha256(json.dumps(parts).encode()).hexdigest()

    def acquire():
        connection = engine.connect()
        try:
            # 独立连接持有命名锁，关闭连接时释放。匹配模型运行期间让出连接池位置。
            connection.detach()
            result = connection.scalar(text("SELECT GET_LOCK(:name, 60)"), {"name": lock_name})
            if result != 1:
                raise TimeoutError("等待排查经验作用域锁超时")
            return connection
        except BaseException:
            connection.close()
            raise

    acquiring = asyncio.create_task(asyncio.to_thread(acquire))
    try:
        connection = await asyncio.shield(acquiring)
    except asyncio.CancelledError:
        # 等待期间被取消时，后台线程仍可能拿到锁，拿到后立即关闭。
        try:
            connection = await acquiring
        except Exception:
            pass
        else:
            await asyncio.to_thread(connection.close)
        raise
    try:
        yield
    finally:
        await asyncio.to_thread(connection.close)


async def procedure_exists(
    project_id: str, scope_type: str, scope_key: str, procedure_key: str,
) -> bool:
    query = select(TroubleshootingExperience.id).filter_by(
        project_id=project_id, scope_type=scope_type, scope_key=scope_key, procedure_key=procedure_key,
    )

    def load() -> bool:
        with Session(get_engine()) as session:
            return session.scalar(query) is not None

    return await asyncio.to_thread(load)


def _merge_evidence(
    previous: list[dict[str, str]], incoming: list[dict[str, str]],
) -> list[dict[str, str]]:
    merged: dict[tuple[str, str], dict[str, str]] = {}
    for item in (*previous, *incoming):
        merged.setdefault((item["type"], item["ref"]), item)
    return list(merged.values())


async def upsert_experience(
    project_id: str,
    procedure_key: str,
    draft: ExperienceDraft,
    *,
    verified_at: datetime | None = None,
) -> TroubleshootingExperience:
    """按已匹配的方法标识新增或更新经验。verified_at 由业务层核对证据后传入。"""
    procedure_key = procedure_key.strip().lower()
    if not 1 <= len(procedure_key) <= 128:
        raise ValueError("procedure_key 的长度须为 1 到 128 个字符")
    if verified_at is not None and verified_at.tzinfo is not None:
        verified_at = verified_at.astimezone(timezone.utc).replace(tzinfo=None)

    table = TroubleshootingExperience.__table__
    key = {
        "project_id": project_id,
        "scope_type": draft.scope_type,
        "scope_key": draft.scope_key,
        "procedure_key": procedure_key,
    }
    payload = draft.model_dump(mode="json", exclude_none=True, exclude={"scope_type", "scope_key"})
    payload["evidence"] = _merge_evidence([], payload["evidence"])
    payload["failed_attempts"] = list(dict.fromkeys(payload["failed_attempts"]))
    status = "active" if verified_at is not None else "pending"

    # 利用唯一索引处理并发首次写入，命中已有记录时保留该行并在同一事务内合并。
    claim = insert(table).values(**key, **payload, status=status, last_verified_at=verified_at)
    claim = claim.on_duplicate_key_update(id=table.c.id)

    def save() -> TroubleshootingExperience:
        with Session(get_engine(), expire_on_commit=False) as session, session.begin():
            session.execute(claim)
            record = session.scalars(
                select(TroubleshootingExperience).filter_by(**key).with_for_update()
            ).one()

            # 草稿和较早的验证结果不能覆盖当前已验证的版本。
            if verified_at is None and record.status != "pending":
                return record
            if record.last_verified_at is not None and (
                verified_at is None or verified_at <= record.last_verified_at
            ):
                return record

            # 适用条件或步骤发生变化时，旧版本依据不作为新版本的验证证据。
            if record.trigger_condition == draft.trigger_condition and record.steps == payload["steps"]:
                evidence = _merge_evidence(record.evidence or [], payload["evidence"])
                failed_attempts = list(dict.fromkeys([
                    *(record.failed_attempts or []), *payload["failed_attempts"],
                ]))
            else:
                evidence = payload["evidence"]
                failed_attempts = payload["failed_attempts"]

            record.title = draft.title
            record.anomaly_key = record.anomaly_key or draft.anomaly_key
            record.trigger_condition = draft.trigger_condition
            record.steps = payload["steps"]
            record.evidence = evidence
            record.failed_attempts = failed_attempts
            record.status = status
            record.last_verified_at = verified_at
            session.flush()
            session.refresh(record)
            return record

    return await asyncio.to_thread(save)


async def find_candidates(
    project_id: str,
    scope_type: ExperienceScopeType,
    scope_key: str,
    *,
    anomaly_key: str | None = None,
    limit: int = 10,
) -> list[TroubleshootingExperience]:
    """查询同一项目和作用域内的去重候选，优先返回相同异常的经验。"""
    experience = TroubleshootingExperience
    query = select(experience).where(
        experience.project_id == project_id,
        experience.scope_type == scope_type,
        experience.scope_key == scope_key,
    )
    if anomaly_key is not None:
        query = query.order_by(case((experience.anomaly_key == anomaly_key, 0), else_=1))
    query = query.order_by(experience.last_verified_at.desc(), experience.id).limit(limit)

    def load() -> list[TroubleshootingExperience]:
        with Session(get_engine()) as session:
            return list(session.scalars(query))

    return await asyncio.to_thread(load)


async def list_active_summaries(project_id: str) -> list[dict[str, str | None]]:
    """只查询指定项目中可召回经验的摘要字段。"""
    experience = TroubleshootingExperience
    query = (
        select(
            experience.id.label("experience_id"), experience.title, experience.scope_type,
            experience.scope_key, experience.anomaly_key, experience.trigger_condition,
        )
        .where(experience.project_id == project_id, experience.status == "active")
        .order_by(experience.last_verified_at.desc(), experience.id)
    )

    def load() -> list[dict[str, str | None]]:
        with Session(get_engine()) as session:
            return [dict(row) for row in session.execute(query).mappings()]

    return await asyncio.to_thread(load)


async def get_active_experience(project_id: str, experience_id: str) -> TroubleshootingExperience | None:
    query = select(TroubleshootingExperience).filter_by(id=experience_id, project_id=project_id, status="active")

    def load() -> TroubleshootingExperience | None:
        with Session(get_engine()) as session:
            return session.scalars(query).one_or_none()

    return await asyncio.to_thread(load)
