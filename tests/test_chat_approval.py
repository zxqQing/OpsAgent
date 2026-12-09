import asyncio
import json
import socket
import time
from fnmatch import fnmatchcase
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agentscope.agent import Agent
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse
from agentscope.tool import FunctionTool, Toolkit
from fastapi import FastAPI
import httpx
import pytest
import uvicorn

from src.opsagent.agent.operation import agent as operation, approval_agent, chat as chat_service
from src.opsagent.api import chat as chat_api
from src.opsagent.api import session as session_api
from src.opsagent.repositories import session_repository
from src.opsagent.schemas.chat import ChatConflict, ChatRequest
from src.opsagent.schemas.session import SessionSummary
from src.opsagent.session import session_service


SESSION = {"project_id": "project", "session_id": "session"}
STREAM_URL = "/chat/sessions/session/stream"


def send_message(client, text="排查 search 容器"):
    return client.post("/chat/", json={**SESSION, "input": {"type": "message", "text": text}})


def start_session(client, text="排查 search 容器"):
    accepted = send_message(client, text)
    assert accepted.status_code == 202
    return client.stream("GET", STREAM_URL, params={
        "project_id": SESSION["project_id"], "after": accepted.json()["after"],
    })


def confirm(client, approval_id, confirmed, **session):
    return client.post("/chat/", json={
        **SESSION, **session,
        "input": {"type": "approval", "approval_id": approval_id, "confirmed": confirmed},
    })


@pytest.fixture
def chat_client(monkeypatch):
    monkeypatch.setattr(session_service, "_sessions", {})
    records = {}

    def save(key, value, **_options):
        records[key] = value

    async def scan_iter(match, **_options):
        for key in records:
            if fnmatchcase(key, match):
                yield key

    redis = SimpleNamespace(
        records=records,
        get=AsyncMock(side_effect=records.get),
        set=AsyncMock(side_effect=save),
        scan_iter=scan_iter,
    )
    monkeypatch.setattr(session_service, "get_redis_client", lambda: redis)
    summaries = {}

    async def upsert(key, title, created_at, updated_at):
        summary = summaries.setdefault(key, SessionSummary(session_id=key[1], title=title, updated_at=created_at))
        summary.updated_at = max(summary.updated_at, updated_at)

    async def touch(key, updated_at):
        if key in summaries:
            summaries[key].updated_at = max(summaries[key].updated_at, updated_at)

    async def list_sessions(project_id):
        return sorted(
            (summary for key, summary in summaries.items() if key[0] == project_id),
            key=lambda summary: (summary.updated_at, summary.session_id), reverse=True,
        )

    monkeypatch.setattr(session_repository, "upsert_session", upsert)
    monkeypatch.setattr(session_repository, "touch_session", touch)
    monkeypatch.setattr(session_repository, "list_sessions", list_sessions)
    monkeypatch.setattr(session_repository, "get_session_summary", AsyncMock(side_effect=summaries.get))
    monkeypatch.setattr(operation.project_repository, "get_by_id", AsyncMock(return_value=SimpleNamespace(profile=None)))
    monkeypatch.setattr(operation, "approval_tool_call", AsyncMock(return_value=False))
    executed = []

    class FixtureModel:
        model = "local-fixture"
        context_size = 32768
        formatter = SimpleNamespace(supported_input_media_types={"text"})

        async def count_tokens(self, messages, tools=None, **_kwargs):
            return 100

        async def __call__(self, messages, **_kwargs):
            turn_messages = []
            for message in messages:
                if message.role == "user":
                    turn_messages.clear()
                turn_messages.append(message)
            results = [block for message in turn_messages for block in message.get_content_blocks("tool_result")]
            question = turn_messages[0].get_text_content()
            if len(results) >= (2 if question in {"连续审批", "同批审批"} else 1):
                return ChatResponse(content=[TextBlock(text="诊断已继续")], is_last=True)
            call = ToolCallBlock(
                id=f"read-log-{len(results)}", name="ReadLog",
                input='{"service":"search","token":"fixture-token"}',
            )
            if question == "同批审批" and not results:
                other = ToolCallBlock(
                    id="read-other-log", name="ReadLog",
                    input='{"service":"other","token":"fixture-token"}',
                )
                return ChatResponse(content=[call, other], is_last=True)
            return ChatResponse(content=[call], is_last=True)

    def read_log(service: str, token: str) -> str:
        assert service in {"search", "other"} and token == "fixture-token"
        executed.append("read-log" if service == "search" else "read-other-log")
        return "测试日志"

    def build_agent(state, _profile):
        return Agent(
            name="Agent",
            system_prompt="Local diagnostic fixture.",
            state=state,
            model=FixtureModel(),
            toolkit=Toolkit(tools=[FunctionTool(read_log, name="ReadLog", description="Read a fixture log.")]),
        )

    monkeypatch.setattr(operation, "_build_agent", build_agent)
    app = FastAPI()
    app.include_router(chat_api.router)
    app.include_router(session_api.router)

    # TestClient buffers the response. A real socket lets us approve while the session SSE is still open.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, timeout_graceful_shutdown=2))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
                yield client, redis, executed
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def read_frames(response, cursor=None):
    name = None
    data = None
    for line in response.iter_lines():
        assert "fixture-token" not in line
        if line.startswith("event: "):
            name = line.removeprefix("event: ")
        elif line.startswith("id: ") and cursor is not None:
            cursor[:] = [line.removeprefix("id: ")]
        elif line.startswith("data: "):
            data = json.loads(line.removeprefix("data: "))
        elif line == ": heartbeat":
            yield "heartbeat", {}
        elif not line and name:
            yield name, data
            if name in {"done", "chat_error"}:
                return
            name = None
            data = None


def next_approval(frames):
    for name, data in frames:
        assert name not in {"done", "chat_error"}, data
        if name == "REQUIRE_USER_CONFIRM":
            return data
    pytest.fail("未收到待审核事件")


@pytest.mark.parametrize(("confirmed", "ai_error"), [(True, None), (False, None), (True, RuntimeError)])
def test_approval_continues_on_session_stream(chat_client, confirmed, ai_error):
    client, redis, executed = chat_client
    operation.approval_tool_call.side_effect = ai_error
    with start_session(client) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = read_frames(response)
        approval = next_approval(frames)
        operation.approval_tool_call.assert_awaited_once()
        assert approval["tool_calls"][0]["input"]["token"] == "[已脱敏]"
        assert executed == []
        redis.set.assert_not_awaited()
        assert send_message(client).status_code == 409

        approval_id = approval["approval_id"]
        assert confirm(client, approval_id, str(confirmed)).status_code == 422
        assert confirm(client, approval_id, confirmed, session_id="other").status_code == 409
        assert confirm(client, approval_id, confirmed, project_id="other").status_code == 409
        assert confirm(client, approval_id, confirmed).status_code == 202
        assert confirm(client, approval_id, confirmed).status_code == 409

        remaining = list(frames)
    result = next(data for name, data in remaining if name == "USER_CONFIRM_RESULT")
    assert result["approval_id"] == approval["approval_id"]
    assert result["reply_id"] == approval["reply_id"]
    assert result["confirm_results"] == [{"tool_call_id": "read-log-0", "confirmed": confirmed}]
    assert any(
        name == "TOOL_RESULT_END" and data["state"] == ("success" if confirmed else "denied")
        for name, data in remaining
    )
    final_text = "".join(data["delta"] for name, data in remaining if name == "TEXT_BLOCK_DELTA")
    assert final_text == "诊断已继续"
    assert remaining[-1] == ("done", {})
    assert executed == (["read-log"] if confirmed else [])
    redis.set.assert_awaited_once()


def test_two_approvals_use_distinct_decisions_on_one_stream(chat_client):
    client, _, executed = chat_client
    with start_session(client, "连续审批") as response:
        frames = read_frames(response)
        first = next_approval(frames)
        assert confirm(client, first["approval_id"], True).status_code == 202
        second = next_approval(frames)
        assert first["reply_id"] == second["reply_id"]
        assert first["approval_id"] != second["approval_id"]
        assert executed == ["read-log"]
        assert confirm(client, first["approval_id"], True).status_code == 409
        assert confirm(client, second["approval_id"], False).status_code == 202
        assert list(frames)[-1] == ("done", {})
        assert executed == ["read-log"]


def test_expired_approval_never_executes(chat_client, monkeypatch):
    client, redis, executed = chat_client
    monkeypatch.setattr(chat_service, "APPROVAL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(chat_service, "HEARTBEAT_SECONDS", 0.05)
    with start_session(client) as response:
        frames = read_frames(response)
        approval = next_approval(frames)
        remaining = list(frames)
    assert ("heartbeat", {}) in remaining
    assert remaining[-1][0] == "chat_error"
    assert "已超时" in remaining[-1][1]["message"]
    assert confirm(client, approval["approval_id"], True).status_code == 409
    assert executed == []
    saved = json.loads(redis.records["opsagent:session:project:session"])
    assert not saved.get("context")
    assert saved["chat_turns"][0]["events"][-1]["name"] == "chat_error"


def test_approval_can_resume_while_sse_is_disconnected(chat_client):
    client, redis, executed = chat_client
    cursor = []
    with start_session(client) as response:
        frames = read_frames(response, cursor)
        approval = next_approval(frames)
        frames.close()

    assert send_message(client).status_code == 409
    assert executed == []
    redis.set.assert_not_awaited()
    params = {"project_id": SESSION["project_id"]}
    assert client.get("/sessions", params=params).json()[0]["session_id"] == SESSION["session_id"]
    snapshot = client.get("/sessions/session", params=params).json()
    assert snapshot["active_turn_id"] == snapshot["turns"][0]["id"]
    assert snapshot["after"] == int(cursor[0])
    assert snapshot["turns"][0]["events"][-1]["data"]["approval_id"] == approval["approval_id"]
    assert confirm(client, approval["approval_id"], True).status_code == 202
    with client.stream(
        "GET", STREAM_URL,
        params={"project_id": SESSION["project_id"]},
        headers={"Last-Event-ID": cursor[0]},
    ) as response:
        assert response.status_code == 200
        remaining = list(read_frames(response))
    assert remaining[0][0] == "USER_CONFIRM_RESULT"
    assert remaining[-1] == ("done", {})
    assert executed == ["read-log"]
    redis.set.assert_awaited_once()


def test_session_stream_can_subscribe_before_post_and_receive_multiple_turns(chat_client):
    client, redis, executed = chat_client
    operation.approval_tool_call.return_value = True
    with client.stream("GET", STREAM_URL, params={"project_id": SESSION["project_id"]}) as response:
        assert response.status_code == 200
        lines = response.iter_lines()
        assert next(lines) == ": connected"
        for text in ["先检查 search", "继续检查日志"]:
            assert send_message(client, text).status_code == 202
            assert "event: done" in (line for line in lines)
    assert executed == ["read-log", "read-log"]
    assert redis.set.await_count == 2
    params = {"project_id": SESSION["project_id"]}
    summaries = client.get("/sessions", params=params).json()
    assert [(row["session_id"], row["title"]) for row in summaries] == [("session", "先检查 search")]
    snapshot = client.get("/sessions/session", params=params)
    assert snapshot.status_code == 200
    detail = snapshot.json()
    assert detail["active_turn_id"] is None
    assert [turn["question"] for turn in detail["turns"]] == ["先检查 search", "继续检查日志"]
    for turn in detail["turns"]:
        assert turn["events"][-1]["name"] == "done"
        assert any(event["name"] == "TOOL_RESULT_TEXT_DELTA" for event in turn["events"])
    assert "fixture-token" not in snapshot.text


def test_session_history_uses_chat_turns_and_scopes_to_project(chat_client):
    client, redis, _ = chat_client
    redis.records["opsagent:session:project:legacy"] = json.dumps({"context": [
        {"id": "question", "role": "user", "content": [{"type": "text", "text": "旧会话"}]},
    ]})
    redis.records["opsagent:session:project:stored"] = json.dumps({"chat_turns": [{
        "id": "turn", "question": "已保存会话", "created_at": "2026-12-08T01:00:00Z",
        "events": [{"id": "1", "name": "done", "data": {}}],
    }]})
    params = {"project_id": "project"}
    assert client.get("/sessions", params=params).json() == []
    redis.get.assert_not_awaited()
    assert asyncio.run(session_service.backfill_session_summaries()) == 1
    redis.get.reset_mock()
    assert [item["session_id"] for item in client.get("/sessions", params=params).json()] == ["stored"]
    redis.get.assert_not_awaited()
    assert client.get("/sessions/legacy", params=params).status_code == 404
    detail = client.get("/sessions/stored", params=params)
    assert detail.status_code == 200
    assert detail.json()["turns"][0]["events"] == [{"id": "1", "name": "done", "data": {}}]
    assert client.get("/sessions", params={"project_id": "other"}).json() == []
    assert client.get("/sessions/stored", params={"project_id": "other"}).status_code == 404
    redis.records.clear()
    detail = client.get("/sessions/stored", params=params).json()
    assert detail["title"] == "已保存会话"
    assert detail["turns"] == []


@pytest.mark.asyncio
async def test_chat_reserves_session_during_database_write_and_releases_it_on_failure(monkeypatch):
    monkeypatch.setattr(session_service, "_sessions", {})
    writing, release = asyncio.Event(), asyncio.Event()

    async def failed_upsert(*_args):
        writing.set()
        await release.wait()
        raise RuntimeError("database unavailable")

    run = AsyncMock()
    monkeypatch.setattr(session_repository, "upsert_session", failed_upsert)
    monkeypatch.setattr(chat_service, "_run", run)
    request = ChatRequest(**SESSION, input={"type": "message", "text": "排查 search 容器"})
    pending = asyncio.create_task(chat_service.submit_chat(request))
    await asyncio.wait_for(writing.wait(), timeout=1)
    try:
        with pytest.raises(ChatConflict):
            await chat_service.submit_chat(request)
        run.assert_not_called()
    finally:
        release.set()
        with pytest.raises(RuntimeError, match="database unavailable"):
            await pending

    assert session_service.get_live_session(("project", "session")) is None
    monkeypatch.setattr(session_repository, "upsert_session", AsyncMock())
    assert (await chat_service.submit_chat(request)).after == 0
    await session_service.get_live_session(("project", "session")).task
    run.assert_awaited_once()


def test_ai_approval_continues_without_a_confirmation_request(chat_client):
    client, redis, executed = chat_client
    operation.approval_tool_call.return_value = True
    with start_session(client) as response:
        frames = list(read_frames(response))
    assert all(name != "REQUIRE_USER_CONFIRM" for name, _ in frames)
    assert any(name == "TOOL_RESULT_END" and data["state"] == "success" for name, data in frames)
    assert frames[-1] == ("done", {})
    operation.approval_tool_call.assert_awaited_once()
    assert executed == ["read-log"]
    redis.set.assert_awaited_once()


def test_only_calls_not_approved_by_ai_are_sent_for_human_review(chat_client):
    client, _, executed = chat_client
    operation.approval_tool_call.side_effect = lambda toolcall: json.loads(toolcall)["arguments"]["service"] == "search"
    with start_session(client, "同批审批") as response:
        frames = read_frames(response)
        states = {}
        approvals = []
        for name, data in frames:
            if name == "REQUIRE_USER_CONFIRM":
                approvals.append([call["id"] for call in data["tool_calls"]])
                assert confirm(client, data["approval_id"], False).status_code == 202
            elif name == "TOOL_RESULT_END":
                states[data["tool_call_id"]] = data["state"]

    assert approvals == [["read-other-log"]]
    assert states == {"read-log-0": "success", "read-other-log": "denied"}
    assert operation.approval_tool_call.await_count == 2
    assert name == "done"
    assert executed == ["read-log"]


@pytest.mark.asyncio
async def test_approval_agent_awaits_reply_and_requires_an_explicit_allow(monkeypatch):
    monkeypatch.setenv("ZHIPU_API_KEY", "fixture")
    reply = AsyncMock(side_effect=[
        SimpleNamespace(get_text_content=lambda: " YES "),
        SimpleNamespace(get_text_content=lambda: "yes, but only under certain conditions"),
    ])
    monkeypatch.setattr(approval_agent, "Agent", lambda **_kwargs: SimpleNamespace(reply=reply))

    assert await approval_agent.approval_tool_call("fixture request")
    assert not await approval_agent.approval_tool_call("fixture request")
    assert reply.await_count == 2
