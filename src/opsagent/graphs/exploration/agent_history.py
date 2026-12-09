"""采集单次 Agent 调用的输出，供发现图追加到对应 Agent 的历史。"""

from time import perf_counter
from typing import TypedDict
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import ToolMessage
from langchain_core.outputs import LLMResult
from pydantic import BaseModel


class AgentRun(TypedDict):
    round: int
    task_id: str
    events: list[dict]


class AgentOutputCapture(AsyncCallbackHandler):
    def __init__(self, label: str | None = None) -> None:
        self.events: list[dict] = []
        self.label = label
        self._running: dict[UUID, tuple[float, str, str]] = {}

    def _start(self, run_id: UUID, operation: str, metadata: dict | None) -> None:
        label = (metadata or {}).get("opsagent_progress_label", self.label)
        if label is not None:
            self._running[run_id] = (perf_counter(), label, operation)
            print(f"{label} {operation}开始", flush=True)

    def _finish(self, run_id: UUID, *, failed: bool = False) -> None:
        entry = self._running.pop(run_id, None)
        if entry is not None:
            started_at, label, operation = entry
            status = "失败" if failed else "完成"
            print(f"{label} {operation}{status}，耗时 {perf_counter() - started_at:.2f} 秒", flush=True)

    def record(self, event: str, output, *, run_id: UUID | None = None) -> None:
        entry = {"event": event, "output": output}
        if run_id is not None:
            entry["run_id"] = str(run_id)
        self.events.append(entry)

    def record_error(self, event: str, error: BaseException, *, run_id: UUID | None = None) -> None:
        self.record(event, {"type": type(error).__name__, "message": str(error)}, run_id=run_id)

    async def on_chat_model_start(self, serialized, messages, *, run_id: UUID, **kwargs) -> None:
        self._start(run_id, "模型请求", kwargs.get("metadata"))

    async def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs) -> None:
        self._finish(run_id)
        self.record("model_output", response.model_dump(), run_id=run_id)

    async def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs) -> None:
        self._finish(run_id, failed=True)
        partial_response = kwargs.get("response")
        if isinstance(partial_response, LLMResult) and partial_response.generations:
            self.record("model_output", partial_response.model_dump(), run_id=run_id)
        self.record_error("model_error", error, run_id=run_id)

    async def on_tool_start(self, serialized: dict, input_str: str, *, run_id: UUID, **kwargs) -> None:
        name = serialized.get("name")
        self._start(run_id, f"工具 {name} ", kwargs.get("metadata"))
        inputs = kwargs.get("inputs")
        self.record(
            "tool_call", {"name": name, "arguments": input_str if inputs is None else inputs},
            run_id=run_id,
        )

    async def on_tool_end(self, output, *, run_id: UUID, **kwargs) -> None:
        self._finish(run_id, failed=isinstance(output, ToolMessage) and output.status == "error")
        payload = output.model_dump() if isinstance(output, BaseModel) else output
        self.record("tool_output", payload, run_id=run_id)

    async def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs) -> None:
        self._finish(run_id, failed=True)
        self.record_error("tool_error", error, run_id=run_id)
