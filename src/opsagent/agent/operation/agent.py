import asyncio
import json
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass

from agentscope.agent import Agent, ContextConfig
from agentscope.app.middleware import ToolOffloadMiddleware
from agentscope.credential import OpenAICredential
from agentscope.event import (
    AgentEvent, ConfirmResult, RequireUserConfirmEvent, UserConfirmResultEvent,
)
from agentscope.message import Msg, ToolCallBlock
from agentscope.middleware import SteeringQueue, SteeringMiddleware
from agentscope.model import OpenAIChatModel
from agentscope.permission import PermissionContext, PermissionMode
from agentscope.state import AgentState
from agentscope.tool import Bash, Edit, Read, Toolkit, Write

from src.opsagent.agent.operation.approval_agent import approval_tool_call
from src.opsagent.prompt.SystemPrompt import build_diagnosis_system_prompt
from src.opsagent.repositories import project_repository
from src.opsagent.schemas.project import Project

# 单个工具调用的 AI 初审超时时间，超时视为未通过并转人工。
AI_APPROVAL_TIMEOUT_SECONDS = 15


@dataclass
class ApprovalRequest:
    """保存这一批工具调用的 AI 初审结果，供人工决定后恢复。"""

    reply_id: str
    calls: list[ToolCallBlock]
    ai_decisions: list[bool]

    @property
    def tool_calls(self) -> list[ToolCallBlock]:
        return [call for call, approved in zip(self.calls, self.ai_decisions) if not approved]

    def resolve(self, confirmed: bool) -> UserConfirmResultEvent:
        return UserConfirmResultEvent(
            reply_id=self.reply_id,
            confirm_results=[
                ConfirmResult(confirmed=approved or confirmed, tool_call=call)
                for call, approved in zip(self.calls, self.ai_decisions)
            ],
        )


async def load_agent(project_id: str, session_id: str, saved_state: dict | None) -> Agent:
    """从上一轮诊断的状态构建 Agent。"""
    project = await project_repository.get_by_id(project_id)
    if project is None:
        raise ValueError("项目不存在")
    state = (
        AgentState.model_validate(saved_state)
        if saved_state
        else AgentState(session_id=session_id)
    )

    # 新一轮重置权限上下文，审批恢复复用该轮的 Agent。
    state.permission_context = PermissionContext(mode=PermissionMode.DEFAULT)
    return _build_agent(state, project)


def _build_agent(state: AgentState, project: Project | None) -> Agent:
    """根据会话状态和项目档案构建本轮诊断 Agent。"""
    # 返回新的 Agent 实例，状态从 Redis 恢复。
    return Agent(
        # Agent 名称，仅用于标识。
        name="Agent",
        # 诊断系统提示词，项目档案作为背景注入。
        system_prompt=build_diagnosis_system_prompt(project),
        # 模型客户端，配置全部来自环境变量。
        model=OpenAIChatModel(
            # 模型凭据，同样来自环境变量，避免写死在代码里。
            credential=OpenAICredential(
                # 模型服务 API Key。
                api_key=os.getenv("ZHIPU_API_KEY"),
                # 模型服务地址。
                base_url=os.getenv("ZHIPU_BASE_URL"),
            ),
            # 使用的模型名称。
            model=os.getenv("ZHIPU_MODEL"),
        ),
        # 恢复出来的会话状态。
        state=state,
        # 可用工具集合：命令执行和文件读写。
        toolkit=Toolkit(tools=[Bash(), Read(), Write(), Edit()]),
        # 上下文压缩配置，避免长会话撑爆模型窗口。
        context_config=ContextConfig(
            # 使用 70% 上下文时触发压缩。
            trigger_ratio=0.7,
            # 压缩后保留最近 20% 的内容。
            reserve_ratio=0.2,
            # 工具结果超过 1000 token 时截断。
            tool_result_limit=1000,
            # 最多保留 5 张图片。
            max_image_num=5,
        ),
        # 启用 Steering，允许在运行中注入用户引导消息。
        middlewares=[SteeringMiddleware(SteeringQueue()),ToolOffloadMiddleware],
    )


async def _ai_approves(call: ToolCallBlock) -> bool:
    """让 AI 先做一次初审；调用失败或超时统一转人工。"""
    try:
        # 把工具名、参数和工作目录整理成审批 Agent 的输入。
        toolcall = json.dumps({
            # 待执行的工具名。
            "tool": call.name,
            # 工具参数从 JSON 字符串解析成对象。
            "arguments": json.loads(call.input),
            # 当前工作目录，帮助审批 Agent 判断命令影响范围。
            "working_directory": os.getcwd(),
        }, ensure_ascii=False)
        # 给 AI 审批设置超时，避免阻塞整轮诊断。
        async with asyncio.timeout(AI_APPROVAL_TIMEOUT_SECONDS):
            # 返回 AI 的审批结论。
            return await approval_tool_call(toolcall)
    except Exception as error:
        # 调用失败、审批超时或参数无法解析时，统一交给人工审批。
        logging.getLogger(__name__).warning("AI 工具审批转人工（%s）", type(error).__name__)
        # 返回 False 表示 AI 未放行，后续会进入人工审批队列。
        return False


async def agent_loop(
    agent: Agent, next_input: Msg | UserConfirmResultEvent,
) -> AsyncGenerator[AgentEvent | ApprovalRequest, None]:
    """消费 Agent 事件流，直到本轮结束或需要人工审批。
    每次循环做四件事：
    1. 转发 Agent 产出的事件，跳过消息对象和待确认事件；
    2. 收集本轮所有 RequireUserConfirmEvent；
    3. 流结束后对所有待审工具调用并发做 AI 初审；
    4. 全部通过则把确认结果喂回 Agent 继续循环；
       否则产出一个 ApprovalRequest 并结束生成器，等人工决定后
       用新的 UserConfirmResultEvent 重新调用本函数恢复执行。
    """
    while True:
        # 收集本轮出现的所有待确认调用，可能不止一个。
        pending: list[RequireUserConfirmEvent] = []
        # 消费一段 Agent 事件流；提前结束时由 aclosing 负责关闭底层流。
        async with aclosing(agent.reply_stream(next_input)) as events:
            async for event in events:
                if isinstance(event, RequireUserConfirmEvent):
                    # 待确认事件不直接下发，先攒起来统一处理。
                    pending.append(event)
                elif not isinstance(event, Msg):
                    # 消息对象只用于内部上下文，不作为前端事件转发。
                    yield event
        # 没有任何待确认调用，说明本轮已经自然结束。
        if not pending:
            return
        # 把多个待确认事件里的工具调用合平成一份清单。
        calls = [call for event in pending for call in event.tool_calls]
        # 并发做 AI 初审，单个失败会由 _ai_approves 转成 False。
        ai_decisions = await asyncio.gather(*(_ai_approves(call) for call in calls))
        # 记录本批调用的归属回复和初审结论，供人工审批与恢复使用。
        approval = ApprovalRequest(pending[0].reply_id, calls, ai_decisions)
        if not all(ai_decisions):
            # 只要有一个未通过初审，就把整批交给人工，生成器到此结束。
            yield approval
            return
        # 全部通过初审：构造确认结果继续循环，不打断本轮。
        # 解析成UserConfirmResultEvent
        next_input = approval.resolve(False)
