"""Prepare a configured local source directory for discovery."""

import asyncio
import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryFile

from src.opsagent.schemas.project import LocalSourceRequest


GIT_TIMEOUT = 90
GIT_CLEANUP_TIMEOUT = 5


class SourcePreparationError(RuntimeError):
    """A safe-to-report source preparation failure."""


async def _stop_git(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        async with asyncio.timeout(GIT_CLEANUP_TIMEOUT):
            if os.name == "nt":
                terminator = await asyncio.create_subprocess_exec(
                    "taskkill.exe", "/PID", str(process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                try:
                    await terminator.wait()
                finally:
                    if terminator.returncode is None:
                        with suppress(OSError):
                            terminator.kill()
            else:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
    except (TimeoutError, OSError):
        if process.returncode is None:
            with suppress(OSError):
                process.kill()


async def _git(directory: Path, *args: str) -> str:
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    process_options = {} if os.name == "nt" else {"start_new_session": True}
    # Windows 上 Git 的辅助进程可能仍持有输出管道，重定向后只等待 Git 进程退出。
    with TemporaryFile() as stdout_file:
        process = await asyncio.create_subprocess_exec(
            "git", "-c", "protocol.ext.allow=never", "-c", "protocol.file.allow=never",
            *args, cwd=directory, env=env, stdout=stdout_file, stderr=asyncio.subprocess.DEVNULL, **process_options,
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=GIT_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError):
            await _stop_git(process)
            raise
        if process.returncode:
            raise SourcePreparationError(f"Git {args[0]} 执行失败（退出码 {process.returncode}）。")
        stdout_file.seek(0)
        return stdout_file.read().decode("utf-8", errors="replace").strip()


async def prepare_source(config: LocalSourceRequest) -> tuple[Path, str | None, str | None]:
    """Return the exploration root, verified commit, and a note if the tree is not pinned."""
    commit = None
    note = None
    root = Path(config.local_path).resolve(strict=True)
    if not root.is_dir():
        raise SourcePreparationError("本地源码路径不是目录。")
    try:
        head = await _git(root, "rev-parse", "--verify", "HEAD^{commit}")
    except (OSError, SourcePreparationError, TimeoutError):
        pass
    else:
        try:
            dirty = await _git(root, "status", "--porcelain", "--untracked-files=normal")
        except (OSError, SourcePreparationError, TimeoutError):
            note = "本地源码工作区状态待核，无法将本次分析固定到提交。"
        else:
            if dirty:
                note = "本地源码工作区存在未提交改动。"
            else:
                commit = head

    selected = (root / (config.subdir or ".")).resolve(strict=True)
    if not selected.is_relative_to(root) or not selected.is_dir():
        raise SourcePreparationError("源码子目录不可用。")
    return selected, commit, note
