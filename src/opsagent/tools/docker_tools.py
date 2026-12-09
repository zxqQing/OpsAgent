"""通过目标环境的 Docker CLI 查询容器、Compose 项目和网络。"""

import json
import re
from typing import Annotated

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import Field

from src.opsagent.tools.environment import Environment


def validate_docker_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", value):
        raise ToolException("请提供有效的 Docker ID 或名称")
    return value


def build_docker_tools(environment: Environment) -> list[BaseTool]:
    """将 Docker 查询工具绑定到当前环境。"""

    async def query(command: str, operation: str, *, json_lines: bool = False) -> list[dict]:
        try:
            result = await environment.run(command)
        except TimeoutError as exc:
            raise ToolException(f"{operation}超时") from exc
        if result.exit_code != 0:
            raise ToolException(f"{operation}失败（退出码 {result.exit_code}），请检查 Docker、连接权限或 Compose 插件")

        try:
            if json_lines:
                rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            else:
                rows = json.loads(result.stdout) if result.stdout.strip() else []
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("expected a list of objects")
        except ValueError as exc:
            raise ToolException(f"{operation}返回了无法解析的 JSON") from exc
        return rows

    def page(rows: list[dict], fields: dict[str, str], limit: int) -> dict:
        return {
            "items": [{key: row.get(original) for key, original in fields.items()} for row in rows[:limit]],
            "truncated": len(rows) > limit,
        }

    @tool
    async def list_containers(
        include_stopped: bool = False,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict:
        """列出 Docker 容器的 ID、名称、镜像、状态和端口。"""
        command = "docker ps --all" if include_stopped else "docker ps"
        rows = await query(command + ' --format "{{json .}}"', "查询容器列表", json_lines=True)
        result = page(rows, {
            "id": "ID", "name": "Names", "image": "Image",
            "state": "State", "status": "Status", "ports": "Ports",
        }, limit)
        for item, row in zip(result["items"], rows):
            labels = dict(part.split("=", 1) for part in (row.get("Labels") or "").split(",") if "=" in part)
            item["compose_project"] = labels.get("com.docker.compose.project")
        return result

    @tool
    async def inspect_container(container: str) -> dict:
        """按容器 ID 或名称查询运行状态、端口、挂载、网络和 Compose 归属。"""
        rows = await query(f"docker container inspect -- {validate_docker_name(container)}", "查询容器详情")
        if not rows:
            raise ToolException("找不到指定容器")
        row = rows[0]
        config = row.get("Config") or {}
        state = row.get("State") or {}
        settings = row.get("NetworkSettings") or {}
        labels = config.get("Labels") or {}
        mounts = row.get("Mounts") or []
        networks = settings.get("Networks") or {}
        ports = settings.get("Ports") or {}
        published_ports = []
        if state.get("Running"):
            for destination, bindings in list(ports.items())[:50]:
                for binding in bindings or []:
                    host = binding["HostIp"] or "*"
                    if ":" in host:
                        host = f"[{host}]"
                    published_ports.append(f"{host}:{binding['HostPort']}->{destination}")
        return {
            "id": row.get("Id"), "name": (row.get("Name") or "").lstrip("/"),
            "image": config.get("Image"), "status": state.get("Status"),
            "health": (state.get("Health") or {}).get("Status"),
            "workdir": config.get("WorkingDir"),
            "compose_project": labels.get("com.docker.compose.project"),
            "compose_service": labels.get("com.docker.compose.service"),
            "compose_files": labels.get("com.docker.compose.project.config_files"),
            "ports": dict(list(ports.items())[:50]),
            "published_ports": published_ports,
            "log_driver": ((row.get("HostConfig") or {}).get("LogConfig") or {}).get("Type"),
            "mounts": [
                {key.lower(): mount.get(key) for key in ("Type", "Source", "Destination", "RW")}
                for mount in mounts[:50]
            ],
            "networks": list(networks)[:50],
            "truncated": any(len(items) > 50 for items in (ports, mounts, networks)),
        }

    @tool
    async def check_container_logs(container: str) -> dict:
        """验证当前身份能否调用 docker logs，只返回执行结果。"""
        name = validate_docker_name(container)
        try:
            result = await environment.run(f"docker logs --tail 0 -- {name}")
        except TimeoutError:
            return {"container": name, "docker_logs": None}
        return {"container": name, "docker_logs": result.exit_code == 0 if result.exit_code is not None else None}

    @tool
    async def list_compose_projects(
        include_stopped: bool = False,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict:
        """列出 Docker Compose 项目的名称、状态和配置文件。"""
        command = "docker compose ls --all" if include_stopped else "docker compose ls"
        rows = await query(command + " --format json", "查询 Compose 项目")
        return page(rows, {"name": "Name", "status": "Status", "config_files": "ConfigFiles"}, limit)

    @tool
    async def list_docker_networks(limit: Annotated[int, Field(ge=1, le=200)] = 50) -> dict:
        """列出 Docker 网络的 ID、名称、驱动和范围。"""
        rows = await query('docker network ls --format "{{json .}}"', "查询网络列表", json_lines=True)
        return page(rows, {"id": "ID", "name": "Name", "driver": "Driver", "scope": "Scope"}, limit)

    @tool
    async def inspect_docker_network(network: str) -> dict:
        """按网络 ID 或名称查询其驱动、子网和已加入的容器。"""
        rows = await query(f"docker network inspect -- {validate_docker_name(network)}", "查询网络详情")
        if not rows:
            raise ToolException("找不到指定网络")
        row = rows[0]
        containers = row.get("Containers") or {}
        subnets = (row.get("IPAM") or {}).get("Config") or []
        return {
            "id": row.get("Id"), "name": row.get("Name"),
            "driver": row.get("Driver"), "scope": row.get("Scope"),
            "internal": row.get("Internal"),
            "subnets": [{"subnet": item.get("Subnet"), "gateway": item.get("Gateway")} for item in subnets[:50]],
            "containers": [
                {"id": container_id, "name": item.get("Name"), "ipv4": item.get("IPv4Address"), "ipv6": item.get("IPv6Address")}
                for container_id, item in list(containers.items())[:50]
            ],
            "truncated": len(containers) > 50 or len(subnets) > 50,
        }

    tools = [
        list_containers, inspect_container, check_container_logs, list_compose_projects,
        list_docker_networks, inspect_docker_network,
    ]
    for item in tools:
        item.handle_tool_error = True
    return tools
