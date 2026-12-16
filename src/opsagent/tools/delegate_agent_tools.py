import json
from collections.abc import Callable
from contextlib import aclosing

from agentscope.message import TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError
from agentscope.tool import ToolBase, ToolChunk, ToolResponse

from src.opsagent.bus.message_bus import MessageBus
from src.opsagent.schemas.chat import ChatConflict
from src.opsagent.schemas.session import DelegateAgentName, SessionRun
from src.opsagent.session.runtime_store import SessionStore
from agentscope.message import HintBlock

DELEGATE_TOOL_NAME = "DelegateTask"
DELEGATE_DELIVERED_KEY = "delegate_delivered_task_ids"

class DelegateTaskArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    agent_name: DelegateAgentName = Field(description="子 Agent 的运行名称。")
    task: str = Field(min_length=1, description="自包含的子任务，包含目标、范围和预期输出。")

class DelegateTaskTool(ToolBase):
    name = DELEGATE_TOOL_NAME
    description = "把独立诊断任务交给子 Agent，入队后立即返回任务 ID。"
    input_schema = DelegateTaskArgs.model_json_schema()
    is_concurrency_safe = True
    is_read_only = False

    def __init__(
        self,
        bus: MessageBus,
        parent_run: SessionRun,
    ) -> None:
        super().__init__()
        self.bus = bus
        self.parent_run = parent_run

    async def check_permissions(self, tool_input, context) -> PermissionDecision:
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="允许提交子任务。",
        )

    async def call(self, *, task: str, agent_name:str ,reply_id: str, call_id: str) -> ToolChunk:
        try:
            task_id = await self.bus.submit_delegate(
                self.parent_run,
                reply_id=reply_id,
                call_id=call_id,
                agent_name = agent_name,
                task=task,
            )
        except ChatConflict as exc:
            return ToolChunk(
                content=[TextBlock(text=str(exc))],
                state=ToolResultState.ERROR,
            )
        except RedisError:
            return ToolChunk(
                content=[TextBlock(text="暂时无法确认子任务是否已入队。")],
                state=ToolResultState.ERROR,
            )

        return ToolChunk(
            content=[TextBlock(text=json.dumps({
                "task_id": task_id,
                "status": "queued",
            }))],
            metadata={"delegate_task_id": task_id},
        )


class DelegateTaskMiddleware(MiddlewareBase):
    def __init__(self, tool: DelegateTaskTool) -> None:
        self.tool = tool

    async def on_acting(self, agent, input_kwargs, next_handler):
        call = input_kwargs["tool_call"]
        if call.name != self.tool.name:
            async with aclosing(next_handler(**input_kwargs)) as events:
                async for event in events:
                    yield event
            return

        try:
            args = DelegateTaskArgs.model_validate_json(call.input)
        except ValidationError:
            chunk = ToolChunk(
                content=[TextBlock(text="请提供非空的子任务描述。")],
                state=ToolResultState.ERROR,
            )
        else:
            chunk = await self.tool.call(
                task=args.task,
                agent_name=args.agent_name,
                reply_id=agent.state.reply_id,
                call_id=call.id,
            )

        chunk.id = call.id
        yield chunk
        yield ToolResponse(id=call.id).append_chunk(chunk)



class DelegateInboxMiddleware(MiddlewareBase):
    def __init__(self, store: SessionStore, parent_run: SessionRun) -> None:
        self.store = store
        self.parent_run = parent_run

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        parent = await self.store.get_run(self.parent_run.trigger.key)
        if parent is not None and parent.turn.id == self.parent_run.turn.id:
            delivered = agent.state.middle_context.setdefault(DELEGATE_DELIVERED_KEY, [])

            for task_id, task in parent.delegate_tasks.items():
                if task.status == "queued" or task_id in delivered:
                    continue

                text = task.error if task.status == "failed" else task.result
                agent.state.append_context(agent.name, [
                    HintBlock(
                        source="delegate_result",
                        hint=f"子任务 {task_id}（{task.status}）\n{text or '无文本结果'}",
                    ),
                ])
                delivered.append(task_id)

        async with aclosing(next_handler(**input_kwargs)) as events:
            async for event in events:
                yield event