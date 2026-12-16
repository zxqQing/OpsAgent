"""项目发现记录及保存到 project.profile 的运维档案。"""

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator


class ProfileRecord(BaseModel):
    """档案记录的共同约束：不接受未定义的字段。"""

    model_config = ConfigDict(extra="forbid")


class ServerProfile(ProfileRecord):
    hostname: str
    os: str
    architecture: str | None = None
    environment_type: Literal["LOCAL", "SSH"]


class LogFile(ProfileRecord):
    path: str
    scope: Literal["host", "container"]

    @model_validator(mode="before")
    @classmethod
    def read_legacy_log_file(cls, value: Any) -> Any:
        if isinstance(value, dict) and "read_command" in value:
            return {key: item for key, item in value.items() if key != "read_command"}
        return value


class ContainerLogs(ProfileRecord):
    driver: str | None = None
    docker_logs: bool | None = Field(
        default=None, description="当前运维身份执行 docker logs 是否成功，null 表示未验证"
    )
    files: list[LogFile] | None = Field(
        default=None,
        description="已确认的应用日志文件；null 表示未知，空列表表示已确认无文件",
    )

    @model_validator(mode="before")
    @classmethod
    def read_legacy_logs(cls, value: Any) -> Any:
        if isinstance(value, dict) and "docker_command" in value:
            return {key: item for key, item in value.items() if key != "docker_command"}
        return value


class ContainerProfile(ProfileRecord):
    name: str
    image: str
    status: str
    health: str | None = Field(default=None, description="Docker 健康检查结果")
    published_ports: list[str] = Field(default_factory=list)
    data_paths: list[str] = Field(default_factory=list, description="已确认的主机数据目录")
    logs: ContainerLogs


class WorkloadProfile(ProfileRecord):
    compose_file: str | None = None
    endpoint: str | None = Field(default=None, description="已知的服务访问地址")
    config_paths: list[str] = Field(default_factory=list)
    containers: list[ContainerProfile] = Field(default_factory=list)
    checks: dict[str, str] = Field(default_factory=dict, description="已执行的检查及结果")


class SourceModule(ProfileRecord):
    """一个服务的源码模块，路径均相对于仓库根目录。"""

    service_name: str
    module_path: str
    source_path: str
    config_path: str | None = Field(default=None, description="配置目录或配置文件")
    build_file: str | None = None


class SourceOrigin(ProfileRecord):
    kind: Literal["git", "local"]
    location: str = Field(description="仓库地址或本地源码目录")
    commit: str | None = Field(default=None, exclude_if=lambda value: value is None)
    service_modules: list[SourceModule] = Field(default_factory=list, exclude_if=lambda value: not value)


class SourceOriginV3(SourceOrigin):
    status: Literal["COMPLETED", "FAILED"]


class ServiceSource(ProfileRecord):
    modules: dict[str, str] = Field(description="仓库相对模块目录到模块内入口文件及行号的映射")
    declared_dependencies: list[str] = Field(
        default_factory=list, exclude_if=lambda value: not value,
        description="从源码配置或构建声明确认的中间件",
    )


class ProcessProfile(ProfileRecord):
    pid: int = Field(gt=0)
    runtime: str | None = None
    status: str | None = None
    workdir: str | None = None
    executable: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)


class ServiceRuntimeProfile(WorkloadProfile):
    processes: list[ProcessProfile] = Field(default_factory=list, exclude_if=lambda value: not value)


class ServiceProfile(ServiceRuntimeProfile):
    source: ServiceSource | None = Field(default=None, exclude_if=lambda value: value is None)


class ServiceProfileV3(ServiceRuntimeProfile):
    sources: dict[Literal["local", "git"], ServiceSource] = Field(default_factory=dict, exclude_if=lambda value: not value)


class MiddlewareProfile(WorkloadProfile):
    accessible: bool | None = Field(
        default=None, description="当前 Agent 能否执行中间件内部只读查询，null 表示未验证"
    )


class EvidenceRecord(ProfileRecord):
    evidence_id: str
    source: str
    summary: str
    target: str | None = None
    collected_at: str | None = None


class UnknownItem(ProfileRecord):
    item: str
    reason: str
    target_id: str | None = None

    def as_note(self) -> str:
        target = f"{self.target_id} · " if self.target_id else ""
        return f"{target}{self.item}（{self.reason}）"


class DiscoveryError(ProfileRecord):
    operation: str
    reason: str
    target_id: str | None = None


class ServiceRecord(ProfileRecord):
    service_id: str
    name: str
    deployment_type: str | None = None
    confidence: Literal["CONFIRMED", "INFERRED", "UNKNOWN"] = "UNKNOWN"
    evidence_ids: list[str] = Field(default_factory=list)
    compose_file: str | None = None
    endpoint: str | None = None


class ServiceInstanceRecord(ProfileRecord):
    instance_id: str
    service_id: str
    host_id: str
    runtime: str | None = None
    status: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    pid: int | None = None
    container_id: str | None = None
    workdir: str | None = None
    executable: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    container: ContainerProfile | None = Field(
        default=None, description="Docker 实例对应的容器信息"
    )


class ConfigRecord(ProfileRecord):
    path: str
    service_id: str | None = None
    purpose: str | None = None
    keys: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class MiddlewareRecord(ProfileRecord):
    middleware_id: str
    type: str
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    version: str | None = None
    verification: Literal["DECLARED", "VERIFIED", "UNKNOWN"] = "UNKNOWN"
    evidence_ids: list[str] = Field(default_factory=list)
    compose_file: str | None = None
    containers: list[ContainerProfile] = Field(default_factory=list)


class LogSourceRecord(ProfileRecord):
    source_id: str
    service_id: str
    kind: str
    path: str | None = None
    verified: bool = False
    evidence_ids: list[str] = Field(default_factory=list)
    container_name: str | None = None
    file_scope: Literal["host", "container"] | None = None


class MonitoringSourceRecord(ProfileRecord):
    source_id: str
    service_id: str | None = None
    kind: Literal["health", "metrics", "tracing"]
    endpoint: str | None = None
    verified: bool = False
    evidence_ids: list[str] = Field(default_factory=list)


class CapabilityRecord(ProfileRecord):
    target_id: str
    action: str
    status: Literal["AVAILABLE", "DENIED", "NOT_CONFIGURED", "UNAVAILABLE", "UNKNOWN"]
    reason: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)


class ConnectivityRecord(ProfileRecord):
    middleware_id: str
    layer: Literal["network", "application"]
    status: Literal["AVAILABLE", "DENIED", "NOT_CONFIGURED", "UNAVAILABLE", "UNKNOWN"]
    evidence_ids: list[str] = Field(default_factory=list, description="支撑当前层验证状态的观测证据")


class RequiredConfigurationRecord(ProfileRecord):
    target_id: str
    requirement: str
    status: Literal["NOT_CONFIGURED", "DENIED", "UNKNOWN"] = "UNKNOWN"


class ProfileIssue(ProfileRecord):
    """发现结束时随档案保存的问题。"""

    kind: Literal["missing", "conflict", "blocked", "unreliable", "error", "review"]
    item: str
    reason: str
    target_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    evidence_ids: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)


class ProfileSnapshot(ProfileRecord):
    project_path: str | None = None
    collected_on: date
    server: ServerProfile
    middleware: dict[str, MiddlewareProfile] = Field(default_factory=dict)
    issues: list[ProfileIssue] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ProjectProfile(ProfileSnapshot):
    """保存到 project.profile 的单来源档案。"""

    schema_version: Literal["2"] = "2"
    source: SourceOrigin | None = Field(default=None, exclude_if=lambda value: value is None)
    services: dict[str, ServiceProfile] = Field(default_factory=dict)


class ProjectProfileV3(ProfileSnapshot):
    """此前已生成的多来源档案，仅用于读取。"""

    schema_version: Literal["3"]
    sources: dict[Literal["local", "git"], SourceOriginV3] = Field(default_factory=dict)
    services: dict[str, ServiceProfileV3] = Field(default_factory=dict)


StoredProjectProfile = ProjectProfile | ProjectProfileV3
_stored_profile_adapter = TypeAdapter(StoredProjectProfile)


def read_project_profile(value: Any) -> StoredProjectProfile:
    return _stored_profile_adapter.validate_python(value)

