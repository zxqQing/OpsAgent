"""后台工具的异步（offload）执行封装。

核心思路（配合 agentscope SDK）：
  某些工具（如 SleepTest）执行较慢，不想让 Agent 同步阻塞等待。
  ToolOffloadMiddleware 会把这类工具调用提交给 BackgroundTaskManager 后台执行，
  立即向 Agent 返回一个 tool_state="running" 的占位结果，让 Agent 继续推理；
  真实结果完成后通过 RedisMessageBus 的 inbox 通道交付，由本模块中间件在
  ReplyEnd 时轮询取回，再以 ToolResultEndEvent 注入事件流触发 Agent 续跑。

关键点：
  - 异步执行靠 SDK 的 BackgroundTaskManager（任务在后台 worker/进程中跑）；
  - 结果交付靠 Redis inbox（跨进程，进程重启不丢）；
  - pending 清单存进 agent.state.middle_context，审批挂起恢复后仍能继续等待。
"""

import asyncio
import json
import re
from contextlib import aclosing
from dataclasses import dataclass
from typing import NotRequired, TypedDict

from agentscope.app._manager import BackgroundTaskManager, TaskStatus
from agentscope.app.message_bus import MessageBusKeys, RedisMessageBus
from agentscope.app.middleware import ToolOffloadMiddleware
from agentscope.event import HintBlockEvent, ReplyEndEvent, ToolResultEndEvent
from agentscope.message import DataBlock, HintBlock, TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.tool import FunctionTool


@dataclass(frozen=True)
class BackgroundTools:
    """后台工具依赖的两个 SDK 组件：消息总线（收结果）与任务管理器（发任务）。"""

    # Redis 消息总线，后台任务的结果通过它的 inbox 队列交付
    bus: RedisMessageBus
    # 后台任务管理器，负责把工具调用提交到后台执行、查询与取消
    manager: BackgroundTaskManager


# 唯一会被 offload 到后台执行的工具名
SLEEP_TEST_TOOL_NAME = "SleepTest"


class SleepTestOffloadMiddleware(ToolOffloadMiddleware):
    """决定哪些工具走后台异步执行：只 offload SleepTest，其余走正常同步路径。"""

    async def on_acting(self, agent, input_kwargs, next_handler):
        # on_acting 在工具真正执行前拦截：命中 SleepTest 才交给父类的 offload 逻辑
        if input_kwargs["tool_call"].name == SLEEP_TEST_TOOL_NAME:
            # 父类 ToolOffloadMiddleware 会把调用提交给 BackgroundTaskManager，
            # 并立即产出一个 tool_state="running" 的占位结果事件
            stream = super().on_acting(agent, input_kwargs, next_handler)
        else:
            # 其他工具不 offload，按正常流程由后续 handler 同步执行
            stream = next_handler(**input_kwargs)

        # 透传事件流；aclosing 确保中途退出时正确关闭异步生成器
        async with aclosing(stream) as events:
            async for event in events:
                yield event


def build_sleep_test_tool() -> FunctionTool:
    """构造一个执行 5 秒的慢工具，用于验证后台 offload 链路。"""

    async def sleep_test() -> str:
        """异步等待 5 秒，用于测试后台工具执行。"""
        await asyncio.sleep(5)
        return "睡眠测试完成，已等待 5 秒。"

    # is_read_only=False：视为有副作用，会触发审批拦截
    return FunctionTool(sleep_test, name=SLEEP_TEST_TOOL_NAME, is_read_only=False)


# agent.state.middle_context 中存放待完成后台任务清单的键
BACKGROUND_PENDING_KEY = "opsagent_background_pending"
# 等待后台结果的最长时间，超时则取消任务并记为 timeout
BACKGROUND_WAIT_SECONDS = 30.0
# 匹配 SDK 下发的后台任务完成通知头部，用于从提示块中解析最终状态
_BACKGROUND_HINT_OUTCOME = re.compile(
    r"^<system-notification>Tool '[^']+' running in background "
    r"\(id=[^)]+\) has (completed|failed|been cancelled)(?:\.| with no output\.)",
)


class PendingBackgroundTool(TypedDict):
    """一条待完成后台任务的记录，持久化在 agent.state.middle_context 中。"""

    task_id: str          # BackgroundTaskManager 分配的任务 ID
    reply_id: str         # 所属的 Agent 回复 ID
    source: str           # 结果来源标签，用于与 inbox 中的结果匹配
    seen: bool            # 结果提示块是否已经展示给用户
    result_status: NotRequired[str]   # 从提示块解析出的最终状态（可选）


def _background_hint_status(hint: str | list[TextBlock | DataBlock]) -> str:
    """从 SDK 下发的提示块中解析后台任务的最终状态。"""
    # 提示可能是纯文本，也可能是消息块列表；取第一个文本块
    if not isinstance(hint, str):
        first = next(iter(hint), None)
        hint = first.text if isinstance(first, TextBlock) else ""
    match = _BACKGROUND_HINT_OUTCOME.match(hint)
    # 没匹配到通知头部时，保守视为已完成
    if match is None:
        return "completed"
    outcome = match.group(1)
    # "been cancelled" 归为 cancelled，其余 completed/failed 原样返回
    return "cancelled" if outcome == "been cancelled" else outcome


def background_result_event(
    call_id: str, pending: PendingBackgroundTool, status: str,
) -> ToolResultEndEvent:
    """根据后台任务状态构造一个 ToolResultEndEvent，注入事件流让 Agent 看到结果。"""
    # 把内部状态映射到 SDK 的工具结果状态枚举
    state = {
        "completed": ToolResultState.SUCCESS,
        "cancelled": ToolResultState.INTERRUPTED,
    }.get(status, ToolResultState.ERROR)
    return ToolResultEndEvent(
        reply_id=pending["reply_id"],
        tool_call_id=call_id,
        state=state,
        metadata={
            "background_task_id": pending["task_id"],
            "tool_state": status,
        },
    )


class WaitForBackgroundToolsMiddleware(MiddlewareBase):
    """在 Agent 回复结束时等待被 offload 的后台任务完成，并把结果注回事件流。"""

    def __init__(self, background_tools: BackgroundTools, user_id: str):
        self.background = background_tools
        self.user_id = user_id

    async def _wait(
        self, session_id: str, pending: dict[str, PendingBackgroundTool],
    ) -> dict[str, tuple[str, bool]]:
        """轮询等待所有 pending 任务完成，返回 {call_id: (状态, 是否已进 inbox)}。"""
        ready: dict[str, tuple[str, bool]] = {}
        try:
            # 整体最多等 BACKGROUND_WAIT_SECONDS，避免无限阻塞
            async with asyncio.timeout(BACKGROUND_WAIT_SECONDS):
                while len(ready) < len(pending):
                    # 从 Redis inbox 批量拉取已交付的结果
                    inbox = await self.background.bus.queue_read(
                        MessageBusKeys.inbox(session_id), max_count=100,
                    )
                    inbox_by_source = {payload.get("source"): payload for _, payload in inbox}
                    for call_id, item in pending.items():
                        if call_id in ready:
                            continue
                        payload = inbox_by_source.get(item["source"])
                        in_inbox = payload is not None
                        # 结果已展示过（seen）或已进 inbox，都算"有结果"
                        has_result = item["seen"] or in_inbox
                        task = await self.background.manager.get_task(
                            item["task_id"], user_id=self.user_id,
                        )
                        if task is None or task.session_id != session_id:
                            # 任务记录已被清理（过期/淘汰）：不能直接判定失败，
                            # 因为结果可能已经送达。优先用已有的证据推断状态
                            if item["seen"]:
                                status = item.get("result_status", "completed")
                            elif payload is not None:
                                status = _background_hint_status(HintBlock.model_validate(payload).hint)
                            else:
                                status = "lost"
                            ready[call_id] = (status, in_inbox)
                            continue
                        # 任务状态与 inbox 交付是独立写入的，需同时判断：
                        #   - CANCELLED 直接算结束；
                        #   - COMPLETED/FAILED 必须等结果也送达（has_result）才算结束
                        if task.status == TaskStatus.CANCELLED or (
                            task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED)
                            and has_result
                        ):
                            ready[call_id] = (task.status.value, in_inbox)
                    # 还有任务没结束就小睡一下再轮询，避免空转打满 CPU
                    if len(ready) < len(pending):
                        await asyncio.sleep(0.2)
        except TimeoutError:
            # 等待超时：对未结束的任务发起取消，并统一记为 timeout
            for call_id, item in pending.items():
                if call_id not in ready:
                    self.background.manager.cancel_task(item["task_id"])
                    ready[call_id] = ("timeout", False)
        except asyncio.CancelledError:
            # 本协程被取消（如进程关闭）：先取消后台任务再向上抛出，避免任务泄漏
            for item in pending.values():
                self.background.manager.cancel_task(item["task_id"])
            raise
        return ready

    async def on_reply(self, agent, input_kwargs, next_handler):
        """包裹 Agent 的回复事件流：追踪 offload 任务，在回复结束时等待并注入结果。"""
        # pending 清单存在 agent.state.middle_context 里，挂起/恢复后仍能续等
        pending: dict[str, PendingBackgroundTool] = agent.state.middle_context.setdefault(
            BACKGROUND_PENDING_KEY, {},
        )
        async with aclosing(next_handler(**input_kwargs)) as events:
            async for event in events:
                # 工具调用被 offload 时，SDK 会先发一个 tool_state="running" 的占位结束事件
                if isinstance(event, ToolResultEndEvent):
                    task_id = event.metadata.get("background_task_id")
                    if task_id and event.metadata.get("tool_state") == "running":
                        # 用工具名+调用ID 拼出 source，作为与 inbox 结果匹配的键
                        # （与 ToolOffloadMiddleware 写入结果时使用的 source 约定一致）
                        source = json.dumps(
                            {
                                "label": "tool_output",
                                "sublabel": f'{event.metadata["tool_name"]} · {event.tool_call_id}',
                            },
                            ensure_ascii=False,
                        )
                        pending[event.tool_call_id] = {
                            "task_id": task_id,
                            "reply_id": event.reply_id,
                            "source": source,
                            "seen": False,
                        }

                # 后台结果送达时 SDK 会下发一个 HintBlockEvent，source 与上面的约定匹配
                elif isinstance(event, HintBlockEvent):
                    for item in pending.values():
                        if event.source == item["source"]:
                            # 标记已展示，并解析出最终状态
                            item["seen"] = True
                            item["result_status"] = _background_hint_status(event.hint)

                # 回复结束事件：所有工具调用都已产生占位，此时统一等待真实结果
                elif isinstance(event, ReplyEndEvent) and pending:
                    needs_reasoning = False
                    interrupted = event.finished_reason == "interrupted"
                    if interrupted:
                        # 回复被中断（如审批挂起）：取消所有后台任务，直接记 cancelled
                        settled = {}
                        for call_id, item in pending.items():
                            self.background.manager.cancel_task(item["task_id"])
                            settled[call_id] = ("cancelled", False)
                    else:
                        # 正常结束：阻塞等待所有 pending 任务完成
                        settled = await self._wait(agent.state.session_id, pending)

                    for call_id, (status, in_inbox) in settled.items():
                        item = pending.pop(call_id)
                        # 把真实结果作为 ToolResultEndEvent 注入事件流
                        yield background_result_event(call_id, item, status)
                        if in_inbox and not item["seen"]:
                            # 结果进了 inbox 但还没展示过，需要让 Agent 再推理一轮
                            needs_reasoning = True
                        if not interrupted and not in_inbox and not item["seen"]:
                            # 结果既没展示也没进 inbox（超时/丢失/取消）：补一条提示
                            message = {
                                "timeout": "等待后台工具结果超时，已请求取消任务。",
                                "lost": "后台工具的任务记录和结果均已丢失。",
                            }.get(status, "后台工具已取消。")
                            hint = HintBlock(hint=message, source=item["source"])
                            agent.state.append_context(agent.name, [hint])
                            yield HintBlockEvent(
                                reply_id=event.reply_id,
                                block_id=hint.id,
                                source=hint.source,
                                hint=hint.hint,
                            )
                            needs_reasoning = True

                    if needs_reasoning and event.finished_reason == "completed":
                        # 抑制 ReplyEndEvent，让 SDK 继续同一次回复，基于新结果再推理
                        continue

                yield event
