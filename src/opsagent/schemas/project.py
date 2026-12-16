
from typing import ClassVar, Literal
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit

from sqlalchemy import String, JSON, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column

from pydantic import (
    BaseModel,
    Field,
    SecretStr,
    model_validator,
    ConfigDict
)

from src.opsagent.database.base import Base
from src.opsagent.schemas.profile import StoredProjectProfile


class Project(Base):

    __tablename__ = "project"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4())
    )

    name: Mapped[str] = mapped_column(String(100))

    environment_type: Mapped[str] = mapped_column(String(20))

    project_path: Mapped[str | None] = mapped_column(String(1024))

    connection_config: Mapped[dict | None] = mapped_column(JSON)
    source_config: Mapped[dict | None] = mapped_column(JSON)

    profile: Mapped[dict | None] = mapped_column(JSON)

    status: Mapped[str] = mapped_column(
        String(20), default="PENDING"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now()
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now()
    )

ProjectStatus = Literal["PENDING", "RUNNING", "WAITING_CONFIRMATION", "COMPLETED", "PARTIAL", "FAILED"]


class ProjectSummary(BaseModel):
    project_id: str
    name: str
    environment_type: Literal["LOCAL", "SSH"]
    status: ProjectStatus


class ProjectDetail(ProjectSummary):
    project_path: str | None
    profile: StoredProjectProfile | None


class ConnectionRequest(BaseModel):

    model_config = ConfigDict(str_strip_whitespace=True)

    host: str = Field(min_length=1)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(min_length=1)

    auth_type: Literal["PASSWORD", "KEY"]

    password: SecretStr | None = None
    private_key: SecretStr | None = None
    private_key_path: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def validate_auth(self):

        if self.auth_type == "PASSWORD":

            if not self.password or not self.password.get_secret_value():
                raise ValueError("密码认证必须提供密码")

            if self.private_key is not None:
                raise ValueError("密码认证不应提供私钥")

            if self.private_key_path is not None:
                raise ValueError("密码认证不应提供私钥路径")

        elif self.auth_type == "KEY":

            if self.private_key is None and self.private_key_path is None:
                raise ValueError("密钥认证必须提供私钥或服务器侧私钥路径")

            if self.private_key is not None and not self.private_key.get_secret_value().strip():
                raise ValueError("私钥内容不能为空")

            if self.private_key is not None and self.private_key_path is not None:
                raise ValueError("私钥内容和私钥路径只能提供一个")

            if self.password is not None:
                raise ValueError("密钥认证不应提供登录密码")

        return self


class SourceDirectoryRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    subdir: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def validate_subdir(self):
        if self.subdir:
            path = PurePosixPath(self.subdir)
            if path.is_absolute() or ".." in path.parts or any(c in self.subdir for c in "\\:\x00"):
                raise ValueError("源码子目录必须是源码根目录内的相对路径")
            self.subdir = None if path == PurePosixPath(".") else path.as_posix()
        return self


class LocalSourceRequest(SourceDirectoryRequest):
    kind: ClassVar[Literal["local"]] = "local"
    local_path: str = Field(min_length=1, max_length=1024)

    @model_validator(mode="after")
    def validate_path(self):
        if not Path(self.local_path).is_absolute() or "\x00" in self.local_path:
            raise ValueError("本地源码路径必须是 OpsAgent 主机上的绝对路径")
        return self


class GitSourceRequest(SourceDirectoryRequest):
    git_url: str = Field(min_length=1, max_length=2048)
    git_token: SecretStr | None = Field(default=None, exclude=True)
    ref: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def validate_source(self):
        if not self._valid_git_url(self.git_url):
            raise ValueError("仓库地址必须是无内嵌凭据的 HTTP(S) 或 SSH 地址")
        if self.git_token is not None:
            url = urlsplit(self.git_url)
            token = self.git_token.get_secret_value()
            if url.scheme != "https" or url.hostname != "github.com" or url.port not in (None, 443):
                raise ValueError("GitHub Token 只支持 https://github.com 仓库")
            if not token or len(token) > 512 or any(c.isspace() or ord(c) < 32 for c in token):
                raise ValueError("GitHub Token 格式无效")
        if self.ref and (
            self.ref.startswith(("-", "+"))
            or any(c.isspace() or ord(c) < 32 or c in "~^:?*[\\" for c in self.ref)
        ):
            raise ValueError("ref 必须是有效的分支、标签或提交")
        return self

    @staticmethod
    def _valid_git_url(url: str) -> bool:
        if any(c.isspace() or ord(c) < 32 for c in url):
            return False
        if re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9.-]+:[^?#\\]+", url):
            return True
        parsed = urlsplit(url)
        return bool(
            parsed.scheme in {"https", "http", "ssh"}
            and parsed.hostname and parsed.path.strip("/")
            and not parsed.query and not parsed.fragment and parsed.password is None
            and (parsed.scheme == "ssh" or parsed.username is None)
        )


class ProjectSourcesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local: LocalSourceRequest | None = None
    git: GitSourceRequest | None = None


class CreateProjectRequest(BaseModel):

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)

    environment_type: Literal["LOCAL", "SSH"]

    project_path: str | None = Field(default=None, max_length=1024)

    connection: ConnectionRequest | None = None
    source_config: ProjectSourcesRequest | None = None


    @model_validator(mode="after")
    def validate_project(self):

        if self.environment_type == "LOCAL":

            if not self.project_path:
                raise ValueError("本地项目必须提供项目路径")

            if self.connection is not None:
                raise ValueError("本地项目不需要SSH连接配置")

        elif self.environment_type == "SSH":

            if self.connection is None:
                raise ValueError("远程项目必须提供SSH连接配置")

        return self
