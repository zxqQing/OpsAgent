import asyncio
import json
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass

from agentscope.agent import Agent, ContextConfig
from agentscope.app.message_bus import MessageBus as AgentMessageBus
from agentscope.app.middleware import InboxMiddleware
from agentscope.credential import OpenAICredential
from agentscope.event import (
    AgentEvent, ConfirmResult, CustomEvent, RequireUserConfirmEvent, UserConfirmResultEvent,
    RequireExternalExecutionEvent, ExternalExecutionResultEvent,
)
from agentscope.message import Msg, ToolCallBlock, ToolCallState
from agentscope.middleware import MiddlewareBase, SteeringMiddleware, SteeringSource
from agentscope.model import OpenAIChatModel
from agentscope.permission import PermissionContext, PermissionMode
from agentscope.state import AgentState
from agentscope.tool import Bash, Edit, Read, Toolkit, Write, ToolBase, AskUser, PowerShell, Glob, Grep
from sqlalchemy.exc import SQLAlchemyError

from src.opsagent.agent.operation.approval_agent import approval_tool_call
from src.opsagent.memory.memory_service import  get_global_memory
from src.opsagent.prompt.SystemPrompt import build_diagnosis_system_prompt, SCHEDULED_SYSTEM_PROMPT, \
    DELEGATE_DIAGNOSIS_SYSTEM_PROMPT
from src.opsagent.repositories import project_repository
from src.opsagent.runtime.steering import agent_session_id
from src.opsagent.schemas.profile import StoredProjectProfile
from src.opsagent.schemas.project import Project
from src.opsagent.tools.delegate_agent_tools import DelegateTaskTool, DelegateTaskMiddleware, DelegateInboxMiddleware
from src.opsagent.tools.environment import Environment
from src.opsagent.tools.inspection_tools import ReadProjectLogs, GetContainerStatus
from src.opsagent.tools.memory_tools import GetMemory, load_memory_index
from src.opsagent.tools.windows_job_backend import WindowsJobBackend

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

@dataclass
class ExternalRequest:
    reply_id: str
    calls: list[ToolCallBlock]

async def load_agent(
    project_id: str,
    session_id: str,
    saved_state: dict | None,
    *,
    steering: SteeringSource,
    resume: bool = False,
    inbox_bus: AgentMessageBus | None = None,
    delegate_tool :DelegateTaskTool| None = None,
    delegate_inbox: DelegateInboxMiddleware | None = None,
) -> Agent:
    """从上一轮诊断的状态构建 Agent。"""
    project = await project_repository.get_by_id(project_id)
    if project is None:
        raise ValueError("项目不存在")
    state = (
        AgentState.model_validate(saved_state)
        if saved_state
        else AgentState(session_id=session_id)
    )

    if not resume:
        state.permission_context = PermissionContext(mode=PermissionMode.DEFAULT)
    key = project_id, session_id
    state.session_id = agent_session_id(key)

    try:
        global_memory_prompt = await asyncio.to_thread(get_global_memory)
    except (SQLAlchemyError, RuntimeError) as error:
        logging.getLogger(__name__).warning("加载全局记忆失败（%s）", type(error).__name__)
        global_memory_prompt = ""

    try:
        memory_index = await asyncio.to_thread(load_memory_index, project.id, include_trigger_condition=True)
    except (SQLAlchemyError, RuntimeError) as error:
        logging.getLogger(__name__).warning("加载诊断记忆索引失败（%s）", type(error).__name__)
        memory_index = ""

    return _build_agent(
        state, project, steering=steering, inbox_bus=inbox_bus,
        delegate_tool=delegate_tool, delegate_inbox=delegate_inbox, memory_index=memory_index,
        global_memory_prompt=global_memory_prompt,
    )


def _build_agent(
    state: AgentState,
    project: Project | None,
    *,
    steering: SteeringSource,
    inbox_bus: AgentMessageBus | None = None,
    delegate_tool :DelegateTaskTool| None = None,
    delegate_inbox: DelegateInboxMiddleware | None = None,
    memory_index: str = "",
    global_memory_prompt: str = "",
) -> Agent:
    tools: list[ToolBase] = [Bash(backend=WindowsJobBackend()),PowerShell(), Read(), Write(), Edit(),Glob(),Grep(),AskUser()]
    if project is not None:
        tools.append(GetMemory(project.id))
    middlewares: list[MiddlewareBase] = [SteeringMiddleware(steering)]
    if delegate_tool is not None:
        tools.append(delegate_tool)
        middlewares.append(DelegateTaskMiddleware(delegate_tool))
    if inbox_bus is not None:
        middlewares.append(InboxMiddleware(message_bus=inbox_bus))
    if delegate_inbox is not None:
        middlewares.append(delegate_inbox)
    # 返回新的 Agent 实例，状态从 Redis 恢复。
    return Agent(
        # Agent 名称，仅用于标识。
        name="Agent",
        # 诊断系统提示词，项目档案作为背景注入。
        system_prompt=global_memory_prompt + build_diagnosis_system_prompt(project) + memory_index,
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
        toolkit=Toolkit(tools=tools),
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
        middlewares=middlewares,
    )
async def load_scheduled_agent(env: Environment, profile: StoredProjectProfile) -> Agent:
    # 必须构造状态实例，直接给 AgentState 类赋值会污染全局类属性
    state = AgentState()
    # 只读模式：读类工具与可识别的只读命令自动放行，写操作直接拒绝；
    # 不能用 DEFAULT，无人值守下工具调用会挂起等待人工审批
    state.permission_context = PermissionContext(mode=PermissionMode.DONT_ASK)
    return Agent(
        # Agent 名称，仅用于标识。
        name="Scheduled-Agent",
        system_prompt=SCHEDULED_SYSTEM_PROMPT,
        # 诊断系统提示词，项目档案作为背景注入。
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
        # 可用工具集合：只读模式下仅保留读类工具与可识别只读命令的 Bash
        toolkit=Toolkit(tools=[
            ReadProjectLogs(env, profile),
            GetContainerStatus(env, profile),
        ]),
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
    )


async def load_delegate_agent(
    project_id: str,
    session_id: str,
    saved_state: dict | None,
    agent_name:str,
    *,
    resume: bool = False,
) -> Agent:
    """从子会话的独立状态构建委派 Agent。"""
    project = await project_repository.get_by_id(project_id)
    if project is None:
        raise ValueError("项目不存在")
    internal_session_id = agent_session_id((project_id, session_id))
    state = (
        AgentState.model_validate(saved_state)
        if saved_state is not None
        else AgentState(session_id=internal_session_id)
    )
    state.session_id = internal_session_id

    name = agent_name
    if resume:
        # 旧的子 run 可能由通用 Agent 挂起。SDK 按回复作者查找待审批调用。
        legacy_reply = state.get_reply_message("Agent")
        if legacy_reply is not None:
            legacy_reply.name = name
    else:
        state.permission_context = PermissionContext(mode=PermissionMode.DEFAULT)
    tools: list[ToolBase] = [Bash(backend=WindowsJobBackend()), PowerShell(), Read(), Write(), Edit(), Glob(), Grep()]
    return Agent(
        # Agent 名称，仅用于标识。
        name=name,
        # 诊断系统提示词，项目档案作为背景注入。
        system_prompt=build_diagnosis_system_prompt(project, system_prompt=DELEGATE_DIAGNOSIS_SYSTEM_PROMPT),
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
        toolkit=Toolkit(tools=tools),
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
    agent: Agent,
    next_input: Msg | UserConfirmResultEvent | ExternalExecutionResultEvent | None,
    *,
    yield_final_msg: bool = False,
) -> AsyncGenerator[AgentEvent | ApprovalRequest | ExternalRequest | Msg, None]:
    """推进 Agent，直到完成、需要人工审批或需要用户回答。"""
    while True:
        resumed_reply_id = next_input.reply_id if isinstance(next_input, (UserConfirmResultEvent, ExternalExecutionResultEvent)) else None
        # 消费一段 Agent 事件流；提前结束时由 aclosing 负责关闭底层流。
        async with aclosing(agent.reply_stream(next_input, yield_final_msg=yield_final_msg)) as events:
            async for event in events:
                # SDK 在恢复流产出首个事件前已经重开追问窗口。
                if resumed_reply_id is not None:
                    yield CustomEvent(name="steering_open", value={"reply_id": resumed_reply_id})
                    resumed_reply_id = None
                if isinstance(event, (RequireUserConfirmEvent, RequireExternalExecutionEvent)):
                    continue
                if isinstance(event, Msg) and not yield_final_msg:
                    continue
                yield event
        # 同批审批可能在 AskUser 恢复前已发出，SDK 恢复流不会重发旧事件。
        awaiting = agent.state.get_awaiting_tool_calls(agent.name)
        if not awaiting:
            return
        reply_id = agent.state.reply_id
        yield CustomEvent(name="steering_closed", value={"reply_id": reply_id})
        external_calls = [call for call in awaiting if call.state == ToolCallState.SUBMITTED]
        if external_calls:
            yield ExternalRequest(reply_id, external_calls)
            return
        calls = [call for call in awaiting if call.state == ToolCallState.ASKING]
        # 并发做 AI 初审，单个失败会由 _ai_approves 转成 False。
        ai_decisions = await asyncio.gather(*(_ai_approves(call) for call in calls))
        # 记录本批调用的归属回复和初审结论，供人工审批与恢复使用。
        approval = ApprovalRequest(reply_id, calls, ai_decisions)
        if not all(ai_decisions):
            # 只要有一个未通过初审，就把整批交给人工，生成器到此结束。
            yield approval
            return
        # 全部通过初审：构造确认结果继续循环，不打断本轮。
        # 解析成UserConfirmResultEvent
        next_input = approval.resolve(False)
