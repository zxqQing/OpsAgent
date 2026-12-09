"""本地和 SSH 环境共用的只读访问接口。"""

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


MAX_FILE_BYTES = 1_000_000


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    stdout: str
    stderr: str


class Environment(Protocol):
    async def run(self, command: str, *, timeout: float = 10) -> CommandResult: ...

    async def resolve_path(self, path: str) -> str: ...

    async def read_text(self, path: str, *, max_bytes: int = MAX_FILE_BYTES) -> str: ...

    async def list_dir(self, path: str) -> list[str]: ...

    async def close(self) -> None: ...


def _decode_file(data: bytes, max_bytes: int) -> str:
    if len(data) > max_bytes:
        raise ValueError(f"文件超过读取上限 {max_bytes} 字节")
    return data.decode("utf-8-sig")


class LocalEnvironment:
    """在 OpsAgent 所在主机执行命令和读取文件。"""

    def __init__(self, shell: str | None = None):
        if shell is None:
            shell = "powershell" if os.name == "nt" else "sh"
        if shell not in {"powershell", "cmd", "sh", "bash"}:
            raise ValueError(f"不支持的本地命令解释器: {shell}")
        self.shell = shell

    async def run(self, command: str, *, timeout: float = 10) -> CommandResult:
        if self.shell == "powershell":
            args = ("powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command)
        elif self.shell == "cmd":
            args = ("cmd.exe", "/D", "/C", command)
        else:
            args = (self.shell, "-c", command)

        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            process.kill()
            await process.communicate()
            raise

        return CommandResult(
            exit_code=process.returncode,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
        )

    async def resolve_path(self, path: str) -> str:
        return str(await asyncio.to_thread(Path(path).resolve, strict=True))

    async def read_text(self, path: str, *, max_bytes: int = MAX_FILE_BYTES) -> str:
        if max_bytes < 0:
            raise ValueError("max_bytes 不能为负数")

        def read() -> bytes:
            with Path(path).open("rb") as file:
                return file.read(max_bytes + 1)

        return _decode_file(await asyncio.to_thread(read), max_bytes)

    async def list_dir(self, path: str) -> list[str]:
        return await asyncio.to_thread(lambda: sorted(item.name for item in Path(path).iterdir()))

    async def close(self) -> None:
        return None


class SSHEnvironment:
    """复用 SSH 连接执行远程命令，并通过 SFTP 读取文件。"""

    def __init__(self, connection):
        self._connection = connection
        self._sftp = None
        self._sftp_lock = asyncio.Lock()
        self._command_slots = asyncio.Semaphore(4)

    @classmethod
    async def connect(
        cls,
        host: str,
        *,
        port: int = 22,
        username: str,
        password: str | None = None,
        private_key: str | None = None,
        private_key_path: str | None = None,
    ) -> "SSHEnvironment":
        import asyncssh

        if private_key is not None and private_key_path is not None:
            raise ValueError("私钥内容和私钥路径只能提供一个")

        options = {}
        if password is not None:
            options["password"] = password
        if private_key is not None:
            options["client_keys"] = [asyncssh.import_private_key(private_key)]
        if private_key_path is not None:
            options["client_keys"] = [private_key_path]

        connection = await asyncio.wait_for(
            asyncssh.connect(host, port=port, username=username, **options),
            timeout=10,
        )
        return cls(connection)

    async def run(self, command: str, *, timeout: float = 10) -> CommandResult:
        # 并行工具共用一条连接，限制同时打开的 SSH exec 通道数。
        async with self._command_slots:
            result = await self._connection.run(command, check=False, timeout=timeout)
        return CommandResult(
            exit_code=result.exit_status,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    async def _get_sftp(self):
        async with self._sftp_lock:
            if self._sftp is None:
                self._sftp = await self._connection.start_sftp_client()
            return self._sftp

    async def resolve_path(self, path: str) -> str:
        sftp = await self._get_sftp()
        return await sftp.realpath(path)

    async def read_text(self, path: str, *, max_bytes: int = MAX_FILE_BYTES) -> str:
        if max_bytes < 0:
            raise ValueError("max_bytes 不能为负数")
        sftp = await self._get_sftp()
        async with sftp.open(path, "rb") as file:
            data = await file.read(max_bytes + 1)
        return _decode_file(data, max_bytes)

    async def list_dir(self, path: str) -> list[str]:
        sftp = await self._get_sftp()
        return sorted(await sftp.listdir(path))

    async def close(self) -> None:
        if self._sftp is not None:
            self._sftp.exit()
            self._sftp = None
        self._connection.close()
        await self._connection.wait_closed()


async def open_project_environment(
    environment_type: str,
    connection_config: Mapping[str, Any] | None,
    *,
    ssh_password: str | None = None,
    ssh_private_key: str | None = None,
) -> Environment:
    """根据项目连接配置打开运行环境，调用方负责关闭。"""
    if environment_type == "LOCAL":
        return LocalEnvironment()
    if environment_type != "SSH":
        raise ValueError("不支持的项目环境类型")
    if not connection_config:
        raise ValueError("SSH 项目缺少连接配置")

    host = connection_config["host"]
    port = connection_config.get("port", 22)
    username = connection_config["username"]
    auth_type = connection_config.get("auth_type")
    if auth_type == "PASSWORD":
        if not ssh_password:
            raise ValueError("本次请求缺少 SSH 密码")
        return await SSHEnvironment.connect(host, port=port, username=username, password=ssh_password)
    if auth_type == "KEY":
        private_key_path = connection_config.get("private_key_path")
        if not ssh_private_key and not private_key_path:
            raise ValueError("本次请求缺少 SSH 私钥或已配置的私钥路径")
        return await SSHEnvironment.connect(
            host, port=port, username=username,
            private_key=ssh_private_key, private_key_path=private_key_path,
        )
    raise ValueError("不支持的 SSH 认证方式")
