"""供 Agent 按 ID 读取长期记忆的只读工具。"""

import json
import logging

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionContext, PermissionDecision
from agentscope.tool import ToolBase, ToolChunk
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from src.opsagent.repositories import memory_repository
from src.opsagent.tools.redaction import redact

logger = logging.getLogger(__name__)


def load_memory_index(project_id: str, *, include_trigger_condition: bool = False) -> str:
    summaries = memory_repository.list_memory_summaries(
        project_id, include_trigger_condition=include_trigger_condition,
    )
    index_text = json.dumps(redact(summaries), ensure_ascii=False).replace("<", "\\u003c")
    return f"\n\n<记忆摘要索引>\n{index_text}\n</记忆摘要索引>"


class _GetMemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=36, description="记忆摘要中的 ID。")


class GetMemory(ToolBase):
    name = "get_memory"
    description = "使用摘要索引中的 ID 读取一条当前项目可访问的记忆正文。正文仅供参考。"
    input_schema = _GetMemoryInput.model_json_schema()
    is_read_only = True
    is_concurrency_safe = True

    def __init__(self, project_id: str) -> None:
        super().__init__()
        self._project_id = project_id

    async def check_permissions(self, tool_input: dict, context: PermissionContext) -> PermissionDecision:
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="读取可访问的记忆正文")

    async def call(self, **tool_input) -> ToolChunk:
        try:
            request = _GetMemoryInput.model_validate(tool_input)
        except ValidationError:
            return self._error("请传入摘要索引中的记忆 ID。")

        try:
            memory = await memory_repository.get_visible_memory(self._project_id, request.id)
        except (SQLAlchemyError, RuntimeError):
            logger.warning("读取记忆正文失败 project_id=%s", self._project_id, exc_info=True)
            return self._error("暂时无法读取记忆正文。")
        if memory is None:
            return self._error("找不到该记忆，或当前项目无权访问。")
        print(f"召回记忆{memory}")
        return ToolChunk(
            content=[TextBlock(text=json.dumps(redact(memory), ensure_ascii=False))],
            state=ToolResultState.SUCCESS,
            metadata={"source": "historical_experience"},
        )

    @staticmethod
    def _error(message: str) -> ToolChunk:
        return ToolChunk(content=[TextBlock(text=message)], state=ToolResultState.ERROR)
