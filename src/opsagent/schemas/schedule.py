from datetime import datetime
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from croniter import croniter

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Computed, ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.dialects.mysql import CHAR, DATETIME, ENUM, INTEGER, JSON, TEXT, TINYINT, VARCHAR
from sqlalchemy.orm import Mapped, mapped_column

from src.opsagent.database.base import Base


class Schedule(Base):
    __tablename__ = "schedule"
    __table_args__ = (
        Index("ix_schedule_due", "enabled", "next_fire_at", "id"),
        Index("ix_schedule_project", "project_id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_bin",
            "comment": "巡检计划和当前告警状态",
        },
    )

    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True, comment="巡检计划 UUID")
    project_id: Mapped[str] = mapped_column(VARCHAR(36), comment="所属项目 ID，对应 project.id")
    name: Mapped[str] = mapped_column(VARCHAR(100), comment="巡检计划名称")
    enabled: Mapped[int] = mapped_column(
        TINYINT(display_width=1), server_default=text("1"),
        comment="是否启用调度，1 为启用，0 为停用",
    )
    cron_expr: Mapped[str] = mapped_column(VARCHAR(128), comment="由 croniter 解析的 cron 表达式")
    timezone_name: Mapped[str] = mapped_column(
        VARCHAR(64), comment="用于计算 cron 的 IANA 时区，例如 Asia/Shanghai",
    )
    task: Mapped[str] = mapped_column(
        VARCHAR(128), comment="任务描述",
    )
    alert_state: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, comment="按目标和规则保存的当前告警状态",
    )
    next_fire_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), comment="下次计划触发时间 UTC")
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), comment="计划创建时间 UTC")
    updated_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), comment="计划最近更新时间 UTC")


class ScheduleFire(Base):
    __tablename__ = "schedule_fire"
    __table_args__ = (
        UniqueConstraint("schedule_id", "scheduled_at", name="uq_fire_time"),
        UniqueConstraint("schedule_id", "active_slot", name="uq_fire_active"),
        UniqueConstraint("session_id", name="uq_fire_session"),
        Index("ix_fire_delivery", "status", "next_delivery_at", "id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_bin",
            "comment": "巡检触发、Redis 投递状态和巡检结果",
        },
    )

    id: Mapped[str] = mapped_column(
        CHAR(36), primary_key=True, comment="触发 UUID，即 Redis 入队幂等键 fire_id",
    )
    schedule_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("schedule.id"), comment="所属巡检计划 ID",
    )
    scheduled_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), comment="cron 对应的计划触发时间 UTC，用于触发防重",
    )
    status: Mapped[str] = mapped_column(
        ENUM("pending", "enqueued", "completed", "skipped_overlap"),
        server_default="pending",
        comment="触发状态，分别对应待投递、已入队、已完成、因重叠而跳过",
    )
    active_slot: Mapped[int | None] = mapped_column(
        TINYINT,
        Computed("CASE WHEN status IN ('pending', 'enqueued') THEN 1 END", persisted=False),
        comment="未结束时为 1，其余为 NULL，配合唯一索引防止重叠执行",
    )
    session_id: Mapped[str | None] = mapped_column(
        VARCHAR(128), comment="首次投递前分配的会话 ID，重试时复用，跳过时为空",
    )
    turn_id: Mapped[str | None] = mapped_column(
        CHAR(36), comment="入队回执或结果回写中的会话轮次 ID",
    )
    task_snapshot: Mapped[str] = mapped_column(
        VARCHAR(128), comment="触发时的任务描述快照",
    )
    result: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), comment="逐目标逐规则的判定、证据、失败原因和告警变化",
    )
    delivery_attempts: Mapped[int] = mapped_column(
        INTEGER(unsigned=True), server_default=text("0"), comment="向 Redis 投递的尝试次数",
    )
    next_delivery_at: Mapped[datetime | None] = mapped_column(
        DATETIME(fsp=6), comment="待投递记录的下次尝试时间 UTC",
    )
    last_delivery_error: Mapped[str | None] = mapped_column(
        TEXT, comment="最近一次 Redis 投递失败的原因",
    )
    enqueued_at: Mapped[datetime | None] = mapped_column(
        DATETIME(fsp=6), comment="MySQL 确认入队回执的时间 UTC",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DATETIME(fsp=6), comment="巡检结果提交或因重叠而跳过的时间 UTC",
    )
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), comment="触发记录创建时间 UTC")


class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"
    __table_args__ = (
        UniqueConstraint("fire_id", "destination_key", name="uq_notice"),
        Index("ix_notice_due", "sent_at", "available_at", "id"),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_bin",
            "comment": "巡检异常通知发送队列",
        },
    )

    id: Mapped[str] = mapped_column(
        CHAR(36), primary_key=True, comment="通知 UUID，各次发送重试复用同一 ID",
    )
    fire_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("schedule_fire.id"), comment="产生本条通知的巡检触发 ID",
    )
    destination_key: Mapped[str] = mapped_column(
        VARCHAR(128), comment="通知渠道和收件目标的稳定标识，用于通知记录防重",
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSON, comment="待发送的渠道、收件目标和消息内容快照",
    )
    attempts: Mapped[int] = mapped_column(
        INTEGER(unsigned=True), server_default=text("0"), comment="通知发送尝试次数",
    )
    available_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6), comment="下次可发送时间 UTC，认领后为租约到期时间",
    )
    lease_token: Mapped[str | None] = mapped_column(
        CHAR(36), comment="本次发送认领令牌，用于校验发送结果回写",
    )
    last_error: Mapped[str | None] = mapped_column(TEXT, comment="最近一次通知发送失败的原因")
    sent_at: Mapped[datetime | None] = mapped_column(
        DATETIME(fsp=6), comment="通知发送成功时间 UTC，待发送时为空",
    )
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6), comment="通知记录创建时间 UTC")


class CreateScheduleRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    project_id: str = Field(min_length=1, max_length=36)
    name: str = Field(min_length=1, max_length=100)
    # 是否启用调度，1 为启用，0 为停用
    enabled: bool = True
    # 由 croniter 解析的 cron 表达式
    cron_expr: str = Field(min_length=9, max_length=128)
    # 用于计算 cron 的 IANA 时区，例如 Asia/Shanghai
    timezone_name: str = Field(min_length=1, max_length=64)
    # 任务描述
    task: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_schedule(self):
        # 构造即校验表达式合法性，非法表达式直接拒绝，避免脏数据入库
        try:
            croniter(self.cron_expr)
        except ValueError as exc:
            raise ValueError(f"cron 表达式无效: {self.cron_expr!r}") from exc
        # 时区必须是合法 IANA 名称，空字符串会落到服务器本地时区，不符合预期
        try:
            ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"时区无效: {self.timezone_name!r}") from exc
        return self

class ScheduleSummary(BaseModel):
    schedule_id: str
    project_id: str
    name: str
    enabled: bool
    cron_expr: str
    timezone_name: str
    task: str
    next_fire_at: datetime


class ScheduleRunResult(BaseModel):
    run_id: str
    status: Literal["pending", "enqueued", "completed", "skipped_overlap"]
    scheduled_at: datetime
    finished_at: datetime | None
    result: dict[str, Any] | None


class ScheduleRunPage(BaseModel):
    runs: list[ScheduleRunResult]
    next_before: datetime | None


class InspectionResult(BaseModel):
    task: str = Field(min_length=1, description="本次巡检的任务描述")
    outcome: Literal["normal", "abnormal", "unknown"]
    evidence: list[str] = Field(default_factory=list)
    failure_reason: str | None = None
    summary: str = Field(min_length=1, description="巡检总结，异常时可用作客户邮件正文")

    @model_validator(mode="after")
    def validate_failure_reason(self) -> Self:
        if self.outcome == "unknown":
            if not self.failure_reason or not self.failure_reason.strip():
                raise ValueError("巡检结果为 unknown 时必须填写 failure_reason")
        elif self.failure_reason is not None:
            raise ValueError("failure_reason 仅用于 unknown")
        return self
