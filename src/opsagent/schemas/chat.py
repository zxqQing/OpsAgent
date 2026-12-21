from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class MessageInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    type: Literal["message"]
    text: str = Field(min_length=1)


class ApprovalInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    type: Literal["approval"]
    approval_id: str = Field(min_length=1)
    confirmed: StrictBool

class ExternalAnswerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 问题原文，必须与提问时一致，SDK 靠它关联答案
    question: str = Field(min_length=1)
    # 选中的选项 label，可为空（此时用 other 自由输入）
    selected: list[str] = Field(default_factory=list)
    # 选择"其他"时填写的文本
    other: str | None = None

class ExternalCallAnswerInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    # 对应挂起记录中某个工具调用的 id
    call_id: str = Field(min_length=1)
    # 该调用包含的问题答案，至少一条
    answers: list[ExternalAnswerInput] = Field(min_length=1)

class ExternalInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    type: Literal["external"]
    # 对应 ExternalRecord.id
    external_id: str = Field(min_length=1)
    # 按工具调用分组的答案
    answers: list[ExternalCallAnswerInput] = Field(min_length=1)

class _SessionRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    project_id: str = Field(min_length=1, max_length=36)
    session_id: str = Field(min_length=1, max_length=128)


class ChatRequest(_SessionRequest):
    input: Annotated[MessageInput | ApprovalInput| ExternalInput, Field(discriminator="type")]


class ChatAccepted(BaseModel):
    after: int
    turn_id: str | None = None


class ChatConflict(Exception):
    """当前会话状态不允许提交这条消息或审批决定。"""


class SteerRequest(_SessionRequest):
    reply_id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class SteerAccepted(BaseModel):
    steering_id: str

class StopRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    project_id: str = Field(min_length=1, max_length=36)
    turn_id: str = Field(min_length=1, max_length=128)
