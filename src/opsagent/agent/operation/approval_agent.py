"""用独立的 Agent 预审单次工具调用。"""

import os

from agentscope.agent import Agent
from agentscope.credential import OpenAICredential
from agentscope.message import UserMsg
from agentscope.model import OpenAIChatModel

from src.opsagent.prompt.SystemPrompt import APPROVAL_SYSTEM_PROMPT
from src.opsagent.schemas.approval import ToolDecision


async def approval_tool_call(toolcall: str) -> bool:
    model = OpenAIChatModel(
        credential=OpenAICredential(
            api_key=os.environ["ZHIPU_API_KEY"],
            base_url=os.getenv("ZHIPU_BASE_URL") or "https://open.bigmodel.cn/api/paas/v4",
        ),
        model="glm-5.3-flash",
        stream=False,
    )
    async with model.client:
        # 每次审批使用独立上下文，避免先前调用影响当前决定。
        agent = Agent(
            name="ApprovalAgent",
            system_prompt=APPROVAL_SYSTEM_PROMPT,
            model=model,
        )
        reply = await agent.reply(UserMsg(name="user", content=toolcall),structured_schema=ToolDecision)
    decision=ToolDecision.model_validate(reply.structured_output)
    print(f"AI 审批模型输出: {decision!r}", flush=True)
    return decision.decision == "allow"
