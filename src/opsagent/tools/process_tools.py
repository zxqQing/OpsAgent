"""查询 Windows 和 Linux 的进程与 TCP 监听端口。"""

import base64
import json
import ntpath
import posixpath
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import Field

from src.opsagent.tools.environment import CommandResult, Environment, LocalEnvironment


def within_project(path: str | None, root: str, *, windows: bool) -> bool:
    if not path:
        return False
    path_type, normalize = (PureWindowsPath, ntpath.normpath) if windows else (PurePosixPath, posixpath.normpath)
    parent = path_type(normalize(root))
    return parent.is_absolute() and path_type(normalize(path)).is_relative_to(parent)


def build_process_tools(environment: Environment, *, os_name: str) -> list[BaseTool]:
    """将进程工具绑定到目标环境，按其操作系统选择查询命令。"""
    os_name = os_name.lower()
    windows = os_name.startswith("windows")
    linux = os_name.startswith("linux")

    async def run(command: str, operation: str) -> CommandResult:
        if not (windows or linux):
            raise ToolException("进程工具目前支持 Windows 和 Linux")
        try:
            return await environment.run(command)
        except TimeoutError as exc:
            raise ToolException(f"{operation}超时") from exc

    def check_exit(result: CommandResult, operation: str) -> None:
        if result.exit_code != 0:
            raise ToolException(f"{operation}失败（退出码 {result.exit_code}），请检查命令是否可用和查询权限")

    async def powershell_rows(script: str, operation: str) -> list[dict]:
        script = (
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            + script
        )
        if isinstance(environment, LocalEnvironment) and environment.shell == "powershell":
            command = script
        else:
            encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
            command = f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded}"
        result = await run(command, operation)
        check_exit(result, operation)
        try:
            rows = json.loads(result.stdout.lstrip("\ufeff"))
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("expected a list of objects")
        except ValueError as exc:
            raise ToolException(f"{operation}返回了无法解析的 JSON") from exc
        return rows

    async def process_rows(pid: int | None = None) -> list[dict]:
        if windows:
            filter_arg = f" -Id {pid} -ErrorAction SilentlyContinue" if pid is not None else ""
            rows = await powershell_rows(
                f"$rows = @(Get-Process{filter_arg} | Select-Object Id, ProcessName, Path); "
                "ConvertTo-Json -InputObject $rows -Compress",
                "查询进程",
            )
            return [
                {"pid": row["Id"], "name": row["ProcessName"], "executable": row.get("Path")}
                for row in rows
            ]

        selection = f"-p {pid}" if pid is not None else "-e"
        result = await run(f"LC_ALL=C ps {selection} -o pid=,ppid=,user=,stat=,comm=", "查询进程")
        if pid is not None and result.exit_code == 1 and not (result.stdout.strip() or result.stderr.strip()):
            return []
        check_exit(result, "查询进程")
        rows = []
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split(maxsplit=4)
            if len(parts) != 5 or not all(part.isdecimal() for part in parts[:2]):
                raise ToolException("无法解析 ps 输出")
            process_id, parent_id, owner, state, name = parts
            rows.append({"pid": int(process_id), "ppid": int(parent_id), "user": owner, "status": state, "name": name})
        return rows

    @tool
    async def list_processes(
        name: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        project_path: str | None = None,
    ) -> dict:
        """列出进程，可按名称或项目目录过滤。"""
        rows = await process_rows()
        if project_path and linux:
            result = await run(
                'for d in /proc/[0-9]*; do '
                '[ "$d/ns/pid" -ef /proc/self/ns/pid ] || continue; '
                'cwd=$(readlink "$d/cwd" 2>/dev/null) || continue; '
                'printf "%s\\0%s\\0" "${d##*/}" "$cwd"; done',
                "读取进程工作目录",
            )
            check_exit(result, "读取进程工作目录")
            fields = result.stdout.split("\0")
            workdirs = dict(zip(fields[::2], fields[1::2]))
            rows = [
                {**row, "workdir": workdirs[str(row["pid"])]}
                for row in rows
                if row["name"] not in {"bash", "dash", "sh", "zsh", "fish", "sshd"} and
                within_project(workdirs.get(str(row["pid"])), project_path, windows=False)
            ]
        if project_path and windows:
            rows = [row for row in rows if within_project(row.get("executable"), project_path, windows=True)]
        if name:
            rows = [row for row in rows if name.casefold() in row["name"].casefold()]
        return {"items": rows[:limit], "truncated": len(rows) > limit}

    @tool
    async def inspect_process(pid: Annotated[int, Field(ge=1, le=2_147_483_647)]) -> dict:
        """按 PID 查看进程。Linux 可额外返回工作目录，Windows 可返回可执行文件路径。"""
        rows = await process_rows(pid)
        if not rows:
            raise ToolException("找不到指定 PID，进程可能已经退出")
        process = rows[0]
        if linux:
            cwd = await run(f"readlink /proc/{pid}/cwd", "读取进程工作目录")
            process["workdir"] = cwd.stdout.strip() if cwd.exit_code == 0 else None
        return process

    @tool
    async def list_listening_ports(
        pid: Annotated[int, Field(ge=1, le=2_147_483_647)] | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict:
        """列出 TCP 监听地址和端口。进程不可见时 PID 为 null，按 PID 查询只返回已确认的匹配。"""
        rows = []
        if windows:
            result = await run("netstat -ano", "查询 TCP 监听端口")
            check_exit(result, "查询 TCP 监听端口")
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) != 5 or parts[0] != "TCP":
                    continue
                _, local, peer, state, owner = parts
                if state != "LISTENING" and peer not in {"0.0.0.0:0", "[::]:0"}:
                    continue
                address, _, port = local.rpartition(":")
                if not address or not port.isdecimal() or not owner.isdecimal():
                    raise ToolException("无法解析 netstat 的监听地址或 PID")
                rows.append({"address": address.strip("[]"), "port": int(port), "pid": int(owner)})
        else:
            result = await run("LC_ALL=C ss -H -ltnp", "查询 TCP 监听端口")
            check_exit(result, "查询 TCP 监听端口")
            for line in result.stdout.splitlines():
                if not line.strip():
                    continue
                parts = line.split(maxsplit=5)
                if len(parts) < 5:
                    raise ToolException("无法解析 ss 输出")
                address, _, port = parts[3].rpartition(":")
                if not address or not port.isdecimal():
                    raise ToolException("无法解析 ss 的监听地址")
                owners = re.findall(r",pid=(\d+),", parts[5]) if len(parts) == 6 else []
                for owner in dict.fromkeys(owners or [None]):
                    rows.append({"address": address.strip("[]"), "port": int(port), "pid": int(owner) if owner else None})
        ownership_incomplete = any(row["pid"] is None for row in rows)
        if pid is not None:
            rows = [row for row in rows if row["pid"] == pid]
        return {"items": rows[:limit], "truncated": len(rows) > limit, "ownership_incomplete": ownership_incomplete}

    tools = [list_processes, inspect_process, list_listening_ports]
    for item in tools:
        item.handle_tool_error = True
    return tools
