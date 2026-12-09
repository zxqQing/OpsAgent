from contextlib import ExitStack
from typing import TypedDict

from langgraph.checkpoint.memory import InMemorySaver


class DiscoveryContext(TypedDict, total=False):
    """本次图运行使用的连接、资源和 Agent 会话检查点。"""

    ssh_password: str
    ssh_private_key: str
    environment: object  # 运行期间的 Environment，由图入口管理
    source_resources: ExitStack
    agent_checkpointer: InMemorySaver
