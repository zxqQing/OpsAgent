from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import subprocess
import sys
from ctypes import wintypes

from agentscope.tool import Bash
from agentscope.tool._builtin._backend import ExecResult, LocalBackend


logger = logging.getLogger(__name__)

# 启动器先等后端授权，再启动 cmd.exe。这样 cmd.exe 创建 ssh.exe 之前，
# 启动器已经加入本次调用专用的 Windows Job Object。
_LAUNCHER = """
import subprocess
import sys

if sys.stdin.buffer.read(1) != b"1":
    raise SystemExit(125)

try:
    raise SystemExit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))
except OSError as error:
    print(error, file=sys.stderr)
    raise SystemExit(127)
"""


class _WindowsJob:
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100

    def __init__(self) -> None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.TerminateJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL

        self._kernel = kernel
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def attach(self, pid: int) -> None:
        rights = self._PROCESS_TERMINATE | self._PROCESS_SET_QUOTA
        process_handle = self._kernel.OpenProcess(rights, False, pid)
        if not process_handle:
            raise ctypes.WinError(ctypes.get_last_error())

        try:
            if not self._kernel.AssignProcessToJobObject(self._handle, process_handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self._kernel.CloseHandle(process_handle)

    def terminate(self) -> None:
        if not self._kernel.TerminateJobObject(self._handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        self._kernel.CloseHandle(self._handle)


class WindowsJobBackend(LocalBackend):
    cleanup_timeout = 2.0

    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> ExecResult:
        if os.name != "nt":
            return await super().exec_shell(command, cwd=cwd, timeout=timeout)

        try:
            job = _WindowsJob()
        except OSError as error:
            return ExecResult(
                exit_code=126, stdout=b"", stderr=str(error).encode("utf-8"),
            )

        try:
            try:
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-B",
                    "-c",
                    _LAUNCHER,
                    *command,
                    cwd=cwd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except OSError as error:
                return ExecResult(
                    exit_code=127, stdout=b"", stderr=str(error).encode("utf-8"),
                )

            try:
                job.attach(process.pid)
            except OSError as error:
                # 启动器还在等待授权。关闭输入后，它会退出，命令不会启动。
                if process.stdin is not None:
                    process.stdin.close()
                output_task = asyncio.create_task(process.communicate())
                await self._finish_output(process, output_task)
                return ExecResult(
                    exit_code=126, stdout=b"", stderr=str(error).encode("utf-8"),
                )

            output_task = asyncio.create_task(process.communicate(b"1"))
            try:
                stdout, stderr = await asyncio.wait_for(
                    asyncio.shield(output_task), timeout=timeout,
                )
            except TimeoutError:
                await self._stop(job, process, output_task)
                # 保留 AgentScope Bash 识别超时所需的结果格式。
                return ExecResult(exit_code=-1, stdout=b"", stderr=b"timed out")
            except asyncio.CancelledError:
                await self._stop(job, process, output_task)
                raise
            except Exception:
                await self._stop(job, process, output_task)
                raise

            return ExecResult(
                exit_code=process.returncode if process.returncode is not None else -1,
                stdout=stdout,
                stderr=stderr,
            )
        finally:
            job.close()

    async def _stop(
        self,
        job: _WindowsJob,
        process: asyncio.subprocess.Process,
        output_task: asyncio.Task[tuple[bytes, bytes]],
    ) -> None:
        try:
            # 终止本次调用中的启动器、cmd.exe 和 ssh.exe。
            job.terminate()
        except OSError:
            logger.exception("结束 Bash 进程树失败，启动器 PID=%s", process.pid)
            if process.returncode is None:
                try:
                    process.kill()
                except OSError:
                    logger.exception("结束 Bash 启动器失败，PID=%s", process.pid)

        await self._finish_output(process, output_task)

    async def _finish_output(
        self,
        process: asyncio.subprocess.Process,
        output_task: asyncio.Task[tuple[bytes, bytes]],
    ) -> None:
        done, _ = await asyncio.wait({output_task}, timeout=self.cleanup_timeout)
        if done:
            await asyncio.gather(output_task, return_exceptions=True)
            return

        # asyncio.Process 没有公开的管道关闭接口。这里用 transport 兜底，
        # 让工具能够按时返回，不继续等待读取结束。
        output_task.cancel()
        output_task.add_done_callback(self._consume_result)
        transport = getattr(process, "_transport", None)
        if transport is not None:
            transport.close()

    @staticmethod
    def _consume_result(task: asyncio.Task[tuple[bytes, bytes]]) -> None:
        if not task.cancelled():
            task.exception()
