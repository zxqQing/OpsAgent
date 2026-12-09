"""对工具返回的文本和结构化数据做凭据脱敏。"""

import json
import re
from collections.abc import Iterable
from typing import Any


_REDACTED = "[已脱敏]"
_CREDENTIAL_KEY = re.compile(r"password|passwd|secret|token|api[_-]?key|private[_-]?key|authorization", re.I)
_CREDENTIAL_TEXT = re.compile(
    r"(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]+"
    r"|\b(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|authorization)[\"']?\s*[:=]\s*"
    r"(?:(?:bearer|basic)\s+)?(?:\"(?:\\.|[^\"\\\r\n])*\"|'(?:\\.|[^'\\\r\n])*'|[^\s,;]+)"
    r"|\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b[a-z][a-z0-9+.-]*://[^:\s/@]*:[^\s/@]+@",
    re.I,
)
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")


def redact_lines(lines: Iterable[str]) -> list[str]:
    """保留行号，屏蔽多行私钥和常见凭据。"""
    output = []
    inside_key = False
    for line in lines:
        inside_key = inside_key or _PRIVATE_KEY_BEGIN.search(line) is not None
        output.append(_REDACTED if inside_key else _CREDENTIAL_TEXT.sub(_REDACTED, line))
        if inside_key and _PRIVATE_KEY_END.search(line):
            inside_key = False
    return output


def redact(value: Any) -> Any:
    """递归处理结构化数据，保留字段及容器结构。"""
    if isinstance(value, dict):
        return {key: _REDACTED if _CREDENTIAL_KEY.search(str(key)) else redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return "\n".join(redact_lines(value.split("\n")))
    return value


def redact_tool_input(raw_input: str) -> object:
    """解析工具参数并脱敏，兼容纯文本参数。"""
    try:
        value = json.loads(raw_input)
    except ValueError:
        value = raw_input
    return redact(value)
