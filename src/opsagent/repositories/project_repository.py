import asyncio
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.profile import ProjectProfile
from src.opsagent.schemas.project import CreateProjectRequest, Project, ProjectDetail, ProjectSummary
from src.opsagent.tools.redaction import redact_lines


async def list_projects() -> list[ProjectSummary]:
    def load_projects() -> list[ProjectSummary]:
        with Session(get_engine()) as session:
            rows = session.execute(
                select(Project.id, Project.name, Project.environment_type, Project.status)
                .order_by(Project.created_at.desc(), Project.id)
            )
            return [
                ProjectSummary(project_id=project_id, name=name, environment_type=environment, status=status)
                for project_id, name, environment, status in rows
            ]

    return await asyncio.to_thread(load_projects)


async def create(request: CreateProjectRequest) -> Project:
    """保存待发现的项目，事务提交成功后返回项目对象。"""
    connection = request.connection
    source = request.source_config
    source_config = None
    if source is not None:
        source_config = source.model_dump(exclude_none=True) or None
        if source.git is not None and source.git.git_token is not None:
            source_config["git"]["git_token"] = source.git.git_token.get_secret_value()
    project = Project(
        id=str(uuid4()),
        name=request.name,
        environment_type=request.environment_type,
        project_path=request.project_path,
        connection_config=(
            connection.model_dump(
                include={"host", "port", "username", "auth_type", "private_key_path"},
                exclude_none=True,
            )
            if connection is not None
            else None
        ),
        source_config=source_config,
        profile=None,
        status="PENDING",
    )

    def insert_project() -> Project:
        with Session(get_engine(), expire_on_commit=False) as session, session.begin():
            session.add(project)
            session.flush()
            session.refresh(project)
        return project

    return await asyncio.to_thread(insert_project)


async def get_by_id(project_id: str) -> Project | None:
    """按项目 ID 读取已保存的项目配置。"""
    def load_project() -> Project | None:
        with Session(get_engine(), expire_on_commit=False) as session:
            return session.get(Project, project_id)

    return await asyncio.to_thread(load_project)


async def get_detail(project_id: str) -> ProjectDetail | None:
    def load_detail() -> ProjectDetail | None:
        with Session(get_engine()) as session:
            statement = select(
                Project.id, Project.name, Project.environment_type, Project.status, Project.project_path, Project.profile,
            ).where(Project.id == project_id)
            row = session.execute(statement).one_or_none()
            if row is None:
                return None
            return ProjectDetail(
                project_id=row.id, name=row.name, environment_type=row.environment_type, status=row.status,
                project_path=row.project_path, profile=_redact_profile_values(row.profile),
            )

    return await asyncio.to_thread(load_detail)


def _redact_profile_values(value: Any) -> Any:
    # 服务名和路径可以是映射的键，保留映射形状以便档案通过结构校验。
    if isinstance(value, dict):
        return {key: _redact_profile_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_profile_values(item) for item in value]
    if isinstance(value, str):
        return "\n".join(redact_lines(value.split("\n")))
    return value


async def mark_discovery_running(project_id: str) -> None:
    def update_project() -> None:
        with Session(get_engine()) as session, session.begin():
            project = session.get(Project, project_id)
            if project is None:
                raise ValueError(f"项目不存在: {project_id}")
            project.status = "RUNNING"

    await asyncio.to_thread(update_project)


async def finish_discovery(
    project_id: str, *, status: Literal["COMPLETED", "PARTIAL", "FAILED"],
    profile: ProjectProfile | None,
) -> None:
    """在同一事务中保存最终发现状态和已生成的档案。"""
    def update_project() -> None:
        with Session(get_engine()) as session, session.begin():
            project = session.get(Project, project_id)
            if project is None:
                raise ValueError(f"项目不存在: {project_id}")
            project.status = status
            if profile is not None:
                project.profile = profile.model_dump(mode="json")

    await asyncio.to_thread(update_project)
