import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing, nullcontext
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from agentscope.agent import Agent
from agentscope.app.message_bus import MessageBus as AgentMessageBus
from agentscope.event import (
    AgentEvent, CustomEvent, EventType, ExternalExecutionResultEvent, ReplyEndEvent,
    TextBlockDeltaEvent, TextBlockEndEvent, TextBlockStartEvent, UserInterruptEvent,
)
from agentscope.message import Msg, UserMsg, ToolResultBlock, TextBlock, ToolResultState
from agentscope.tool import AskUserMetadata, AskUserAnswer
from src.opsagent.agent.operation.agent import (
    ApprovalRequest, ExternalRequest, agent_loop, load_agent, load_delegate_agent,
)
from src.opsagent.bus.message_bus import MessageBus
from src.opsagent.memory import memory_service
from src.opsagent.repositories import session_repository
from src.opsagent.runtime.steering import release_steering_queue, get_steering_queue, find_steering_queue
from src.opsagent.schemas.session import ApprovalRecord, SessionRun, ExternalRecord, ExternalAnswer
from src.opsagent.session import session_service
from src.opsagent.session.runtime_store import SessionStore
from src.opsagent.tools.delegate_agent_tools import DELEGATE_DELIVERED_KEY, DelegateTaskTool, DelegateInboxMiddleware
from src.opsagent.tools.redaction import redact, redact_tool_input

logger = logging.getLogger(__name__)

APPROVAL_TIMEOUT_SECONDS = 300
EXTERNAL_TIMEOUT_SECONDS = 300
HEARTBEAT_SECONDS = 15

_memory_tasks: set[asyncio.Task[None]] = set()


async def _reflect_memory(project_id: str, session_id: str, turn_id: str) -> None:
    try:
        await memory_service.reflect_memory(project_id, session_id, turn_id)
    except Exception:
        logger.exception(
            "排查经验总结失败 project_id=%s session_id=%s turn_id=%s",
            project_id,
            session_id,
            turn_id,
        )


async def finish_turn(
    store: SessionStore,
    run: SessionRun,
    state: dict | None = None,
    error: str | None = None,
    *,
    child_result: str | None = None,
    interrupted: bool = False,
) -> None:
    key = run.trigger.key
    project_id, session_id = key
    turn_id = run.turn.id
    steering = find_steering_queue(key, turn_id)
    lock = steering.lifecycle_lock if steering is not None else nullcontext()

    async with lock:
        completed_at = await store.finish(
            run, state, error, child_result=child_result, interrupted=interrupted,
        )
        if completed_at is not None:
            await release_steering_queue(key, turn_id)

    if completed_at is None:
        return

    # 三个 ID 足够定位已经归档的轮次。
    # 主轮次成功归档后，在锁外启动后台任务。
    if not interrupted and error is None and run.delegate_parent is None:
        # 这是进程内任务。需要重启后继续执行时，改用持久化队列。
        task = asyncio.create_task(_reflect_memory(project_id, session_id, turn_id))
        _memory_tasks.add(task)
        task.add_done_callback(_memory_tasks.discard)

    try:
        if interrupted and run.delegate_parent is None:
            # 首轮排队时被停止，可能还没有创建会话摘要。
            await session_repository.upsert_session(
                key, session_service.session_title(run.turn.question),
                run.turn.created_at, completed_at,
            )
        else:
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
    inbox_bus: AgentMessageBus | None = None,
    bus: MessageBus | None = None,
) -> None:
    """驱动一个已认领的触发器，直到下一个可持久化的阻塞点。

    一次调用只推进一轮：载入/恢复 Agent → 调用 agent_loop → 逐条落库事件，
    然后在阻塞点退出：
      - 遇到工具审批请求 → park 挂起为 waiting_approval，等人工处理；
      - 正常或异常结束 → finish 归档本轮并释放会话。

    参数:
        store: 运行时存储，负责读状态、写事件、挂起与归档
        run: 本次认领到的轮次（其触发器已置为 running）
        inbox_bus: 可选的 SDK 消息总线，用于向 Agent 注入 inbox 消息
    """
    agent: Agent | None = None
    trigger = run.trigger
    if trigger.kind == "interrupt" and run.agent_state is None:
        await store.stage_interrupted(run, None)
        return

    # 特殊分支：审批超时恢复。
    # claim() 在审批过期后会把触发器切成 kind="resume" 且 confirmed=None，
    # 表示"无人决策、审批已失效"，此时不能再按同意/拒绝继续执行
    approval_expired = trigger.kind == "resume" and trigger.confirmed is None
    external_expired = trigger.kind == "external" and run.external is not None and run.external.answers is None
    if approval_expired or external_expired:
        # 直接以错误终态结束本轮，不恢复 Agent
        error = "等待用户回答已超时，本轮诊断已结束。" if external_expired else "工具审批已超时，本轮诊断已结束。"
        await finish_turn(store, run, error=error)
        return

    try:
        is_delegate = run.delegate_parent is not None
        resume = trigger.kind != "message"
        state = run.agent_state if resume else None
        # ===== 第一步：按触发类型准备 Agent 与本次输入 =====
        if trigger.kind == "message":
            # 子 run 从独立的初始状态启动。普通会话保留已有的对话历史。
            if not is_delegate:
                await session_repository.upsert_session(
                    trigger.key, session_service.session_title(run.turn.question),
                    run.turn.created_at, run.turn.created_at,
                )
                state = await session_service.load_session_state(*trigger.key, redis=store.redis)
            input_event = UserMsg(name="user", content=run.turn.question)
        elif trigger.kind == "external":
            external = run.external
            if external is None or state is None:
                raise ValueError("诊断缺少外部恢复快照")
            input_event = _external_result(external)
        elif trigger.kind == "tasks":
            if is_delegate or state is None:
                raise ValueError("父任务恢复缺少有效快照")
            input_event = None
        elif trigger.kind == "interrupt":
            input_event = None
        else:
            # 审批恢复：必须带上 park() 时保存的快照与审批记录，否则无法续跑
            approval = run.approval
            if approval is None or state is None:
                raise ValueError("诊断缺少审批恢复快照")
            # 把用户决策包装成审批结果，作为恢复后 Agent 的输入事件  UserConfirmResultEvent
            input_event = ApprovalRequest(approval.reply_id, approval.calls, approval.ai_decisions).resolve(
                trigger.confirmed,
            )
        if is_delegate:
            if run.agent_name is None:
                raise ValueError("子任务缺少 Agent 名称")
            agent = await load_delegate_agent(*trigger.key, state, agent_name=run.agent_name, resume=resume)
        else:
            steering = get_steering_queue(trigger.key, run.turn.id)
            delegate_tool = DelegateTaskTool(bus, run) if bus is not None else None
            agent = await load_agent(
                *trigger.key, state, steering=steering, resume=resume,
                inbox_bus=inbox_bus, delegate_tool=delegate_tool,
                delegate_inbox=DelegateInboxMiddleware(store, run),
            )

        if trigger.kind == "interrupt":
            await _stage_sdk_interrupt(store, run, agent)
            return

        # ===== 第二步：运行 Agent，逐条消费并落库事件 =====
        end_event: ReplyEndEvent | None = None
        # Msg 是当前这段 SDK 回复的完整消息。父 turn 可能挂起并恢复多次，
        # 所以拿到 Msg 之后还要判断它能否作为这一整轮的最终答复。
        final_message: Msg | None = None
        approval_request: ApprovalRequest | None = None
        external_request: ExternalRequest | None = None
        # 恢复时可从 run 读到已有委派。首次执行如果在途中提交子任务，
        # 会在下方收到委派回执时切换为只发布最终正文。
        publish_final_only = not is_delegate and bool(run.delegate_tasks)
        # aclosing 保证中途 break 或异常时正确关闭异步生成器，避免资源泄漏
        async with aclosing(agent_loop(agent, input_event, yield_final_msg=True)) as events:
            async for event in events:
                if isinstance(event, Msg):
                    final_message = event
                    continue
                # 遇到工具审批请求：先把 Agent 状态挂起等人工确认，本轮不再消费后续事件
                if isinstance(event, ApprovalRequest):
                    approval_request = event
                    break
                if isinstance(event,ExternalRequest):
                    external_request = event
                    break
                if is_delegate and isinstance(event, CustomEvent) and event.name in {"steering_open", "steering_closed"}:
                    continue
                # 这两类事件不对外推送：增量工具调用与用户确认结果由前端/审批流自行处理
                if event.type in (EventType.TOOL_CALL_DELTA, EventType.USER_CONFIRM_RESULT):
                    continue
                # SDK 正常结束时会先给出 ReplyEndEvent，再交出完整 Msg。
                # 先记下结束事件并继续读流，等父 turn 的收尾检查完成再发给前端。
                if isinstance(event, ReplyEndEvent):
                    end_event = event
                    if event.finished_reason == "interrupted" or (
                            not is_delegate and (publish_final_only or event.finished_reason == "completed")
                    ):
                        continue
                # 委派期间的正文增量可能属于随后会被继续推理替换的答复。
                # 只过滤模型正文事件，工具进度、审批和提问仍走原有的实时流程。
                if publish_final_only and event.type in (
                    EventType.TEXT_BLOCK_START, EventType.TEXT_BLOCK_DELTA, EventType.TEXT_BLOCK_END,
                ):
                    continue
                data = _event_data(event)
                if (
                    not is_delegate and event.type == EventType.TOOL_RESULT_END
                    and (data.get("metadata") or {}).get("delegate_task_id")
                ):
                    publish_final_only = True
                await _append_live_event(store, run, event.type, data)

        if end_event is not None and end_event.finished_reason == "interrupted":
            await store.append_event(run, end_event.type, _event_data(end_event))

        if await _stage_if_requested(store, run, agent):
            return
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
        child_result = None
        if error is None and is_delegate:
            # 子 Agent 的完整正文交给 finish_turn()，由结算事务写入父任务记录。
            if final_message is not None:
                child_result = redact(final_message.get_text_content())
        elif error is None and end_event is not None:
            delivered = set(agent.state.middle_context.get(DELEGATE_DELIVERED_KEY, []))
            # 事务读取父任务表的最新状态。任务未结算就挂起，结果已到但模型尚未读到就重入队。
            # 两种情况都保存快照并退出本次执行，这一段候选正文不会写入 SSE。
            if await store.park_for_tasks(run, agent.state.model_dump(mode="json"), delivered):
                return
            agent.state.middle_context.pop(DELEGATE_DELIVERED_KEY, None)
            if publish_final_only and final_message is not None:
                text = final_message.get_text_content()
                if text:
                    # 父模型已处理结果，当前 Msg 可以作为正式答复发布。
                    # 三个事件共用同一个 block_id，前端把完整正文拼成一个文本块。
                    reply_id = end_event.reply_id
                    block_id = str(uuid4())
                    for event in (
                        TextBlockStartEvent(reply_id=reply_id, block_id=block_id),
                        TextBlockDeltaEvent(reply_id=reply_id, block_id=block_id, delta=text),
                        TextBlockEndEvent(reply_id=reply_id, block_id=block_id),
                    ):
                        await store.append_event(run, event.type, event.model_dump(mode="json"))

        # 先写正式正文，再写此前暂存的 REPLY_END。最后由 finish_turn() 归档并写 done。
        if (
            not is_delegate and end_event is not None
            and end_event.finished_reason != "interrupted"
            and (publish_final_only or error is None)
        ):
            await store.append_event(run, end_event.type, end_event.model_dump(mode="json"))

        # 只有正常完成才保存 Agent 状态供下一轮续跑；
        # 排除 permission_context，避免一次性工具授权跨轮次残留
        state = agent.state.model_dump(mode="json", exclude={"permission_context"}) if error is None else None
        await finish_turn(store, run, state, error, child_result=child_result)
        await _stage_if_requested(store, run, agent)
    except asyncio.CancelledError:
        if not await _stage_if_requested(store, run, agent):
            raise
    except Exception:
        logger.exception("项目诊断执行失败")
        if trigger.kind == "interrupt":
            await store.stage_interrupted(run, None)
        elif not await _stage_if_requested(store, run, agent):
            await finish_turn(store, run, error="项目诊断失败")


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


def _event_data(event: AgentEvent) -> dict:
    data = event.model_dump(mode="json")
    if event.type == EventType.TOOL_RESULT_TEXT_DELTA:
        data["delta"] = redact(data["delta"])
    elif event.type == EventType.TOOL_RESULT_END:
        data["metadata"] = redact(data.get("metadata", {}))
    elif event.type == EventType.HINT_BLOCK:
        data["hint"] = redact(data["hint"])
    return data


async def _append_live_event(store: SessionStore, run: SessionRun, name: str, data: dict) -> None:
    write = asyncio.create_task(store.append_event(run, name, data))
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        # 取消落在 Redis 写入时，先完成本条写入，再交给下一次 SDK 迭代。
        await write
        task = asyncio.current_task()
        assert task is not None
        task.cancel()


async def _stage_sdk_interrupt(
    store: SessionStore, run: SessionRun, agent: Agent | None,
) -> None:
    state = None
    if agent is not None:
        try:
            if agent.state.get_awaiting_tool_calls(agent.name):
                interrupt = UserInterruptEvent(reply_id=agent.state.reply_id)
                async with aclosing(agent.reply_stream(interrupt)) as events:
                    async for event in events:
                        if not isinstance(event, Msg):
                            await store.append_event(
                                run, event.type, _event_data(event),
                            )

            if agent.state.get_awaiting_tool_calls(agent.name):
                raise RuntimeError("SDK 中断后仍有未结算工具调用。")

            agent.state.middle_context.pop(DELEGATE_DELIVERED_KEY, None)
            state = agent.state.model_dump(
                mode="json", exclude={"permission_context"},
            )
        except Exception:
            # 归档已有事件，沿用上一轮可用的 Agent 状态。
            logger.exception("保存中断后的 Agent 状态失败")

    await store.stage_interrupted(run, state)


async def _stage_if_requested(
    store: SessionStore, run: SessionRun, agent: Agent | None,
) -> bool:
    current = await store.get_run(run.trigger.key)
    if current is None or current.turn.id != run.turn.id or not current.stop_requested:
        return False

    # 若挂起或重排队已提交，Dispatcher 会从已保存的快照继续处理。
    if (
        agent is not None
        and current.phase == "running"
        and current.trigger.id == run.trigger.id
    ):
        await _stage_sdk_interrupt(store, run, agent)

    return True
