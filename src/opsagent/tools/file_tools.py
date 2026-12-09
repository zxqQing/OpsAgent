"""项目目录内的只读文件工具。"""

import asyncio
import ntpath
import posixpath
from pathlib import Path
from typing import Annotated

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import Field

from src.opsagent.tools.environment import Environment, SSHEnvironment
from src.opsagent.tools.redaction import redact_lines


_EXCLUDED_SOURCE_DIRS = {".git", "node_modules", "target", "dist", ".venv", "__pycache__"}
_SECRET_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".jks"}


def _visible_source_name(name: str) -> bool:
    lower = name.lower()
    return (
        lower not in _EXCLUDED_SOURCE_DIRS
        and not lower.startswith(".env")
        and lower not in {".git-credentials", ".netrc", ".npmrc", "id_rsa", "id_ed25519"}
        and Path(lower).suffix not in _SECRET_SUFFIXES
    )


def build_file_tools(
    environment: Environment, project_path: str, *, os_name: str, source_only: bool = False,
) -> list[BaseTool]:
    """将文件工具绑定到项目根目录及目标系统。"""
    if not project_path:
        raise ValueError("文件工具需要项目根目录")

    windows = os_name.lower().startswith("windows")
    path_module = ntpath if windows else posixpath
    windows_sftp = windows and isinstance(environment, SSHEnvironment)
    if windows_sftp:
        project_path = project_path.replace("\\", "/")
        if ntpath.splitdrive(project_path)[0].endswith(":") and ntpath.isabs(project_path):
            project_path = "/" + project_path

    async def scoped_path(relative_path: str) -> str:
        parts = relative_path.replace("\\", "/").split("/") if windows else relative_path.split("/")
        if (
            any(part == ".." for part in parts)
            or relative_path.startswith(("/", "\\")) and windows
            or path_module.isabs(relative_path)
            or "\0" in relative_path
            or windows and any(":" in part or ntpath.isreserved(part) for part in parts if part not in {"", "."})
        ):
            raise ToolException("请使用项目目录内的相对路径")

        root = await environment.resolve_path(project_path)
        if windows_sftp:
            candidate = posixpath.join(root.replace("\\", "/"), *parts)
        else:
            candidate = path_module.join(root, relative_path)
        resolved = await environment.resolve_path(candidate)
        root_key = path_module.normcase(path_module.normpath(root))
        resolved_key = path_module.normcase(path_module.normpath(resolved))
        try:
            inside_project = path_module.commonpath([root_key, resolved_key]) == root_key
        except ValueError:
            inside_project = False
        if not inside_project:
            raise ToolException("路径解析后位于项目目录之外")
        if source_only:
            original = parts
            resolved_parts = path_module.relpath(resolved, root).replace("\\", "/").split("/")
            if not all(_visible_source_name(part) for part in [*original, *resolved_parts]):
                raise ToolException("文件不属于可探查的源码范围")
        return resolved

    @tool
    async def list_files(
        path: str = ".",
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
    ) -> dict:
        """列出项目相对目录下的一层条目。path='.' 表示项目根目录。"""
        try:
            async with asyncio.timeout(10):
                entries = await environment.list_dir(await scoped_path(path))
        except ToolException:
            raise
        except Exception as exc:
            raise ToolException(f"无法列出项目目录（{type(exc).__name__}）") from exc
        entries = [
            name for name in entries
            if name not in {".", ".."} and (not source_only or _visible_source_name(name))
        ]
        return {"path": path, "entries": entries[:limit], "truncated": len(entries) > limit}

    @tool
    async def read_file(
        path: str,
        max_bytes: Annotated[int, Field(ge=1, le=65_536)] = 16_384,
    ) -> dict:
        """使用项目相对路径读取 UTF-8 文本；文件超出字节上限时返回错误。"""
        try:
            async with asyncio.timeout(10):
                content = await environment.read_text(await scoped_path(path), max_bytes=max_bytes)
        except ToolException:
            raise
        except (UnicodeError, ValueError) as exc:
            raise ToolException("文件不是 UTF-8 文本或超过读取上限") from exc
        except Exception as exc:
            raise ToolException(f"无法读取项目文件（{type(exc).__name__}）") from exc
        return {"path": path, "content": content}

    @tool
    async def search_text(
        query: Annotated[str, Field(min_length=1, max_length=200)],
        path: str = ".",
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
        include_content: bool = False,
    ) -> dict:
        """在源码子目录中搜索字面文本，返回相对路径和行号。大项目按模块缩小搜索范围。"""
        target = Path(await scoped_path(path))
        root = Path(await scoped_path("."))
        if not target.is_dir():
            raise ToolException("搜索路径必须是源码目录")

        def search() -> dict:
            matches = []
            visited = 0
            skipped = False
            for directory, subdirs, names in target.walk():
                subdirs[:] = sorted(
                    name for name in subdirs
                    if _visible_source_name(name) and not (directory / name).is_junction()
                )
                visited += 1
                for name in sorted(names):
                    visited += 1
                    if visited > 1200:
                        return {"matches": matches, "truncated": True}
                    file = directory / name
                    if not _visible_source_name(name) or file.is_symlink() or not file.is_file():
                        continue
                    try:
                        with file.open("rb") as src:
                            raw = src.read(65_537)
                        if len(raw) > 65_536:
                            skipped = True
                            continue
                        if b"\x00" in raw:
                            continue
                        content_lines = raw.decode("utf-8-sig").splitlines()
                        safe_lines = redact_lines(content_lines) if include_content else None
                        for line, content in enumerate(content_lines, 1):
                            if query in content:
                                match = {"path": file.relative_to(root).as_posix(), "line": line}
                                if safe_lines is not None:
                                    match["text"] = safe_lines[line - 1]
                                matches.append(match)
                                if len(matches) >= limit:
                                    return {"matches": matches, "truncated": True}
                    except OSError:
                        skipped = True
                        continue
                    except UnicodeError:
                        continue
                if visited > 1200:
                    return {"matches": matches, "truncated": True}
            return {"matches": matches, "truncated": include_content and skipped}

        return await asyncio.to_thread(search)

    tools = [list_files, read_file, search_text] if source_only else [list_files, read_file]
    for item in tools:
        item.handle_tool_error = True
    return tools
