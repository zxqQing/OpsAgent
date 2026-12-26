import os

from agentscope.agent import Agent
from agentscope.credential import OpenAICredential
from agentscope.model import OpenAIChatModel
from agentscope.tool import Toolkit

from src.opsagent.prompt.SystemPrompt import REFLECT_SYSTEM_PROMPT
from src.opsagent.tools.memory_tools import GetMemory, load_memory_index


def load_reflect_agent(project_id: str) -> Agent:
    system_prompt = REFLECT_SYSTEM_PROMPT + load_memory_index(project_id)

    return Agent(
        # Agent 名称，仅用于标识。
        name="ReflectAgent",
        system_prompt=system_prompt,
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
        toolkit=Toolkit(tools=[GetMemory(project_id)]),
    )
