from contextlib import suppress
from time import perf_counter
from uuid import uuid4

from src.opsagent.graphs.exploration.context import DiscoveryContext
from src.opsagent.graphs.exploration.graph import graph
from src.opsagent.repositories import project_repository
from src.opsagent.schemas.project import ConnectionRequest, CreateProjectRequest, ProjectSummary


async def list_projects() -> list[ProjectSummary]:
    return await project_repository.list_projects()


async def create_project(request: CreateProjectRequest) -> dict[str, str]:
    project = await project_repository.create(request)
    return {
        "project_id": project.id,
        "discovery_id": str(uuid4()),
        "status": project.status,
    }


async def discover_project(project_id: str, discovery_id: str, connection: ConnectionRequest | None) -> None:
    """在响应发送后执行发现，最终状态由发现图写回项目。"""
    started_at = perf_counter()
    print(f"[discovery {discovery_id}] 后台发现已开始", flush=True)
    context: DiscoveryContext = {}
    if connection is not None:
        if connection.password is not None:
            context["ssh_password"] = connection.password.get_secret_value()
        if connection.private_key is not None:
            context["ssh_private_key"] = connection.private_key.get_secret_value()
    try:
        await project_repository.mark_discovery_running(project_id)
        result = await graph.ainvoke({
            "project_id": project_id,
            "discovery_id": discovery_id,
        }, context=context)
    except Exception as error:
        with suppress(Exception):
            await project_repository.finish_discovery(project_id, status="FAILED", profile=None)
        print(
            f"[discovery {discovery_id}] 后台发现失败（{type(error).__name__}），总耗时 {perf_counter() - started_at:.2f} 秒",
            flush=True,
        )
        raise
    print(
        f"[discovery {discovery_id}] 后台发现结束，状态 {result['status']}，总耗时 {perf_counter() - started_at:.2f} 秒",
        flush=True,
    )
