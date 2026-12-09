"""一次盘点业务服务和中间件的运行环境。"""

from collections.abc import Sequence

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import Field

from src.opsagent.agent.exploration.model import get_model
from src.opsagent.prompt.SystemPrompt import SERVICE_SYSTEM_PROMPT
from src.opsagent.schemas.profile import (
    CapabilityRecord, ConfigRecord, ConnectivityRecord, DiscoveryError, EvidenceRecord,
    LogSourceRecord, MiddlewareRecord, MonitoringSourceRecord, ProfileRecord,
    RequiredConfigurationRecord, ServiceInstanceRecord, ServiceRecord, UnknownItem,
)


class ServiceDiscoveryResult(ProfileRecord):
    services: list[ServiceRecord] = Field(description="项目逻辑服务及确认程度")
    service_instances: list[ServiceInstanceRecord] = Field(description="业务服务的进程、容器或系统服务实例")
    middleware: list[MiddlewareRecord] = Field(description="已识别的项目中间件及对应的运行容器")
    config_files: list[ConfigRecord] = Field(description="业务服务和中间件的部署配置路径")
    log_sources: list[LogSourceRecord] = Field(description="业务服务和中间件的日志来源及验证结果")
    health_endpoints: list[MonitoringSourceRecord] = Field(description="业务服务和中间件的健康检查入口")
    connectivity: list[ConnectivityRecord] = Field(default_factory=list, description="中间件实际验证的连通或访问状态")
    capabilities: list[CapabilityRecord] = Field(default_factory=list, description="中间件的诊断能力及验证状态")
    required_configuration: list[RequiredConfigurationRecord] = Field(
        default_factory=list, description="还缺少的认证或权限条件"
    )
    evidence: list[EvidenceRecord] = Field(description="结论对应的来源和观测摘要")
    unknown_items: list[UnknownItem] = Field(description="无法确认的服务信息及原因")
    errors: list[DiscoveryError] = Field(description="工具调用或权限错误")
    summary: str


def get_service_agent(tools: Sequence[BaseTool], *, checkpointer: BaseCheckpointSaver | None = None):
    """组装运行环境 Agent，工具绑定当前部署环境。"""
    return create_agent(
        model=get_model(),
        tools=list(tools),
        system_prompt=SERVICE_SYSTEM_PROMPT,
        response_format=ToolStrategy(ServiceDiscoveryResult, handle_errors=False),
        checkpointer=checkpointer,
    )
