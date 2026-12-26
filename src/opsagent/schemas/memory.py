from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import CHAR, CheckConstraint, FetchedValue, Index, String, Text, text
from sqlalchemy.dialects.mysql import DATETIME, MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from src.opsagent.database.base import Base

MemoryType = Literal["troubleshooting", "tool", "preference"]
GlobalMemoryType = Literal["tool", "preference"]
NonEmptyText = Annotated[str, Field(min_length=1)]


class Memory(Base):
    """项目排查经验、跨项目工具经验和用户偏好。"""

    __tablename__ = "memory"
    __table_args__ = (
        CheckConstraint(
            "(type = 'troubleshooting' AND project_id IS NOT NULL) OR "
            "(type IN ('tool', 'preference') AND project_id IS NULL)",
            name="ck_memory_scope",
        ),
        Index("ix_memory_project_type_updated", "project_id", "type", "updated_at"),
        Index("ix_memory_type_updated", "type", "updated_at"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "comment": "长期记忆"},
    )

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True, default=lambda: str(uuid4()))
    project_id: Mapped[str | None] = mapped_column(String(36), comment="项目排查经验所属项目")
    type: Mapped[MemoryType] = mapped_column(
        String(24, collation="utf8mb4_bin"),
        comment="troubleshooting 项目排查经验，tool 跨项目工具经验，preference 跨项目用户偏好",
    )
    title: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(Text, comment="检索结果展示用的摘要")
    trigger_condition: Mapped[str | None] = mapped_column(Text, comment="适用场景或触发条件")
    content: Mapped[str] = mapped_column(MEDIUMTEXT, comment="Markdown 正文")
    session_id: Mapped[str | None] = mapped_column(
        String(128, collation="utf8mb4_bin"), comment="来源会话 ID",
    )
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=text("CURRENT_TIMESTAMP(6)"))
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        server_default=text("CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)"),
        server_onupdate=FetchedValue(),
    )


class MemoryDraft(BaseModel):
    """待新增或合并更新的长期记忆。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    summary: NonEmptyText
    trigger_condition: NonEmptyText | None = None
    content: NonEmptyText


class GlobalMemoryDecision(BaseModel):
    """对某一类全局记忆的新增或合并更新。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    type: GlobalMemoryType
    action: Literal["create", "update"]
    memory_id: NonEmptyText | None = None
    draft: MemoryDraft

    @model_validator(mode="after")
    def validate_memory_id(self) -> Self:
        if self.action == "update" and self.memory_id is None:
            raise ValueError("更新全局记忆必须提供已有的 memory_id")
        if self.action == "create" and self.memory_id is not None:
            raise ValueError("新增全局记忆的 memory_id 由后端生成")
        return self


class ReflectionDecision(BaseModel):
    """针对一个排查问题的长期记忆和 Redis 暂存决策。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["skip", "defer", "create", "update"]
    issue_id: NonEmptyText | None = None
    memory_id: NonEmptyText | None = None
    pending_action: Literal["keep", "save", "clear"]
    pending_summary: NonEmptyText | None = None
    draft: MemoryDraft | None = None

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        requires_draft = self.action in ("create", "update")
        if requires_draft != (self.draft is not None):
            raise ValueError("create 和 update 必须提供 draft，skip 和 defer 的 draft 必须为空")
        if self.action == "update" and self.memory_id is None:
            raise ValueError("update 必须提供已有的 memory_id")
        if self.action == "create" and self.memory_id is not None:
            raise ValueError("create 的 memory_id 由后端生成")
        if self.action == "defer" and self.pending_action != "save":
            raise ValueError("defer 必须保存累计排查摘要")
        if (self.pending_action == "save") != (self.pending_summary is not None):
            raise ValueError("save 必须提供 pending_summary，keep 和 clear 的 pending_summary 必须为空")
        return self


class ReflectionResult(BaseModel):
    """反思 Agent 对本轮涉及的问题给出的结构化输出。"""

    model_config = ConfigDict(extra="forbid")

    decisions: list[ReflectionDecision]
    global_decisions: list[GlobalMemoryDecision] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_global_types(self) -> Self:
        if len({decision.type for decision in self.global_decisions}) != len(self.global_decisions):
            raise ValueError("每轮每种全局记忆最多提交一项决策")
        return self
