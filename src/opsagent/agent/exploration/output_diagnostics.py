"""打印结构化输出的校验诊断。"""

import json
from typing import Any

from langchain_core.messages import AIMessage
from pydantic import ValidationError

from src.opsagent.tools.redaction import redact


def print_rejected_output(
    label: str, schema: str, error: Exception, *, message: AIMessage | None = None,
) -> None:
    """打印最后的提交候选和字段路径，不打印工具返回的原始数据。"""
    diagnostic: dict[str, Any] = {"schema": schema, "error": type(error).__name__}
    source = getattr(error, "source", error)
    while not isinstance(source, ValidationError) and source.__cause__ is not None:
        source = source.__cause__
    if isinstance(source, ValidationError):
        diagnostic["fields"] = [
            {"path": ".".join(map(str, issue["loc"])) or "$", "type": issue["type"]}
            for issue in source.errors(include_input=False, include_context=False, include_url=False)
        ]
    failed_message = getattr(error, "ai_message", None)
    if isinstance(failed_message, AIMessage):
        message = failed_message
    if message is not None:
        answer = message.text.strip()
        if answer.startswith("```json") and answer.endswith("```"):
            answer = answer.removeprefix("```json").removesuffix("```").strip()
        if answer:
            try:
                diagnostic["output"] = json.loads(answer)
            except ValueError:
                diagnostic["output"] = answer
        if message.tool_calls or message.invalid_tool_calls:
            diagnostic["tool_calls"] = [
                {"name": call["name"], **({"args": call["args"]} if call["name"] == schema else {})}
                for call in [*message.tool_calls, *message.invalid_tool_calls]
            ]
    print(f"{label}[输出校验失败]", json.dumps(redact(diagnostic), ensure_ascii=False), flush=True)
