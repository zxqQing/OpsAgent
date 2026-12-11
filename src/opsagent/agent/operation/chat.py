import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing, nullcontext
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from agentscope.event import EventType, ReplyEndEvent, ExternalExecutionResultEvent
from agentscope.message import UserMsg, ToolResultBlock, TextBlock, ToolResultState
from agentscope.tool import AskUserMetadata, AskUserAnswer

from src.opsagent.agent.operation.agent import ApprovalRequest, agent_loop, load_agent, ExternalRequest
from src.opsagent.repositories import session_repository
from src.opsagent.runtime.steering import release_steering_queue, get_steering_queue, find_steering_queue
from src.opsagent.schemas.session import ApprovalRecord, SessionRun, ExternalRecord, ExternalAnswer
from src.opsagent.session import session_service
from src.opsagent.session.runtime_store import SessionStore
from src.opsagent.tools.background_tools import (
    BACKGROUND_PENDING_KEY,
    BackgroundTools,
    background_result_event,
)
from src.opsagent.tools.redaction import redact, redact_tool_input

logger = logging.getLogger(__name__)

APPROVAL_TIMEOUT_SECONDS = 300
EXTERNAL_TIMEOUT_SECONDS = 300
HEARTBEAT_SECONDS = 15


async def finish_turn(
    store: SessionStore, run: SessionRun, state: dict | None = None, error: str | None = None,
) -> None:
    key = run.trigger.key
    turn_id = run.turn.id
    steering = find_steering_queue(key, turn_id)
    lock = steering.lifecycle_lock if steering is not None else nullcontext()

    async with lock:
        completed_at = await store.finish(run, state, error)
        if completed_at is not None:
            await release_steering_queue(key, turn_id)

    if completed_at is not None:
        try:
            await session_repository.touch_session(key, completed_at)
        except Exception:
            logger.exception("更新会话活动时间失败")


async def park_approval(store: SessionStore, run: SessionRun, state: dict, request: ApprovalRequest) -> None:
    approval = ApprovalRecord(
        id=str(uuid4()), reply_id=request.reply_id, calls=request.calls,
        ai_decisions=request.ai_decisions,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=APPROVAL_TIMEOUT_SECONDS),
    )
    await store.park(run, state, approval, {
        "approval_id": approval.id,
        "reply_id": approval.reply_id,
        "tool_calls": [
            {"id": call.id, "name": call.name, "input": redact_tool_input(call.input)}
            for call in approval.human_calls
        ],
    })


async def park_external(store: SessionStore, run: SessionRun, state: dict, request: ExternalRequest) -> None:
    external = ExternalRecord(
        id=str(uuid4()), reply_id=request.reply_id, calls=request.calls,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=EXTERNAL_TIMEOUT_SECONDS),
    )
    await store.park(run, state, external, {
        "external_id": external.id,
        "reply_id": external.reply_id,
        "tool_calls": [{"id": call.id, "name": call.name, "input": call.input} for call in external.calls],
    })


def _answers_text(answers: list[ExternalAnswer]) -> str:
    """把结构化答案拼成给模型阅读的纯文本。"""
    lines: list[str] = []
    for answer in answers:
        choice = answer.other or "、".join(answer.selected)
        lines.append(f"问题：{answer.question}\n回答：{choice}")
    return "\n\n".join(lines)


def _external_result(external: ExternalRecord) -> ExternalExecutionResultEvent:
    """把持久化的用户答案还原成 SDK 的外部执行结果事件。

    每个工具调用对应一个 ToolResultBlock：
      - output 给模型读，是可读的问答文本；
      - metadata 给程序分支用，必须符合 AskUserMetadata，否则 SDK 会拒绝恢复。
    """
    # 按 call_id 分组，避免依赖 calls 与 answers 的存储顺序
    groups = {group.call_id: group.answers for group in external.answers or []}
    return ExternalExecutionResultEvent(
        reply_id=external.reply_id,
        execution_results=[
            ToolResultBlock(
                id=call.id,
                name=call.name,
                output=[TextBlock(text=_answers_text(groups[call.id]))],
                state=ToolResultState.SUCCESS,
                metadata=AskUserMetadata(
                    answers=[
                        AskUserAnswer(
                            question=answer.question,
                            selected=answer.selected,
                            other=answer.other,
                        )
                        for answer in groups[call.id]
                    ],
                ).model_dump(),
            )
            for call in external.calls
        ],
    )


async def run_session(
    store: SessionStore,
    run: SessionRun,
    *,
    background_tools: BackgroundTools | None = None,
) -> None:
    """驱动一个已认领的触发器，直到下一个可持久化的阻塞点。

    一次调用只推进一轮：载入/恢复 Agent → 调用 agent_loop → 逐条落库事件，
    然后在阻塞点退出：
      - 遇到工具审批请求 → park 挂起为 waiting_approval，等人工处理；
      - 正常或异常结束 → finish 归档本轮并释放会话。

    参数:
        store: 运行时存储，负责读状态、写事件、挂起与归档
        run: 本次认领到的轮次（其触发器已置为 running）
        background_tools: 可选的 SDK 后台任务工具，供子 agent 委派使用
    """
    trigger = run.trigger
    # 特殊分支：审批超时恢复。
    # claim() 在审批过期后会把触发器切成 kind="resume" 且 confirmed=None，
    # 表示"无人决策、审批已失效"，此时不能再按同意/拒绝继续执行
    approval_expired = trigger.kind == "resume" and trigger.confirmed is None
    external_expired = trigger.kind == "external" and run.external is not None and run.external.answers is None
    if approval_expired or external_expired:
        # 从挂起快照中取出尚未完成的后台任务，这些任务可能仍在 SDK 侧运行
        pending = (run.agent_state or {}).get("middle_context", {}).get(
            BACKGROUND_PENDING_KEY, {},
        )
        # 逐个取消后台任务，并补写 cancelled 结果事件，保证事件流前后完整
        for call_id, item in pending.items():
            if background_tools is not None:
                background_tools.manager.cancel_task(item["task_id"])
            event = background_result_event(call_id, item, "cancelled")
            await store.append_event(run, event.type, event.model_dump(mode="json"))
        # 直接以错误终态结束本轮，不恢复 Agent
        error = "等待用户回答已超时，本轮诊断已结束。" if external_expired else "工具审批已超时，本轮诊断已结束。"
        await finish_turn(store, run, error=error)
        return

    try:
        steering = get_steering_queue(trigger.key, run.turn.id)
        # ===== 第一步：按触发类型准备 Agent 与本次输入 =====
        if trigger.kind == "message":
            # 新问题：先确保会话记录存在，并从持久化状态载入历史上下文
            await session_repository.upsert_session(
                trigger.key, session_service.session_title(run.turn.question),
                run.turn.created_at, run.turn.created_at,
            )
            # 加载上下文
            state = await session_service.load_session_state(*trigger.key, redis=store.redis)
            agent = await load_agent(*trigger.key, state,steering=steering,background_tools=background_tools)
            input_event = UserMsg(name="user", content=run.turn.question)
        elif trigger.kind == "external":
            external = run.external
            if external is None or run.agent_state is None:
                raise ValueError("诊断缺少外部恢复快照")
            agent = await load_agent(
                *trigger.key, run.agent_state, steering=steering, resume=True, background_tools=background_tools,
            )
            input_event = _external_result(external)
        else:
            # 审批恢复：必须带上 park() 时保存的快照与审批记录，否则无法续跑
            approval = run.approval
            if approval is None or run.agent_state is None:
                raise ValueError("诊断缺少审批恢复快照")
            # resume=True 表示按"恢复模式"重建 Agent，保留挂起前的上下文
            agent = await load_agent(
                *trigger.key, run.agent_state,steering=steering, resume=True, background_tools=background_tools,
            )
            # 把用户决策包装成审批结果，作为恢复后 Agent 的输入事件  UserConfirmResultEvent
            input_event = ApprovalRequest(approval.reply_id, approval.calls, approval.ai_decisions).resolve(
                trigger.confirmed,
            )

        # ===== 第二步：运行 Agent，逐条消费并落库事件 =====
        end_event: ReplyEndEvent | None = None
        approval_request: ApprovalRequest | None = None
        external_request: ExternalRequest | None = None
        # aclosing 保证中途 break 或异常时正确关闭异步生成器，避免资源泄漏
        async with aclosing(agent_loop(agent, input_event)) as events:
            async for event in events:
                # 遇到工具审批请求：先把 Agent 状态挂起等人工确认，本轮不再消费后续事件
                if isinstance(event, ApprovalRequest):
                    approval_request = event
                    break
                if isinstance(event,ExternalRequest):
                    external_request = event
                    break
                # 这两类事件不对外推送：增量工具调用与用户确认结果由前端/审批流自行处理
                if event.type in (EventType.TOOL_CALL_DELTA, EventType.USER_CONFIRM_RESULT):
                    continue
                # 记录结束事件，用于最终判断本轮是否正常完成
                if isinstance(event, ReplyEndEvent):
                    end_event = event
                data = event.model_dump(mode="json")
                # 落库前脱敏：工具输出增量、结果元数据、提示块可能包含敏感信息
                if event.type == EventType.TOOL_RESULT_TEXT_DELTA:
                    data["delta"] = redact(data["delta"])
                elif event.type == EventType.TOOL_RESULT_END:
                    data["metadata"] = redact(data.get("metadata", {}))
                elif event.type == EventType.HINT_BLOCK:
                    data["hint"] = redact(data["hint"])
                # 写入事件流并分配自增游标，供 SSE 实时推送与断线回放
                await store.append_event(run, event.type, data)

        # ===== 第三步：处理阻塞点 =====
        # 有审批请求：保存 Agent 快照与待确认调用，转入 waiting_approval 后退出
        if approval_request is not None:
            await park_approval(store, run, agent.state.model_dump(mode="json"), approval_request)
            return
        if external_request is not None:
            await park_external(store, run, agent.state.model_dump(mode="json"),external_request)
            return
        # 无审批请求：根据结束事件判断本轮是否正常完成
        error = None
        if end_event is None or end_event.finished_reason != "completed":
            error = (
                "诊断达到步骤上限，已保留收到的内容。"
                if end_event is not None and end_event.finished_reason == "exceed_max_iters"
                else "诊断未完成，已保留收到的内容。"
            )
        # 只有正常完成才保存 Agent 状态供下一轮续跑；
        # 排除 permission_context，避免一次性工具授权跨轮次残留
        state = agent.state.model_dump(mode="json", exclude={"permission_context"}) if error is None else None
    except Exception:
        # 任何未预期异常都兜底成错误终态，避免会话永久卡在 running
        logger.exception("项目诊断失败")
        await finish_turn(store, run, error="项目诊断失败")
        return

    # 正常路径收尾：归档本轮事件、写终态事件并释放会话占位
    await finish_turn(store, run, state, error)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def stream_events(store: SessionStore, project_id: str, session_id: str, after: int) -> AsyncIterator[str]:
    key = project_id.strip(), session_id.strip()
    expired = _sse("chat_error", {"message": "会话事件已过期，无法继续回放。"})
    yield ": connected\n\n"
    while True:
        if after > await store.cursor(key):
            yield expired
            return
        events = await store.read_events(key, after, max(1, int(HEARTBEAT_SECONDS * 1000)))
        if not events:
            yield ": heartbeat\n\n"
        for event in events:
            if int(event.id) != after + 1:
                yield expired
                return
            after = int(event.id)
            yield f"id: {after}\n{_sse(event.name, event.data)}"
