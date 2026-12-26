"""从归档事件组装本轮对话和带引用的证据。"""

from src.opsagent.schemas.session import ChatTurn
from src.opsagent.tools.redaction import redact, redact_tool_input


def build_trajectory(turn: ChatTurn) -> dict:
    question = redact(turn.question)
    evidence = [{"ref": f"{turn.id}/question", "type": "user_report", "content": question}]
    calls: dict[tuple[str, str], dict] = {}
    outputs: dict[tuple[str, str], list[str]] = {}
    text_blocks: dict[tuple[str, str], str] = {}
    final_reply_id = ""

    for event in turn.events:
        name, data = event.name.upper(), event.data
        reply_id = data.get("reply_id", "")
        ref = f"{turn.id}/{event.id}"
        if name == "REPLY_END":
            final_reply_id = reply_id
        elif name in ("TEXT_BLOCK_DELTA", "TEXT_BLOCK_END"):
            block = (reply_id, data["block_id"])
            if name == "TEXT_BLOCK_DELTA":
                text_blocks[block] = text_blocks.get(block, "") + data["delta"]
            elif data.get("text") is not None:
                text_blocks[block] = data["text"]
        elif name == "USER_CONFIRM_RESULT":
            evidence.append({"ref": ref, "type": "approval", "content": redact(data)})
        elif name == "EXTERNAL_EXECUTION_RESULT":
            evidence.append({"ref": ref, "type": "user_report", "content": redact(data)})
        elif name == "HINT_BLOCK" and data.get("source") in {"steering", "delegate_result"}:
            kind = "user_report" if data["source"] == "steering" else "delegate_result"
            evidence.append({"ref": ref, "type": kind, "content": redact(data["hint"])})

        call_id = data.get("tool_call_id")
        if not call_id or not name.startswith("TOOL_"):
            continue

        key = (reply_id, call_id)
        tool = calls.setdefault(key, {"reply_id": reply_id, "tool_call_id": call_id})
        if data.get("tool_call_name"):
            tool["name"] = data["tool_call_name"]
        if name in ("TOOL_CALL_START", "TOOL_CALL_END") and data.get("input") is not None:
            value = data["input"]
            tool["input"] = redact_tool_input(value) if isinstance(value, str) else redact(value)
        elif name == "TOOL_RESULT_TEXT_DELTA":
            outputs.setdefault(key, []).append(data["delta"])
        elif name == "TOOL_RESULT_END":
            output = "".join(outputs.pop(key, []))
            metadata = data.get("metadata") or {}
            if metadata.get("tool_state") == "running":
                continue
            state = data["state"]
            if metadata.get("source") == "historical_experience":
                kind = "historical_experience"
            elif metadata.get("delegate_task_id"):
                kind = "delegate_result"
            elif tool.get("name", "").lower().replace("_", "") == "askuser":
                kind = "user_report"
            else:
                kind = "tool_result" if state in ("success", "completed") else "tool_failure"
            tool.update(state=state, evidence_ref=ref)
            evidence.append({"ref": ref, "type": kind, "content": redact(output)})

    final_answer = "\n".join(
        text for (reply_id, _), text in text_blocks.items()
        if not final_reply_id or reply_id == final_reply_id
    )
    return {
        "turn_id": turn.id,
        "question": question,
        "final_answer": redact(final_answer),
        "tools": list(calls.values()),
        "evidence": evidence,
    }
