from datetime import datetime
from typing import Annotated, Any, Literal

from agentscope.message import ToolCallBlock
from pydantic import BaseModel, Field
from sqlalchemy import Index, String
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.orm import Mapped, mapped_column

from src.opsagent.database.base import Base

SessionKey = tuple[str, str]
DelegateAgentName = Annotated[str, Field(min_length=1, max_length=64)]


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
    project_id: str
    session_id: str
    title: str
    updated_at: datetime


class SessionDetail(SessionSummary):
    turns: list[ChatTurn]
    active_turn_id: str | None = None
    after: int = 0


class ApprovalRecord(BaseModel):
    id: str
    reply_id: str
    calls: list[ToolCallBlock]
    ai_decisions: list[bool]
    expires_at: datetime

    @property
    def human_calls(self) -> list[ToolCallBlock]:
        return [call for call, approved in zip(self.calls, self.ai_decisions, strict=True) if not approved]

class ExternalAnswer(BaseModel):
    # 对应 AskUserAnswer.question，必须与提问原文一致，SDK 靠它关联问题
    question: str
    # 用户选中的选项 label，多选时多个
    selected: list[str] = Field(default_factory=list)
    # 用户选择"其他"时填的自由文本
    other: str | None = None

class ExternalCallAnswer(BaseModel):
    # 对应 calls 里某个工具调用的 id
    call_id: str
    # 这次调用包含的 1~4 个问题的答案
    answers: list[ExternalAnswer]

class ExternalRecord(BaseModel):
    # 请求唯一 ID：提交答案时校验归属、防重复、防过期
    id: str
    # 挂起时的回复 ID，构造 ExternalExecutionResultEvent 时必带
    reply_id: str
    # 待外部执行的工具调用（工具名、id、input 里的 questions/options）
    calls: list[ToolCallBlock]
    # 超时时刻，复用 due 集合做超时兜底
    expires_at: datetime
    # 用户答案，未提交时为 None；按 call 分组
    answers: list[ExternalCallAnswer] | None = None
class Trigger(BaseModel):
    """一次诊断轮次的触发器：标识"由谁、为何"唤醒该会话运行。

    每次入队（普通消息或审批恢复）都会生成新的 id，用于执行权校验，
    避免过期或重复的调度写入当前状态。
    """

    # 触发器唯一标识，每次入队重新生成，用于执行权校验
    id: str
    # 触发类型：message 为普通用户消息，resume 为审批结果恢复
    kind: Literal["message", "resume", "external", "tasks", "interrupt"]
    # 所属项目与会话，组合成运行时存储的隔离键
    project_id: str
    session_id: str
    # 对应的轮次 ID，与 turn.id 一起判断触发器是否仍属于当前轮
    turn_id: str
    # 审批恢复时的用户结论：True 同意执行，False 拒绝；普通消息触发时为 None
    confirmed: bool | None = None
    external_id: str | None = None

    @property
    def key(self) -> SessionKey:
        """返回 (项目, 会话) 组合键"""
        return self.project_id, self.session_id


class ScheduledInspection(BaseModel):
    fire_id: str
    task_snapshot: str = Field(min_length=1)


class EnqueueReceipt(BaseModel):
    project_id: str
    session_id: str
    turn_id: str
    after: int

class DelegateParent(BaseModel):
    session_id: str
    turn_id: str
    task_id: str


class DelegateTaskRecord(BaseModel):
    session_id: str
    status: Literal["queued", "completed", "failed"] = "queued"
    result: str | None = None
    error: str | None = None

class SessionRun(BaseModel):
    """一次轮次的 Redis 运行记录。历史与公开事件单独保存。"""

    # 当前生效的触发器；审批恢复时会被替换为新的 resume 触发器
    trigger: Trigger
    # 本轮对话信息（问题、创建时间、已产生的事件）
    turn: ChatTurn
    # 本轮事件的起始游标，事件流中 after 之后的事件才属于本轮
    after: int
    # 定时巡检的触发 ID 和任务描述快照随轮次持久化。
    scheduled: ScheduledInspection | None = None
    # 运行阶段：queued 待调度 / running 执行中 / waiting_approval 等待人工审批
    phase: Literal["queued", "running", "waiting_approval","waiting_external","waiting_tasks","stopping",] = "queued"
    # 挂起审批时保存的 Agent 快照，用于恢复后续跑
    agent_state: dict[str, Any] | None = None
    # 当前待人工确认的审批记录，无审批时为 None
    approval: ApprovalRecord | None = None
    # 询问用户
    external: ExternalRecord | None = None
    # 子 Agent 的运行名称，也用于显示子审批卡片。
    agent_name: DelegateAgentName | None = None
    delegate_parent: DelegateParent | None = None   # 子 run 指回父 session、父 turn 和自己的 task_id，用来确认子任务归属
    # 父 run task_id → 子 session 和任务状态，用来定位子 run、判断任务是否结算
    # 普通后台工具和子 Agent 建议存同一张任务表
    # class TurnTaskRecord(BaseModel):
    #     kind: Literal["delegate", "background_tool"]
    #     status: Literal["queued", "completed", "failed"] = "queued"
    #     session_id: str | None = None  # 子 Agent 任务填写子 session
    #     result: str | None = None
    #     error: str | None = None
    #
    # tasks: dict[str, TurnTaskRecord] = Field(default_factory=dict)
    delegate_tasks: dict[str, DelegateTaskRecord] = Field(default_factory=dict)
    # 父 run approval_id → task_id，用来把某次审批决定交给正确的子 run
    approval_routes: dict[str, str] = Field(default_factory=dict)
    stop_requested: bool = False
