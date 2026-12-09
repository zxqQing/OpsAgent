"""采集部署归属证据并绑定运行环境 Agent 的探查范围。"""

import asyncio

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, ToolException, tool

from src.opsagent.agent.exploration.container_agent import build_parallel_container_tool
from src.opsagent.tools.docker_tools import build_docker_tools
from src.opsagent.tools.environment import Environment
from src.opsagent.tools.process_tools import build_process_tools, within_project


async def collect_runtime_inventory(
    environment: Environment, *, os_name: str, available_tools: list[dict], project_path: str | None,
) -> dict:
    inventory = {"containers": [], "processes": [], "compose": [], "errors": []}
    errors = inventory["errors"]
    if not project_path:
        errors.append({"operation": "runtime_scope", "reason": "缺少部署目录，无法确认容器或进程的项目归属。"})
        return inventory
    windows = os_name.lower().startswith("windows")
    if not within_project(project_path, project_path, windows=windows):
        project_path = await environment.resolve_path(project_path)

    async def query(selected_tool: BaseTool, args: dict) -> dict:
        try:
            value = await selected_tool.ainvoke(args)
            if isinstance(value, dict):
                if value.get("truncated") and "items" in value:
                    errors.append({"operation": selected_tool.name, "reason": "查询结果达到上限，部分目标可能遗漏。"})
                return value
        except Exception:
            pass
        errors.append({"operation": selected_tool.name, "reason": "部署归属查询未取得可用结果。"})
        return {}

    def belongs(path: str | None) -> bool:
        return within_project(path, project_path, windows=windows)

    def project_config(paths: str | None) -> str | None:
        return next((path for raw in (paths or "").split(",") if belongs(path := raw.strip())), None)

    async def collect_containers() -> None:
        if not any(item["name"] == "docker" for item in available_tools):
            return
        docker = {item.name: item for item in build_docker_tools(environment)}
        args = {"include_stopped": True, "limit": 200}
        containers, compose = await asyncio.gather(
            query(docker["list_containers"], args), query(docker["list_compose_projects"], args),
        )
        compose_paths = {row["name"]: row.get("config_files") for row in compose.get("items", [])}
        inventory["compose"] = [row for row in compose.get("items", []) if project_config(row.get("config_files"))]
        inspect_slots = asyncio.Semaphore(8)

        async def confirm(row: dict) -> dict | None:
            paths = compose_paths.get(row.get("compose_project"))
            if paths:
                config = project_config(paths)
                return {**row, "compose_file": config} if config else None
            async with inspect_slots:
                details = await query(docker["inspect_container"], {"container": row["name"]})
            paths = details.get("compose_files")
            if paths:
                config = project_config(paths)
                return {**row, "compose_file": config} if config else None
            mount = next((
                item["source"] for item in details.get("mounts", [])
                if item.get("type") == "bind" and belongs(item.get("source"))
            ), None)
            return {**row, "project_mount": mount} if mount else None

        observed = await asyncio.gather(*(confirm(row) for row in containers.get("items", []) if row.get("name")))
        inventory["containers"] = [row for row in observed if row is not None]

    async def collect_processes() -> None:
        if os_name.lower().startswith(("linux", "windows")):
            process_list = build_process_tools(environment, os_name=os_name)[0]
            result = await query(process_list, {"limit": 200, "project_path": project_path})
            inventory["processes"] = result.get("items", [])

    await asyncio.gather(collect_containers(), collect_processes())
    return inventory


def scoped_runtime_tools(environment: Environment, os_name: str, inventory: dict, task: dict) -> list[BaseTool]:
    names = set(task["containers"])
    pids = set(task["pids"])
    tools = []

    if names:
        @tool
        def list_containers() -> dict:
            """返回 Planner 分配的项目容器，包括已停止的容器。"""
            return {"items": [row for row in inventory["containers"] if row["name"] in names]}

        docker = {item.name: item for item in build_docker_tools(environment)}
        tools.extend([list_containers, build_parallel_container_tool(
            docker["inspect_container"], docker["check_container_logs"], allowed_names=names,
        )])

    if pids:
        processes = {item.name: item for item in build_process_tools(environment, os_name=os_name)}

        @tool
        def list_processes() -> dict:
            """返回 Planner 分配的项目进程。"""
            return {"items": [row for row in inventory["processes"] if row["pid"] in pids]}

        @tool
        async def inspect_process(pid: int, config: RunnableConfig) -> dict | str:
            """按已分配的 PID 查看当前进程的运行信息。"""
            if pid not in pids:
                raise ToolException("PID 不在本次任务范围内")
            return await processes["inspect_process"].ainvoke({"pid": pid}, config=config)

        @tool
        async def list_listening_ports(pid: int, config: RunnableConfig) -> dict | str:
            """查询已分配进程的 TCP 监听端口。"""
            if pid not in pids:
                raise ToolException("PID 不在本次任务范围内")
            return await processes["list_listening_ports"].ainvoke({"pid": pid}, config=config)

        inspect_process.handle_tool_error = list_listening_ports.handle_tool_error = True
        tools.extend([list_processes, inspect_process, list_listening_ports])
    return tools
