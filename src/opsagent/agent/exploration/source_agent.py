"""Inspect source modules and their declared middleware dependencies."""

from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Self

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import model_validator

from src.opsagent.agent.exploration.model import get_model
from src.opsagent.prompt.SystemPrompt import SOURCE_SYSTEM_PROMPT
from src.opsagent.schemas.profile import (
    DiscoveryError, EvidenceRecord, ProfileRecord, ServiceSource, SourceModule, UnknownItem,
)


class ServiceSourceFinding(ServiceSource):
    service_name: str


class SourceDiscoveryResult(ProfileRecord):
    service_modules: list[SourceModule]
    service_sources: list[ServiceSourceFinding]
    evidence: list[EvidenceRecord]
    unknown_items: list[UnknownItem]
    errors: list[DiscoveryError]
    summary: str

    @model_validator(mode="after")
    def check_relative_paths(self) -> Self:
        paths = [
            path
            for module in self.service_modules
            for path in (module.module_path, module.source_path, module.config_path, module.build_file)
            if path is not None
        ]
        for service in self.service_sources:
            for module, entry in service.modules.items():
                path, sep, line = entry.rpartition(":")
                if not sep or not line.isdecimal() or line.startswith("0"):
                    raise ValueError("源码入口应为模块相对路径及正整数行号")
                paths.extend((module, path))
        for path in paths:
            relative = PurePosixPath(path)
            if not path or relative.is_absolute() or ".." in relative.parts or any(c in path for c in "\\:\x00"):
                raise ValueError("源码路径必须是目录内的相对路径")
        return self


def get_source_agent(tools: Sequence[BaseTool], *, checkpointer: BaseCheckpointSaver | None = None):
    return create_agent(
        model=get_model(),
        tools=list(tools),
        system_prompt=SOURCE_SYSTEM_PROMPT,
        response_format=ToolStrategy(SourceDiscoveryResult, handle_errors=False),
        checkpointer=checkpointer,
    )
