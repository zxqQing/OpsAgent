"""Resolve a configured source tree once per discovery run."""

import asyncio
import base64
import os
import signal
import subprocess
from collections.abc import Callable
from contextlib import ExitStack, suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from time import perf_counter

from src.opsagent.schemas.project import SourceConfigRequest


GIT_TIMEOUT = 90
GIT_CLEANUP_TIMEOUT = 5


class SourcePreparationError(RuntimeError):
    """A safe-to-report source preparation failure."""


def _git_failure_reason(stderr: bytes) -> str:
    detail = stderr.decode("utf-8", errors="replace").lower()
    if any(marker in detail for marker in (
        "authentication failed", "permission denied", "terminal prompts disabled", "error: 401", "error: 403",
    )):
        return "仓库认证失败或访问被拒绝"
    if "repository not found" in detail or "error: 404" in detail:
        return "仓库不存在或当前凭据无权访问"
    if any(marker in detail for marker in ("couldn't find remote ref", "not our ref", "invalid refspec")):
        return "找不到配置的分支、标签或提交"
    if any(marker in detail for marker in ("could not resolve host", "could not resolve proxy")):
        return "无法解析 Git 服务或代理地址"
    if "certificate" in detail and any(marker in detail for marker in ("ssl", "tls", "schannel")):
        return "TLS 证书校验失败"
    if any(marker in detail for marker in ("failed to connect", "connection timed out", "connection reset")):
        return "连接 Git 服务失败或中断"
    return "Git 命令执行失败"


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


async def _git(
    directory: Path, *args: str, git_auth: tuple[str, str] | None = None, action: str | None = None,
    progress: Callable[[str], None] | None = None,
) -> str:
    action = action or args[0]
    started_at = perf_counter()
    if progress is not None:
        progress(f"正在执行 Git {action}")
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    env.setdefault("GCM_INTERACTIVE", "Never")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    if git_auth is not None:
        url, token = git_auth
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        settings = {
            "credential.helper": "",
            f"http.{url}.extraHeader": f"Authorization: Basic {auth}",
            f"http.{url}.followRedirects": "false",
            f"http.{url}.sslVerify": "true",
        }
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        for index, (key, value) in enumerate(settings.items(), count):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        env["GIT_CONFIG_COUNT"] = str(count + len(settings))
        for name in ("GIT_TRACE", "GIT_TRACE_CURL", "GIT_CURL_VERBOSE", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF"):
            env.pop(name, None)
    process_options = {} if os.name == "nt" else {"start_new_session": True}
    # Windows 上 Git 的辅助进程可能仍持有输出管道，重定向后只等待 Git 进程退出。
    with TemporaryFile() as stdout_file, TemporaryFile() as stderr_file:
        process = await asyncio.create_subprocess_exec(
            "git", "-c", "protocol.ext.allow=never", "-c", "protocol.file.allow=never",
            *args, cwd=directory, env=env, stdout=stdout_file, stderr=stderr_file, **process_options,
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=GIT_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError) as error:
            if progress is not None and isinstance(error, TimeoutError):
                progress(f"Git {action} 已达到 {GIT_TIMEOUT:g} 秒超时，正在清理子进程")
            await _stop_git(process)
            if isinstance(error, TimeoutError):
                raise SourcePreparationError(f"Git {action} 超过 {GIT_TIMEOUT:g} 秒。") from error
            raise
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout, stderr = stdout_file.read(), stderr_file.read()
    if process.returncode:
        reason = _git_failure_reason(stderr)
        raise SourcePreparationError(f"Git {action} 失败。{reason}（退出码 {process.returncode}）。")
    if progress is not None:
        progress(f"Git {action} 完成，耗时 {perf_counter() - started_at:.2f} 秒")
    return stdout.decode("utf-8", errors="replace").strip()


async def prepare_source(
    config: SourceConfigRequest, resources: ExitStack, *, git_token: str | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[Path, str | None, str | None]:
    """Return the exploration root, verified commit, and a note if the tree is not pinned."""
    commit = None
    note = None
    if config.kind == "git":
        root = Path(resources.enter_context(TemporaryDirectory(prefix="opsagent-source-")))
        url = config.git_url
        assert url is not None
        await _git(root, "init", "--template=", progress=progress)
        await _git(
            root, "fetch", "--depth=1", "--no-recurse-submodules", "--", url, config.ref or "HEAD",
            git_auth=(url, git_token) if git_token else None,
            progress=progress,
        )
        commit = await _git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}", progress=progress)
        await _git(
            root, "-c", f"core.hooksPath={root / '.git' / 'no-hooks'}", "checkout", "--detach", commit,
            action="checkout", progress=progress,
        )
    else:
        local_path = config.local_path
        assert local_path is not None
        root = Path(local_path).resolve(strict=True)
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

    root = root.resolve()
    selected = (root / (config.subdir or ".")).resolve(strict=True)
    if not selected.is_relative_to(root) or not selected.is_dir():
        raise SourcePreparationError("源码子目录不可用。")
    return selected, commit, note
