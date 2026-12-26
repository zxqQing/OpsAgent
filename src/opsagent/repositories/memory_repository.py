import asyncio
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import ColumnElement, Select, and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.memory import GlobalMemoryDecision, GlobalMemoryType, Memory, MemoryDraft, MemoryType
from src.opsagent.schemas.project import Project


class GlobalMemoryConflict(RuntimeError):
    """反思期间全局记忆发生了并发变化。"""


def _project_memories(project_id: str) -> Select[tuple[Memory]]:
    return select(Memory).where(Memory.project_id == project_id, Memory.type == "troubleshooting")


def _global_memory_scope() -> ColumnElement[bool]:
    return and_(Memory.project_id.is_(None), Memory.type.in_(("tool", "preference")))


def _visible_memory_scope(project_id: str) -> ColumnElement[bool]:
    return or_(
        and_(Memory.type == "troubleshooting", Memory.project_id == project_id),
        _global_memory_scope(),
    )


def list_memory_summaries(
    project_id: str, *, include_trigger_condition: bool = False,
) -> dict[MemoryType, list[dict[str, str | None]]]:
    """读取当前项目与全局可用记忆的索引字段。"""
    columns = [Memory.type, Memory.id, Memory.title, Memory.summary]
    if include_trigger_condition:
        columns.append(Memory.trigger_condition)
    query = (
        select(*columns)
        .where(_visible_memory_scope(project_id))
        .order_by(Memory.updated_at.desc(), Memory.id)
    )
    summaries: dict[MemoryType, list[dict[str, str | None]]] = {
        "troubleshooting": [], "tool": [], "preference": [],
    }
    with Session(get_engine()) as db:
        for row in db.execute(query).mappings():
            summary = dict(row)
            memory_type = summary.pop("type")
            summaries[memory_type].append(summary)
    return summaries


async def get_visible_memory(project_id: str, memory_id: str) -> dict | None:
    """按 ID 读取当前项目有权访问的记忆正文。"""
    query = select(
        Memory.id, Memory.type, Memory.title, Memory.summary, Memory.trigger_condition, Memory.content,
    ).where(_visible_memory_scope(project_id), Memory.id == memory_id)

    def load() -> dict | None:
        with Session(get_engine()) as db:
            row = db.execute(query).mappings().one_or_none()
            return dict(row) if row is not None else None

    return await asyncio.to_thread(load)


def list_global_memory_contents() -> dict[GlobalMemoryType, str]:
    query = (
        select(Memory.type, Memory.content)
        .where(_global_memory_scope())
        .order_by(Memory.updated_at.desc(), Memory.id)
    )
    contents: dict[GlobalMemoryType, str] = {}
    with Session(get_engine()) as db:
        for memory_type, content in db.execute(query):
            contents.setdefault(memory_type, content)
    return contents


async def list_global_memory_versions() -> dict[str, datetime]:
    query = select(Memory.id, Memory.updated_at).where(_global_memory_scope())

    def load() -> dict[str, datetime]:
        with Session(get_engine()) as db:
            return {memory_id: updated_at for memory_id, updated_at in db.execute(query)}

    return await asyncio.to_thread(load)


async def save_global_memories(
    session_id: str, decisions: list[GlobalMemoryDecision], versions: dict[str, datetime],
) -> None:
    """按全局类型保存单条记忆，拒绝通过旧草稿覆盖并发更新。"""
    def save() -> None:
        with Session(get_engine()) as db, db.begin():
            for decision in sorted(decisions, key=lambda item: item.type):
                query = select(Memory).where(Memory.type == decision.type, Memory.project_id.is_(None))
                fields = decision.draft.model_dump()
                if decision.action == "create":
                    existing = db.scalars(query).one_or_none()
                    if existing is not None:
                        if all(getattr(existing, key) == value for key, value in fields.items()):
                            continue
                        raise GlobalMemoryConflict(f"全局 {decision.type} 记忆已存在，请读取正文后重新合并")

                    # 每种类型使用同一个主键，保证并发首次写入也只创建一条。
                    new_id = str(uuid5(NAMESPACE_URL, f"opsagent:global-memory:{decision.type}"))
                    db.add(Memory(
                        id=new_id, project_id=None, type=decision.type, session_id=session_id, **fields,
                    ))
                    try:
                        db.flush()
                    except IntegrityError as error:
                        if error.orig.args[:1] != (1062,):  # MySQL duplicate key
                            raise
                        raise GlobalMemoryConflict(f"全局 {decision.type} 记忆已被其他会话创建") from error
                    continue

                existing = db.scalars(query.with_for_update()).one_or_none()
                if existing is None or existing.id != decision.memory_id:
                    raise ValueError("目标记忆不存在或不属于指定的全局记忆类型")
                if all(getattr(existing, key) == value for key, value in fields.items()):
                    continue
                if versions.get(existing.id) != existing.updated_at:
                    raise GlobalMemoryConflict(f"全局 {decision.type} 记忆已被其他会话更新")
                for key, value in fields.items():
                    setattr(existing, key, value)

    await asyncio.to_thread(save)


async def require_project_memory(project_id: str, memory_id: str) -> None:
    def check() -> None:
        with Session(get_engine()) as db:
            query = _project_memories(project_id).where(Memory.id == memory_id).with_only_columns(Memory.id)
            if db.scalar(query) is None:
                raise ValueError("目标记忆不属于当前项目，或已经不存在")

    await asyncio.to_thread(check)


async def create_project_memory(
    project_id: str,
    session_id: str,
    draft: MemoryDraft,
    *,
    new_id: str,
    linked_id: str | None = None,
) -> str:
    """在项目内检索重复经验并返回实际使用的记忆 ID。"""
    def save() -> str:
        with Session(get_engine()) as db, db.begin():
            # 现有项目行用于串行化同一项目内的查重和新增。
            if db.scalar(select(Project.id).where(Project.id == project_id).with_for_update()) is None:
                raise ValueError("项目不存在")

            query = _project_memories(project_id).with_for_update()
            if db.scalar(query.where(Memory.id == new_id)) is not None:
                return new_id

            if linked_id is not None:
                existing = db.scalar(query.where(Memory.id == linked_id))
                if existing is None:
                    raise ValueError("暂存关联的记忆不属于当前项目，或已经不存在")
            else:
                existing = db.scalar(
                    query.where(or_(
                        and_(Memory.summary == draft.summary, Memory.content == draft.content),
                        and_(
                            Memory.title == draft.title,
                            Memory.summary == draft.summary,
                            Memory.trigger_condition == draft.trigger_condition,
                        ),
                    ))
                    .order_by(Memory.created_at, Memory.id)
                    .limit(1)
                )
            if existing is not None:
                # create 草稿可能只覆盖本轮新增的材料，合并时保留原文。
                if draft.content not in existing.content:
                    if existing.content in draft.content:
                        existing.content = draft.content
                    else:
                        existing.content += f"\n\n## 补充排查记录\n\n{draft.content}"
                return existing.id

            db.add(Memory(
                id=new_id, project_id=project_id, type="troubleshooting", session_id=session_id,
                **draft.model_dump(),
            ))
            return new_id

    return await asyncio.to_thread(save)


async def update_project_memory(project_id: str, memory_id: str, draft: MemoryDraft) -> None:
    def save() -> None:
        with Session(get_engine()) as db, db.begin():
            query = _project_memories(project_id).where(Memory.id == memory_id).with_for_update()
            existing = db.scalar(query)
            if existing is None:
                raise ValueError("目标记忆不属于当前项目，或已经不存在")
            for field, value in draft.model_dump().items():
                setattr(existing, field, value)

    await asyncio.to_thread(save)
