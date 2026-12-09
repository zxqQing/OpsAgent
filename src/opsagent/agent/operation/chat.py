import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import datetime, timezone
from uuid import uuid4

from agentscope.event import EventType, ReplyEndEvent, UserConfirmResultEvent
from agentscope.message import Msg, UserMsg

from src.opsagent.agent.operation.agent import ApprovalRequest, agent_loop, load_agent
from src.opsagent.repositories import session_repository
from src.opsagent.schemas.chat import ChatAccepted, ChatConflict, ChatRequest, MessageInput
from src.opsagent.schemas.session import ChatTurn, PendingApproval, Session, SessionKey
from src.opsagent.session import session_service
from src.opsagent.tools.redaction import redact_tool_input

logger = logging.getLogger(__name__)

APPROVAL_TIMEOUT_SECONDS = 300
HEARTBEAT_SECONDS = 15


async def _finish_expired_approval(key: SessionKey, session: Session) -> None:
    try:
        await session_service.finish_turn(key, session, session.saved_state or {}, "工具审批已超时，本轮诊断已结束。")
    finally:
        session.task = None
        session_service.retire_when_idle(key, session)


def _expire_approval(key: SessionKey, session: Session, approval_id: str) -> None:
    if session.approval is None or session.approval.id != approval_id:
        return
    session.approval.timeout.cancel()
    session.approval = None
    session.agent = None
    session.task = asyncio.create_task(_finish_expired_approval(key, session))


def _request_approval(key: SessionKey, session: Session, request: ApprovalRequest) -> None:
    approval_id = str(uuid4())
    timeout = asyncio.get_running_loop().call_later(
        APPROVAL_TIMEOUT_SECONDS, _expire_approval, key, session, approval_id,
    )
    session.approval = PendingApproval(approval_id, request, timeout)
    session_service.publish_event(session, "REQUIRE_USER_CONFIRM", {
        "approval_id": approval_id,
        "reply_id": request.reply_id,
        "tool_calls": [
            {"id": call.id, "name": call.name, "input": redact_tool_input(call.input)}
            for call in request.tool_calls
        ],
    })


async def _run(key: SessionKey, session: Session, input_event: Msg | UserConfirmResultEvent) -> None:
    """在后台执行一轮 agent，把事件写进会话缓冲，而不是直接写给某个 HTTP 连接。
    输入有两种：
    - 普通用户消息：首次执行时从 Redis 恢复状态并构建 Agent。
    - 审批结果：复用会话里保留的 Agent，从上次中断处继续执行。
    结束方式有三种：
    - 遇到需要人工审批：登记挂起审批后直接返回，等待下一次提交唤醒。
    - 正常结束：保存状态并发布 done；未正常完成则发布 chat_error。
    - 异常：记录日志并发布 chat_error，避免后台任务静默失败。
    """
    try:
        # 审批续跑时复用上一段保留的 Agent；新一轮则从 Redis 恢复状态后构建。
        agent = session.agent
        if agent is None:
            saved_state = await session_service.load_session_state(*key) or {}
            agent = await load_agent(*key, saved_state)
            session.saved_state = saved_state
            session.agent = agent

        # 记录本轮最后一条结束事件，用于判断是否正常完成。
        end_event: ReplyEndEvent | None = None
        # 记录审批请求，一旦出现就中止本轮，转交人工处理。
        approval_request: ApprovalRequest | None = None
        async with aclosing(agent_loop(agent, input_event)) as events:
            async for event in events:
                if isinstance(event, ApprovalRequest):
                    # 需要人工审批：跳出消费循环，稍后登记挂起状态。
                    approval_request = event
                    break
                # 工具参数增量和 SDK 自己的确认结果不转发：
                # 前者可能在流式分片里暴露未脱敏参数，后者由提交接口统一发布。
                if event.type in (EventType.TOOL_CALL_DELTA, EventType.USER_CONFIRM_RESULT):
                    continue
                # 结束事件既要转发给前端，也要保留在本地用于判断结束原因。
                if isinstance(event, ReplyEndEvent):
                    end_event = event
                # 其余事件写入会话缓冲，由 SSE 订阅者按游标读取。
                session_service.publish_event(session, event.type, event.model_dump(mode="json"))

        # 需要审批：登记审批单和超时定时器后结束本轮任务，Agent 实例保留在会话里。
        if approval_request is not None:
            _request_approval(key, session, approval_request)
            return

        error = None
        if end_event and end_event.finished_reason != "completed":
            error = (
                "诊断达到步骤上限，已保留收到的内容。"
                if end_event.finished_reason == "exceed_max_iters"
                else "诊断未完成，已保留收到的内容。"
            )
        await session_service.finish_turn(key, session, agent.state.model_dump(mode="json", exclude={"permission_context"}), error)
    except Exception:
        # 后台任务的异常没人接收，这里兜底转成事件，避免任务静默消失。
        logger.exception("项目诊断失败")
        await session_service.finish_turn(key, session, session.saved_state or {}, "项目诊断失败")
    finally:
        # 无论成功失败都要释放任务占位，否则会话会一直被判定为“正在执行”。
        session.task = None
        # 没有挂起审批时释放 Agent；有审批则保留，供续跑复用。
        if session.approval is None:
            session.agent = None
        # 尝试回收空闲会话：还有订阅者或历史事件时会延迟保留。
        session_service.retire_when_idle(key, session)

# 受理一条会话命令：启动新一轮诊断，或提交一次审批决定
async def submit_chat(request: ChatRequest) -> ChatAccepted:
    key = (request.project_id, request.session_id)
    session = session_service.get_live_session(key)
    # 普通问题
    if isinstance(request.input, MessageInput):
        if session is None:
            # 取（或创建）进程内`Session`
            session = session_service.get_or_create_session(key)
        if session.submit_lock.locked() or session.task is not None or session.approval is not None:
            raise ChatConflict("此会话已有诊断在进行中。")
        try:
            async with session.submit_lock: # 进入时加锁 退出：解锁
                # 取消定时回收进程内会话缓存对象
                session_service.cancel_cleanup(session)
                # 本轮对话的记录对象
                turn = ChatTurn(
                    id=str(uuid4()), question=request.input.text, created_at=datetime.now(timezone.utc),
                )
                input_event = UserMsg(name="user", content=turn.question)
                # 插入数据库第一次提交时，插入会话记录，保存标题和创建时间。
                # 后续提交时，更新已有记录的 updated_at，标题和创建时间保留首次写入的值。
                await session_repository.upsert_session(
                    key, session_service.session_title(turn.question), turn.created_at, turn.created_at,
                )
                # 把轮次挂到会话上，再把执行交给后台任务
                session.turn = turn
                session.task = asyncio.create_task(_run(key, session, input_event))
                return ChatAccepted(after=session.cursor)
        finally:
            # 提交动作结束（无论成败）后，重新评估这个会话该不该回收
            session_service.retire_when_idle(key, session)
    # 审批请求 已经存在session,从内存中读取
    else:
        # 获取当前的审批 条件为真时返回session.approva 为假时返回None
        approval = session.approval if session is not None else None
        # 判断是否过期 超时兜底检查
        if session is None or approval is None or approval.id != request.input.approval_id:
            raise ChatConflict("该审批已处理或失效。")
        if asyncio.get_running_loop().time() >= approval.timeout.when():
            _expire_approval(key, session, approval.id)
            raise ChatConflict("该审批已处理或失效。")
        # 把人工决定翻译成 agent 可消费的确认结果：
        # AI 初审已放行的调用保持放行，人工决定只覆盖本次待审的那批调用。
        input_event = approval.request.resolve(request.input.confirmed)
        # 取消超时定时器，避免稍后再次触发超时清理。
        approval.timeout.cancel()
        # 清空挂起审批，让会话恢复为可继续提交的状态。
        session.approval = None
        # 先记录游标再发布结果：客户端从这个位置开始读，顺序反过来会跳过下面这条审批结果事件。
        after = session.cursor
        # 立即广播审批结果，让前端关闭弹窗并更新工具状态；这里只广播决定，真正的工具执行由随后启动的续跑任务完成。
        session_service.publish_event(session, "USER_CONFIRM_RESULT", {
            # 审批单 id，前端用它匹配并关闭对应的弹窗。
            "approval_id": approval.id,
            # 所属回复 id，前端用它定位到具体那一轮消息。
            "reply_id": approval.request.reply_id,
            # 逐个工具调用给出最终结论。
            "confirm_results": [
                # 一次点击对这批待审调用统一放行或统一拒绝。
                {"tool_call_id": call.id, "confirmed": request.input.confirmed}
                for call in approval.request.tool_calls
            ],
        })

    session_service.cancel_cleanup(session)
    session.task = asyncio.create_task(_run(key, session, input_event))
    return ChatAccepted(after=after)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def stream_events(project_id: str, session_id: str, after: int) -> AsyncIterator[str]:
    """回放指定游标之后的聊天事件，再持续推送新事件和心跳。"""
    key = (project_id.strip(), session_id.strip())
    # 允许客户端先订阅，再提交诊断请求。
    session = session_service.get_or_create_session(key)
    session_service.cancel_cleanup(session)
    session.subscribers += 1
    try:
        yield ": connected\n\n"
        while True:
            if (session.events and after < session.events[0][0] - 1) or after > session.cursor:
                yield _sse("chat_error", {"message": "会话事件已过期，无法继续回放。"})
                return

            if after < session.cursor:
                pending = []
                for cursor, event in reversed(session.events):
                    if cursor <= after:
                        break
                    pending.append((cursor, event))
                for after, event in reversed(pending):
                    yield f"id: {after}\n{_sse(event.name, event.data)}"
                continue

            try:
                await asyncio.wait_for(session.changed.wait(), timeout=HEARTBEAT_SECONDS)
            except TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        session.subscribers -= 1
        session_service.retire_when_idle(key, session)
