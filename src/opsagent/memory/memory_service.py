import asyncio
import json
import logging
from datetime import datetime
from html import escape
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakValueDictionary

from agentscope.message import UserMsg
from pydantic import BaseModel, ConfigDict

from src.opsagent.agent.operation.reflect_agent import load_reflect_agent
from src.opsagent.config.redis import get_redis_client
from src.opsagent.memory.trajectory import build_trajectory
from src.opsagent.repositories import memory_repository
from src.opsagent.schemas.memory import GlobalMemoryDecision, MemoryDraft, ReflectionResult
from src.opsagent.schemas.session import ChatTurn, SessionKey
from src.opsagent.session.session_service import load_session_state
from src.opsagent.tools.redaction import redact

logger = logging.getLogger(__name__)
_reflection_tasks: set[asyncio.Task[None]] = set()
_session_locks: WeakValueDictionary[SessionKey, asyncio.Lock] = WeakValueDictionary()


def get_global_memory() -> str:
    """读取全局记忆正文并组装主诊断 Agent 的提示词前缀。"""
    contents = memory_repository.list_global_memory_contents()
    if not contents:
        return ""

    preference_text = escape(redact(contents.get("preference", "")), quote=False)
    tool_text = escape(redact(contents.get("tool", "")), quote=False)
    return f"<用户偏好>\n{preference_text}\n</用户偏好>\n<工具>\n{tool_text}\n</工具>\n\n"


def schedule_reflection(project_id: str, session_id: str, turn_id: str) -> None:
    """后台反思已归档的轮次，同一会话按投递顺序执行。"""
    lock = _session_locks.setdefault((project_id, session_id), asyncio.Lock())

    async def run() -> None:
        async with lock:
            try:
                await reflect_memory(project_id, session_id, turn_id)
            except Exception:
                logger.exception("记忆反思失败 project_id=%s session_id=%s turn_id=%s", project_id, session_id, turn_id)

    task = asyncio.create_task(run())
    _reflection_tasks.add(task)
    task.add_done_callback(_reflection_tasks.discard)


async def drain_reflections(timeout: float) -> None:
    """关闭 Redis 前等待进程内的反思任务收尾，超时后取消。"""
    if not _reflection_tasks:
        return
    _, pending = await asyncio.wait(tuple(_reflection_tasks), timeout=timeout)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


class PendingIssueSummary(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    summary: str
    memory_id: str | None = None


async def reflect_memory(project_id: str, session_id: str, turn_id: str) -> None:
    reflection_input = await build_reflection_input(project_id, session_id, turn_id)
    if reflection_input is None:
        return

    versions = await memory_repository.list_global_memory_versions()
    result = await _generate_reflection(project_id, reflection_input)
    print(f"本轮总结结果decisions={result.decisions}, global_decisions={len(result.global_decisions)}")

    async def write_global() -> None:
        try:
            await apply_global_decisions(session_id, result.global_decisions, versions)
        except memory_repository.GlobalMemoryConflict:
            # 重新读取当前索引和正文，只重试全局写入，不重复应用项目决策。
            latest_versions = await memory_repository.list_global_memory_versions()
            latest_result = await _generate_reflection(project_id, reflection_input)
            await apply_global_decisions(session_id, latest_result.global_decisions, latest_versions)

    outcomes = await asyncio.gather(
        apply_reflection_result(project_id, session_id, turn_id, result),
        write_global(),
        return_exceptions=True,
    )
    errors = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    if errors:
        raise BaseExceptionGroup("应用记忆反思结果失败", errors)


async def _generate_reflection(project_id: str, reflection_input: str) -> ReflectionResult:
    agent = await asyncio.to_thread(load_reflect_agent, project_id)
    async with agent.model.client:
        reply = await agent.reply(
            UserMsg(name="user", content=reflection_input), structured_schema=ReflectionResult,
        )
    return ReflectionResult.model_validate(reply.structured_output)


async def apply_global_decisions(
    session_id: str, decisions: list[GlobalMemoryDecision], versions: dict[str, datetime],
) -> None:
    """直接写入跨项目记忆，无需更新 Redis 暂存。"""
    if not decisions:
        return
    redacted = [GlobalMemoryDecision.model_validate(redact(decision.model_dump())) for decision in decisions]
    await memory_repository.save_global_memories(session_id, redacted, versions)


async def apply_reflection_result(
    project_id: str, session_id: str, turn_id: str, result: ReflectionResult,
) -> None:
    """应用反思决策，并在长期记忆写入成功后更新对应暂存。"""
    if not result.decisions:
        return

    redis = get_redis_client()
    pending_key = f"memory:pending:{project_id}:{session_id}"
    for index, decision in enumerate(result.decisions):
        if decision.action == "skip" and decision.pending_action == "keep":
            continue

        identity = json.dumps((project_id, session_id, turn_id, decision.issue_id or index))
        issue_id = decision.issue_id or str(uuid5(NAMESPACE_URL, f"opsagent:issue:{identity}"))
        raw = await redis.hget(pending_key, issue_id)
        previous = PendingIssueSummary.model_validate_json(raw) if raw is not None else None
        linked_id = previous.memory_id if previous is not None else None
        if linked_id is not None and decision.memory_id not in (None, linked_id):
            raise ValueError("输出的 memory_id 与当前暂存问题关联的记忆不一致")
        memory_id = decision.memory_id or linked_id

        if decision.draft is not None:
            draft = MemoryDraft.model_validate(redact(decision.draft.model_dump()))
            if decision.action == "create":
                memory_id = await memory_repository.create_project_memory(
                    project_id, session_id, draft, linked_id=linked_id,
                    new_id=str(uuid5(NAMESPACE_URL, f"opsagent:memory:{identity}")),
                )
            elif memory_id is not None:
                await memory_repository.update_project_memory(project_id, memory_id, draft)
        elif decision.pending_action == "save" and memory_id and memory_id != linked_id:
            await memory_repository.require_project_memory(project_id, memory_id)

        if decision.pending_action == "save":
            pending = PendingIssueSummary(summary=redact(decision.pending_summary), memory_id=memory_id)
            await redis.hset(pending_key, issue_id, pending.model_dump_json())
        elif decision.pending_action == "clear":
            await redis.hdel(pending_key, issue_id)


async def build_reflection_input(project_id: str, session_id: str, turn_id: str) -> str | None:
    """组装本轮轨迹与会话暂存问题。"""
    # 1. 组装本轮反思输入（本轮对话、Redis 暂存摘要）。
    redis = get_redis_client()
    state = await load_session_state(project_id, session_id, redis=redis) or {}
    archived = next((item for item in state.get("chat_turns", []) if item["id"] == turn_id), None)
    if archived is None:
        return None

    turn = ChatTurn.model_validate(archived)
    if not turn.events:
        return None
    terminal = turn.events[-1]
    if terminal.name != "done" or terminal.data.get("reason") == "interrupted":
        return None

    # Hash 的字段名是 issue_id，字段值是包含 summary、memory_id 的 JSON 对象。
    pending = await redis.hgetall(f"memory:pending:{project_id}:{session_id}")
    pending_issues = []
    for issue_id, raw in pending.items():
        issue = PendingIssueSummary.model_validate_json(raw)
        pending_issues.append({
            "issue_id": issue_id,
            "summary": redact(issue.summary),
            "memory_id": issue.memory_id,
        })

    trajectory_text = json.dumps(build_trajectory(turn), ensure_ascii=False, indent=2)
    pending_text = json.dumps(pending_issues, ensure_ascii=False, indent=2)
    return (
        f"<本轮会话>\n{trajectory_text}\n</本轮会话>\n"
        f"<之前摘要>\n{pending_text}\n</之前摘要>"
    )

