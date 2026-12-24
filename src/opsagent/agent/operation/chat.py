import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from agentscope.agent import Agent
from agentscope.app.message_bus import MessageBus as AgentMessageBus
from agentscope.event import (
    AgentEvent, CustomEvent, EventType, ExternalExecutionResultEvent, ReplyEndEvent,
    TextBlockDeltaEvent, TextBlockEndEvent, TextBlockStartEvent, UserConfirmResultEvent,
    UserInterruptEvent,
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


async def _prepare_input(
    store: SessionStore, run: SessionRun,
) -> tuple[dict | None, Msg | UserConfirmResultEvent | ExternalExecutionResultEvent | None]:
    """把新消息或恢复记录转换成 SDK 本次要接收的输入。"""
    trigger = run.trigger
    if trigger.kind == "message":
        state = None
        if run.delegate_parent is None:
            # 主会话从归档快照接续历史，子任务用独立的初始状态。
            # 在首轮开始时就登记摘要，等待审批时也能在会话列表里找到它。
            await session_repository.upsert_session(
                trigger.key, session_service.session_title(run.turn.question),
                run.turn.created_at, run.turn.created_at,
            )
            state = await session_service.load_session_state(*trigger.key, redis=store.redis)
        return state, UserMsg(name="user", content=run.turn.question)

    state = run.agent_state
    if trigger.kind == "external":
        external = run.external
        if external is None or state is None:
            raise ValueError("诊断缺少外部恢复快照")
        return state, _external_result(external)

    if trigger.kind == "tasks":
        # 委派结果由 DelegateInboxMiddleware 注入，续跑时无需再传一条用户消息。
        if run.delegate_parent is not None or state is None:
            raise ValueError("父任务恢复缺少有效快照")
        return state, None

    if trigger.kind == "interrupt":
        # 恢复快照只为结清 SDK 尚未返回结果的工具调用。
        return state, None

    approval = run.approval
    if approval is None or state is None:
        raise ValueError("诊断缺少审批恢复快照")
    # 用户决定只影响等待人工审批的调用，AI 已放行的调用仍会执行。
    request = ApprovalRequest(approval.reply_id, approval.calls, approval.ai_decisions)
    return state, request.resolve(trigger.confirmed)


@dataclass(slots=True)
class _PumpResult:
    """一次执行中留待收尾使用的消息、结束事件和挂起请求。"""

    end_event: ReplyEndEvent | None = None
    final_message: Msg | None = None
    request: ApprovalRequest | ExternalRequest | None = None
    publish_final_only: bool = False


async def _pump_events(
    store: SessionStore,
    run: SessionRun,
    agent: Agent,
    input_event: Msg | UserConfirmResultEvent | ExternalExecutionResultEvent | None,
) -> _PumpResult:
    """消费 SDK 事件流，实时写入可见事件，收集收尾所需的信息。"""
    is_delegate = run.delegate_parent is not None
    # 恢复时可能已经有委派任务。此时先隐藏本段正文，等父会话确认能结束再发布。
    result = _PumpResult(publish_final_only=not is_delegate and bool(run.delegate_tasks))

    # 遇到需要人工介入的请求就停止读取。aclosing 会先关闭生成器，再交给收尾保存快照。
    async with aclosing(agent_loop(agent, input_event, yield_final_msg=True)) as events:
        async for event in events:
            if isinstance(event, Msg):
                # 留下完整正文，供父会话补发答复或子任务回传结果。
                result.final_message = event
                continue
            if isinstance(event, (ApprovalRequest, ExternalRequest)):
                result.request = event
                break

            if is_delegate and isinstance(event, CustomEvent) and event.name in {"steering_open", "steering_closed"}:
                continue
            # 工具调用的增量参数不用于前端展示。
            # 用户确认结果已由 enqueue_resume 写入事件流，SDK 回放时跳过，避免重复。
            if event.type in (EventType.TOOL_CALL_DELTA, EventType.USER_CONFIRM_RESULT):
                continue

            if isinstance(event, ReplyEndEvent):
                # SDK 先发结束事件，再交出完整消息。父回复即使 completed，
                # 也可能还要让出等待子任务，所以先留在内存里。
                result.end_event = event
                if event.finished_reason == "interrupted" or (
                    not is_delegate and (result.publish_final_only or event.finished_reason == "completed")
                ):
                    continue

            # 委派期间只压住模型正文，工具进度依然实时可见。
            if result.publish_final_only and event.type in (
                EventType.TEXT_BLOCK_START, EventType.TEXT_BLOCK_DELTA, EventType.TEXT_BLOCK_END,
            ):
                continue

            data = _event_data(event)
            if (
                not is_delegate and event.type == EventType.TOOL_RESULT_END
                and (data.get("metadata") or {}).get("delegate_task_id")
            ):
                # 首次运行也可能中途派出子任务。从回执开始，后续正文先当候选稿。
                result.publish_final_only = True
            await _append_live_event(store, run, event.type, data)

    # SDK 的中断标记在流关闭后写出，让前端先看到回复停止，再收到轮次终态。
    end_event = result.end_event
    if end_event is not None and end_event.finished_reason == "interrupted":
        await store.append_event(run, end_event.type, _event_data(end_event))

    return result


async def _publish_final_reply(
    store: SessionStore, run: SessionRun, result: _PumpResult,
) -> None:
    """补发父会话暂存的回复事件，正文在前，SDK 结束标记在后。"""
    end_event = result.end_event
    if run.delegate_parent is not None or end_event is None or end_event.finished_reason == "interrupted":
        return

    completed = end_event.finished_reason == "completed"
    if not (result.publish_final_only or completed):
        # 普通父回复的非成功结束事件已在消费事件流时发出。
        return

    if completed and result.publish_final_only and result.final_message is not None:
        text = result.final_message.get_text_content()
        if text:
            # 三条事件使用同一个 block_id，前端才能把它们拼成一个文本块。
            reply_id = end_event.reply_id
            block_id = str(uuid4())
            for event in (
                TextBlockStartEvent(reply_id=reply_id, block_id=block_id),
                TextBlockDeltaEvent(reply_id=reply_id, block_id=block_id, delta=text),
                TextBlockEndEvent(reply_id=reply_id, block_id=block_id),
            ):
                await store.append_event(run, event.type, event.model_dump(mode="json"))

    await store.append_event(run, end_event.type, end_event.model_dump(mode="json"))


async def _settle_run(
    store: SessionStore, run: SessionRun, agent: Agent, result: _PumpResult,
) -> None:
    """依次处理用户停止、人工介入、等待子任务和轮次归档。"""
    # 停止优先。即使已有待审批的调用，也先处理停止，避免再弹一张审批卡。
    if await _stage_if_requested(store, run, agent):
        return

    # 挂起时保存完整快照，下次收到审批结论或用户回答才能接着当前回复运行。
    request = result.request
    if isinstance(request, ApprovalRequest):
        await park_approval(store, run, agent.state.model_dump(mode="json"), request)
        return
    if isinstance(request, ExternalRequest):
        await park_external(store, run, agent.state.model_dump(mode="json"), request)
        return

    error = None
    end_event = result.end_event
    if end_event is None or end_event.finished_reason != "completed":
        error = (
            "诊断达到步骤上限，已保留收到的内容。"
            if end_event is not None and end_event.finished_reason == "exceed_max_iters"
            else "诊断未完成，已保留收到的内容。"
        )

    child_result = None
    if error is None:
        if run.delegate_parent is not None:
            # 子任务结果会进入父模型上下文，先脱敏，再随归档事务写入父任务记录。
            if result.final_message is not None:
                child_result = redact(result.final_message.get_text_content())
        else:
            delivered = set(agent.state.middle_context.get(DELEGATE_DELIVERED_KEY, []))
            # 在事务里读最新任务状态。还有任务未结束就挂起，结果已到但模型未读就重排队。
            # 两种情况都保存快照并让出，当前候选正文不能作为最终答复发给前端。
            if await store.park_for_tasks(run, agent.state.model_dump(mode="json"), delivered):
                return
            agent.state.middle_context.pop(DELEGATE_DELIVERED_KEY, None)

    await _publish_final_reply(store, run, result)

    # 成功时留下供下一轮使用的状态，并清除本轮的一次性授权。
    # 失败时传 None，归档沿用之前的状态，已经收到的事件仍会保存。
    state = agent.state.model_dump(mode="json", exclude={"permission_context"}) if error is None else None
    await finish_turn(store, run, state, error, child_result=child_result)

    # 停止请求可能在第一次检查之后才到。若归档因此未提交，就补做中断收尾。
    await _stage_if_requested(store, run, agent)


async def run_session(
    store: SessionStore,
    run: SessionRun,
    *,
    inbox_bus: AgentMessageBus | None = None,
    bus: MessageBus | None = None,
) -> None:
    """推进一次已认领的执行，直到挂起、让出、停稳或归档。

    同一个轮次可以被调度多次。每次执行重新构建 Agent，靠快照接续进度。
    """
    agent: Agent | None = None
    trigger = run.trigger

    # 没有中断快照时直接交给调度器归档，避免用新建 Agent 的空状态覆盖历史。
    if trigger.kind == "interrupt" and run.agent_state is None:
        await store.stage_interrupted(run, None)
        return

    # 审批结论为 None 才是超时，False 是用户明确拒绝。
    # 提问同理，None 代表未收到回答，超时直接归档，无需恢复 Agent。
    approval_expired = trigger.kind == "resume" and trigger.confirmed is None
    external_expired = trigger.kind == "external" and run.external is not None and run.external.answers is None
    if approval_expired or external_expired:
        error = "等待用户回答已超时，本轮诊断已结束。" if external_expired else "工具审批已超时，本轮诊断已结束。"
        await finish_turn(store, run, error=error)
        return

    try:
        state, input_event = await _prepare_input(store, run)
        resume = trigger.kind != "message"
        if run.delegate_parent is not None:
            # 子 Agent 使用受限工具集，缺少追问队列和再次委派的能力。
            if run.agent_name is None:
                raise ValueError("子任务缺少 Agent 名称")
            agent = await load_delegate_agent(*trigger.key, state, agent_name=run.agent_name, resume=resume)
        else:
            # 主会话按轮次隔离追问队列。业务总线可用时，才注入委派工具。
            steering = get_steering_queue(trigger.key, run.turn.id)
            delegate_tool = DelegateTaskTool(bus, run) if bus is not None else None
            agent = await load_agent(
                *trigger.key, state, steering=steering, resume=resume,
                inbox_bus=inbox_bus, delegate_tool=delegate_tool,
                delegate_inbox=DelegateInboxMiddleware(store, run),
            )

        if trigger.kind == "interrupt":
            # 让 SDK 为还没返回结果的工具生成取消记录，再交给调度器归档。
            await _stage_sdk_interrupt(store, run, agent)
            return

        result = await _pump_events(store, run, agent, input_event)
        await _settle_run(store, run, agent, result)
    except asyncio.CancelledError:
        # 用户停止由当前流程处理。进程退出等其他取消要继续传给调用方。
        if not await _stage_if_requested(store, run, agent):
            raise
    except Exception:
        logger.exception("项目诊断执行失败")
        if trigger.kind == "interrupt":
            # SDK 恢复失败时也要推进到 stopping，让调度器能够完成归档。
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
            # 中断可能落在"工具已调用、结果未返回"的瞬间。此时 SDK 状态里挂着
            # 未结算的调用，直接存快照会导致恢复时校验失败，必须先回灌中断事件，
            # 让 SDK 生成对应的工具取消结果。
            if agent.state.get_awaiting_tool_calls(agent.name):
                interrupt = UserInterruptEvent(reply_id=agent.state.reply_id)
                async with aclosing(agent.reply_stream(interrupt)) as events:
                    async for event in events:
                        # 这些结算事件必须落流：前端要靠它们把"执行中"的工具
                        # 改成"已取消"，否则回放时会一直停在工具调用的中间态。
                        if not isinstance(event, Msg):
                            await store.append_event(
                                run, event.type, _event_data(event),
                            )

            # 回灌后仍有未结算调用说明 SDK 状态不可信，走兜底：只归档事件、不存快照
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
    # 三重校验：同一轮次、确实请求了停止、运行记录仍然存在。
    # 任一不满足说明这次取消不是用户停止（例如进程退出），交给上层继续抛。
    if current is None or current.turn.id != run.turn.id or not current.stop_requested:
        return False

    # 执行权仍是自己的才需要现场平账；若已被 claim_interrupt 换成新触发器，
    # 说明另一次执行会从快照继续收尾，这里只吞掉取消即可。
    if (
        agent is not None
        and current.phase == "running"
        and current.trigger.id == run.trigger.id
    ):
        await _stage_sdk_interrupt(store, run, agent)

    return True
