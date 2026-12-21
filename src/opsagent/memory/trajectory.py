"""从 Redis 归档的对话轮次中提取供总结使用的内容。"""

from src.opsagent.schemas.session import ChatTurn
from src.opsagent.tools.redaction import redact


def build_trajectory(turn: ChatTurn) -> tuple[dict, dict[str, dict[str, str]]]:
    sources: dict[str, dict[str, str]] = {}
    tools: dict[tuple[str, str], dict] = {}
    text_blocks: dict[tuple[str, str], str] = {}
    final_reply_id = ""

    def add_source(ref: str, kind: str, text: str) -> None:
        summary = redact(text).strip()[:3000]
        if summary:
            sources[ref] = {"type": kind, "summary": summary, "ref": ref}

    add_source(f"{turn.id}/question", "user_report", turn.question)
    for event in turn.events:
        name, data = event.name.upper(), event.data
        reply_id = data.get("reply_id") or ""
        ref = f"{turn.id}/{event.id}"
        if name == "REPLY_END":
            final_reply_id = reply_id
        elif name in ("TEXT_BLOCK_DELTA", "TEXT_BLOCK_END"):
            key = (reply_id, data.get("block_id") or "")
            if isinstance(data.get("text"), str):
                text_blocks[key] = data["text"]
            elif isinstance(data.get("delta"), str):
                text_blocks[key] = text_blocks.get(key, "") + data["delta"]
        elif name == "HINT_BLOCK" and data.get("source") == "steering":
            parts = data.get("hint") or []
            add_source(ref, "user_report", "\n".join(
                part["text"] for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ))
        elif name == "EXTERNAL_EXECUTION_RESULT":
            add_source(ref, "user_report", "\n".join(
                part["text"]
                for result in data.get("execution_results") or [] if isinstance(result, dict)
                for part in result.get("output") or []
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ))

        call_id = data.get("tool_call_id")
        if not call_id or not name.startswith("TOOL_"):
            continue
        tool = tools.setdefault((reply_id, call_id), {"name": "", "output": []})
        if data.get("tool_call_name"):
            tool["name"] = data["tool_call_name"]
        if name in ("TOOL_CALL_START", "TOOL_CALL_END") and data.get("input") is not None:
            tool["input"] = redact(data["input"])
        elif name == "TOOL_RESULT_TEXT_DELTA" and isinstance(data.get("delta"), str):
            tool["output"].append(data["delta"])
        elif name == "TOOL_RESULT_END":
            state = str(data.get("state", "")).lower()
            metadata = data.get("metadata") or {}
            output = "".join(tool.pop("output", []))
            if metadata.get("tool_state") == "running":
                tool["output"] = []
                continue
            if metadata.get("source") == "historical_experience":
                kind = "historical_experience"
            elif metadata.get("delegate_task_id") or "askuser" in tool["name"].lower().replace("_", ""):
                kind = "delegate_result" if metadata.get("delegate_task_id") else "user_report"
            else:
                kind = "tool_result" if state in ("success", "completed") else "tool_failure"
            add_source(ref, kind, output)
            tool.update(state=state, evidence_ref=ref if ref in sources else None, output=[])

    reported_sources = list(sources.values())
    sources = {item["ref"]: item for item in reported_sources[:1] + reported_sources[1:][-24:]}
    payload = {
        "turn_id": turn.id,
        "question": redact(turn.question)[:3000],
        "tools": [{key: value for key, value in tool.items() if key != "output"}
                  for tool in list(tools.values())[-24:]],
        "evidence": list(sources.values()),
        "final_answer": redact("\n".join(
            text for (reply_id, _), text in text_blocks.items() if not final_reply_id or reply_id == final_reply_id
        ))[:6000],
    }
    return payload, sources
