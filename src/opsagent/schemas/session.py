import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from sqlalchemy import Index, String
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.orm import Mapped, mapped_column

from src.opsagent.database.base import Base

if TYPE_CHECKING:
    from agentscope.agent import Agent

    from src.opsagent.agent.operation.agent import ApprovalRequest


SessionKey = tuple[str, str]


class SessionRecord(Base):
    __tablename__ = "session"
    __table_args__ = (
        Index("idx_session_project_activity", "project_id", "updated_at", "id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    id: Mapped[str] = mapped_column(String(128, collation="utf8mb4_bin"), primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6))
    updated_at: Mapped[datetime] = mapped_column(DATETIME(fsp=6))


class ChatEvent(BaseModel):
    id: str = ""
    name: str
    data: dict[str, Any]


class ChatTurn(BaseModel):
    id: str
    question: str
    created_at: datetime
    events: list[ChatEvent] = Field(default_factory=list)


class SessionSummary(BaseModel):
    session_id: str
    title: str
    updated_at: datetime


class SessionDetail(SessionSummary):
    turns: list[ChatTurn]
    active_turn_id: str | None = None
    after: int = 0


@dataclass
class PendingApproval:
    id: str
    request: "ApprovalRequest"
    timeout: asyncio.TimerHandle


@dataclass
class Session:
    """进程内的诊断与会话事件缓存，供命令接口和 SSE 共用。"""

    # 已发布事件的环形缓冲，供断线重连时按游标回放。
    events: deque[tuple[int, ChatEvent]]
    turn: ChatTurn | None = None
    saved_state: dict[str, Any] | None = None
    # 当前轮次的 Agent 实例；等待审批时保留该实例，审批通过后用同一状态续跑，轮次结束或会话回收时置空。
    agent: "Agent | None" = None
    # 正在执行的诊断后台任务；不为空表示有轮次在跑，用于拒绝同一会话的并发提交。
    task: asyncio.Task[None] | None = None
    # 写入会话摘要并登记后台任务期间，拒绝同一会话的并发提交。
    submit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # 当前挂起的人工审批；不为空表示本轮暂停在审批点，超时或已处理后清空。
    approval: PendingApproval | None = None
    # 已发布事件的最大游标，单调递增；提交接口把它返回给前端，作为事件流的起始位置。
    cursor: int = 0
    # 新事件到达时被置位的唤醒信号，让 SSE 订阅者立即醒来；每次发布后会替换成新的 Event。
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    # 当前正在读取该会话事件流的连接数；只有归零后才会考虑回收会话。
    subscribers: int = 0
    # 空闲回收定时器；会话既无任务、无审批、无订阅者时启动，到期后从会话注册表中删除。
    cleanup: asyncio.TimerHandle | None = None
