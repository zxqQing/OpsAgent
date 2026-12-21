"""读取当前项目的历史排障经验。"""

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


class _ExperienceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    experience_id: str = Field(min_length=1, max_length=36, description="项目历史排障经验摘要中的 experience_id。")


class GetTroubleshootingExperience(ToolBase):
    name = "get_troubleshooting_experience"
    description = "按经验摘要中的 experience_id 读取当前项目的排查步骤、无效尝试和脱敏证据。历史经验仅供参考。"
    input_schema = _ExperienceInput.model_json_schema()
    is_read_only = True
    is_concurrency_safe = True

    def __init__(self, project_id: str) -> None:
        super().__init__()
        self._project_id = project_id

    async def check_permissions(self, tool_input: dict, context: PermissionContext) -> PermissionDecision:
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="允许读取当前项目的排障经验。")

    async def call(self, **tool_input) -> ToolChunk:
        try:
            request = _ExperienceInput.model_validate(tool_input)
        except ValidationError:
            return self._result({"error": "请传入摘要中的 experience_id。"}, success=False)

        try:
            experience = await memory_repository.get_active_experience(self._project_id, request.experience_id)
        except (SQLAlchemyError, RuntimeError):
            logger.exception("读取排障经验失败")
            return self._result({"error": "暂时无法读取排障经验。"}, success=False)
        if experience is None:
            return self._result({"error": "当前项目没有这条可读取的排障经验。"}, success=False)

        return self._result(redact({
            "experience_id": experience.id,
            "title": experience.title,
            "scope_type": experience.scope_type,
            "scope_key": experience.scope_key,
            "anomaly_key": experience.anomaly_key,
            "trigger_condition": experience.trigger_condition,
            "steps": experience.steps,
            "failed_attempts": experience.failed_attempts or [],
            "evidence": [{"type": item["type"], "summary": item["summary"]} for item in experience.evidence or []],
            "last_verified_at": experience.last_verified_at.isoformat() if experience.last_verified_at else None,
        }))

    @staticmethod
    def _result(payload: dict, *, success: bool = True) -> ToolChunk:
        return ToolChunk(
            content=[TextBlock(text=json.dumps(payload, ensure_ascii=False))],
            state=ToolResultState.SUCCESS if success else ToolResultState.ERROR,
            metadata={"source": "historical_experience"},
        )
