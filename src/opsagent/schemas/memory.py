from datetime import datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import CHAR, JSON, FetchedValue, Index, String, Text, text
from sqlalchemy.dialects.mysql import DATETIME, INTEGER
from sqlalchemy.orm import Mapped, mapped_column

from src.opsagent.database.base import Base


class TroubleshootingExperience(Base):
    """项目内可跨会话召回的排障经验。"""

    __tablename__ = "troubleshooting_experience"
    __table_args__ = (
        Index(
            "uk_experience_procedure",
            "project_id", "scope_type", "scope_key", "procedure_key",
            unique=True,
        ),
        Index(
            "ix_experience_anomaly",
            "project_id", "anomaly_key", "status", "last_verified_at",
        ),
        Index(
            "ix_experience_scope",
            "project_id", "scope_type", "scope_key", "status", "last_verified_at",
        ),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "comment": "项目级排障经验",
        },
    )

    id: Mapped[str] = mapped_column(
        CHAR(36),
        primary_key=True,
        default=lambda: str(uuid4()),
        comment="排障经验 UUID",
    )
    project_id: Mapped[str] = mapped_column(
        String(36), comment="所属项目 ID，对应 project.id",
    )
    status: Mapped[str] = mapped_column(
        String(16),
        server_default=text("'pending'"),
        comment="状态：pending 待验证，active 可召回，stale 待复核",
    )
    scope_type: Mapped[str] = mapped_column(
        String(16),
        server_default=text("'service'"),
        comment="作用域类型：service/host/container/middleware/project",
    )
    scope_key: Mapped[str] = mapped_column(
        String(128), comment="作用域标识，例如 rb-order",
    )
    procedure_key: Mapped[str] = mapped_column(
        String(128), comment="固定排障方法标识，例如 diagnose_hikari_pool_timeout",
    )
    title: Mapped[str] = mapped_column(
        String(200), comment="排障经验标题",
    )
    anomaly_key: Mapped[str | None] = mapped_column(
        String(128), comment="标准化异常标识，例如 hikaripool_timeout",
    )
    trigger_condition: Mapped[str] = mapped_column(
        Text, comment="适用条件，包括故障现象、报错和指标特征",
    )
    steps: Mapped[list[dict[str, str]]] = mapped_column(
        JSON, comment="有序排查步骤，包含 action、expect、on_fail",
    )
    evidence: Mapped[list[dict[str, str]] | None] = mapped_column(
        JSON(none_as_null=True), comment="脱敏验证依据，包含 type、summary、ref",
    )
    failed_attempts: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True), comment="无效或只能临时缓解的尝试",
    )
    hit_count: Mapped[int] = mapped_column(
        INTEGER(unsigned=True),
        server_default=text("0"),
        comment="被召回并注入诊断上下文的次数",
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DATETIME(fsp=6), comment="当前经验最近一次通过验证的时间",
    )
    created_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        server_default=text("CURRENT_TIMESTAMP(6)"),
        comment="创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        server_default=text("CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)"),
        server_onupdate=FetchedValue(),
        comment="最后更新时间",
    )


class TroubleshootingIncident(Base):
    """一次排查事件及其跨轮累积的排查进展。"""

    __tablename__ = "troubleshooting_incident"
    __table_args__ = (
        Index("ix_incident_session_activity", "project_id", "session_id", "updated_at"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "comment": "排查事件及累计摘要",
        },
    )

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True, default=lambda: str(uuid4()))
    project_id: Mapped[str] = mapped_column(String(36))
    session_id: Mapped[str] = mapped_column(String(128, collation="utf8mb4_bin"))
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(
        String(20),
        server_default=text("'investigating'"),
        comment="investigating 排查中，diagnosed 已定位，resolved 已恢复，closed 已关闭",
    )
    scope_type: Mapped[str | None] = mapped_column(
        String(16), comment="作用域类型，尚未识别时为空",
    )
    scope_key: Mapped[str | None] = mapped_column(
        String(128), comment="作用域标识，尚未识别时为空",
    )
    anomaly_key: Mapped[str | None] = mapped_column(String(128), comment="标准化异常标识")
    summary: Mapped[str] = mapped_column(Text, comment="当前累计排查摘要")
    findings: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), comment="已确认事实")
    hypotheses: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), comment="待验证假设")
    evidence: Mapped[list[dict[str, str]] | None] = mapped_column(
        JSON(none_as_null=True), comment="脱敏关键证据，包含 type、summary、ref",
    )
    failed_attempts: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True), comment="无效尝试和已排除方向",
    )
    next_steps: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), comment="下一步排查")
    root_cause: Mapped[str | None] = mapped_column(Text, comment="已确认根因")
    solution: Mapped[str | None] = mapped_column(Text, comment="采取的解决措施")
    turn_ids: Mapped[list[str]] = mapped_column(JSON, comment="已归入该事件的对话轮次 ID")
    revision: Mapped[int] = mapped_column(
        INTEGER(unsigned=True), server_default=text("1"), comment="当前排查内容版本",
    )
    experience_signals: Mapped[dict[str, dict] | None] = mapped_column(
        JSON(none_as_null=True), comment="按轮次保存经验信号及提炼结果",
    )
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), server_default=text("CURRENT_TIMESTAMP(6)"))
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        server_default=text("CURRENT_TIMESTAMP(6)"),
        comment="最近排查进展时间，由业务层在更新排查内容时写入",
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6), comment="确认故障恢复的时间")


ExperienceScopeType = Literal["service", "host", "container", "middleware", "project"]
NonEmptyText = Annotated[str, Field(min_length=1)]
ScopeKey = Annotated[str, Field(min_length=1, max_length=128)]
AnomalyKey = Annotated[str, Field(min_length=1, max_length=128)]


class ExperienceStep(BaseModel):
    """可复用的排查步骤和结果分支。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: NonEmptyText
    expect: NonEmptyText | None = None
    on_fail: NonEmptyText | None = None


class ExperienceEvidence(BaseModel):
    """脱敏证据摘要及其在排障轨迹中的引用。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    type: NonEmptyText
    summary: NonEmptyText
    ref: NonEmptyText


class ExperienceContent(BaseModel):
    """经验 Agent 提取的可复用方法。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    trigger_condition: NonEmptyText
    steps: list[ExperienceStep] = Field(min_length=1)
    failed_attempts: list[NonEmptyText] = Field(default_factory=list)


class ExperienceProposal(ExperienceContent):
    evidence_refs: list[NonEmptyText] = Field(min_length=1)


class ExperienceDraft(ExperienceContent):
    scope_type: ExperienceScopeType
    scope_key: ScopeKey
    anomaly_key: AnomalyKey
    evidence: list[ExperienceEvidence] = Field(min_length=1)


class IncidentDraft(BaseModel):
    """反思 Agent 提交的累计排查进展。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    status: Literal["investigating", "diagnosed", "resolved", "closed"]
    scope_type: ExperienceScopeType | None = None
    scope_key: ScopeKey | None = None
    anomaly_key: AnomalyKey | None = None
    summary: NonEmptyText
    findings: list[NonEmptyText] = Field(default_factory=list)
    hypotheses: list[NonEmptyText] = Field(default_factory=list)
    evidence_refs: list[NonEmptyText] = Field(default_factory=list)
    failed_attempts: list[NonEmptyText] = Field(default_factory=list)
    next_steps: list[NonEmptyText] = Field(default_factory=list)
    root_cause: NonEmptyText | None = None
    solution: NonEmptyText | None = None


class ExperienceSignal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["root_cause", "fix_candidate", "fix_verified", "method_verified"]
    conclusion: NonEmptyText
    evidence_refs: list[NonEmptyText] = Field(min_length=1)


class IncidentReflection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["skip", "defer", "create", "update"]
    incident_id: str | None = None
    draft: IncidentDraft | None = None
    experience_signal: ExperienceSignal | None = None


class ReflectedExperience(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["match", "new", "skip"]
    experience_id: str | None = None
    procedure_key: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    draft: ExperienceProposal | None = None
    verified: bool = Field(default=False, description="成功的工具结果直接支持这条经验的关键结论")
