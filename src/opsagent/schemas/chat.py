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


class ChatRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    project_id: str = Field(min_length=1, max_length=36)
    session_id: str = Field(min_length=1, max_length=128)
    input: Annotated[MessageInput | ApprovalInput, Field(discriminator="type")]


class ChatAccepted(BaseModel):
    after: int


class ChatConflict(Exception):
    """当前会话状态不允许提交这条消息或审批决定。"""
