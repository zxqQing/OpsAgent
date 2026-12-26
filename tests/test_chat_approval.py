import asyncio
import json
import socket
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agentscope.agent import Agent
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.middleware import SteeringMiddleware
from agentscope.model import ChatResponse
from agentscope.tool import AskUser, FunctionTool, Toolkit
from fastapi import FastAPI
import httpx
import pytest
import uvicorn

from src.opsagent.agent.operation import agent as operation, approval_agent, chat as chat_service
from src.opsagent.api import chat as chat_api
from src.opsagent.api import session as session_api
from src.opsagent.bus.message_bus import MessageBus
from src.opsagent.repositories import session_repository
from src.opsagent.runtime import dispatcher
from src.opsagent.schemas.chat import ChatConflict, ChatRequest
from src.opsagent.schemas.session import ChatTurn, SessionRun, SessionSummary, Trigger
from src.opsagent.session import session_service
from src.opsagent.session.runtime_store import history_key


SESSION = {"project_id": "project", "session_id": "session"}
STREAM_URL = "/chat/sessions/session/stream"
ASK_QUESTIONS = [
    {
        "header": "范围", "question": "先检查哪一项？",
        "options": [{"label": "日志", "description": "找启动错误"}, {"label": "配置", "description": "检查环境"}],
    },
    {
        "header": "输出", "question": "需要哪些输出？", "multi_select": True,
        "options": [{"label": "摘要", "description": "简明结论"}, {"label": "详情", "description": "更多上下文"}],
    },
]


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
def redis_backend(monkeypatch):
    fakeredis = pytest.importorskip("fakeredis")
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        session_service, "get_redis_client", lambda: fakeredis.FakeAsyncRedis(server=server, decode_responses=True),
    )
    return fakeredis.FakeRedis(server=server, decode_responses=True)


@pytest.fixture
def chat_harness(monkeypatch, redis_backend):
    summaries = {}

    async def upsert(key, title, created_at, updated_at):
        summary = summaries.setdefault(key, SessionSummary(
            project_id=key[0], session_id=key[1], title=title, updated_at=created_at,
        ))
        summary.updated_at = max(summary.updated_at, updated_at)

    async def touch(key, updated_at):
        if key in summaries:
            summaries[key].updated_at = max(summaries[key].updated_at, updated_at)

    async def list_sessions(project_id):
        items = sorted(
            (summary for key, summary in summaries.items() if project_id is None or key[0] == project_id),
            key=lambda summary: (summary.updated_at, summary.session_id), reverse=True,
        )
        return items[:5] if project_id is None else items

    monkeypatch.setattr(session_repository, "upsert_session", upsert)
    monkeypatch.setattr(session_repository, "touch_session", touch)
    monkeypatch.setattr(session_repository, "list_sessions", list_sessions)
    monkeypatch.setattr(session_repository, "get_session_summary", AsyncMock(side_effect=summaries.get))
    monkeypatch.setattr(
        operation.project_repository, "get_by_id",
        AsyncMock(return_value=SimpleNamespace(id=SESSION["project_id"], profile=None)),
    )
    monkeypatch.setattr(operation, "global_memory", lambda: "")
    monkeypatch.setattr(operation, "load_memory_index", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(chat_service, "schedule_reflection", lambda *_args: None)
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
            call = ToolCallBlock(
                id=f"read-log-{len(results)}", name="ReadLog",
                input='{"service":"search","token":"fixture-token"}',
            )
            if question in {"询问用户", "询问并审批"}:
                if results:
                    ask_result = next(result for result in results if result.id == "ask-user")
                    assert ask_result.metadata["answers"][0]["other"] == "先核对依赖"
                    assert ask_result.metadata["answers"][1]["selected"] == ["摘要", "详情"]
                    return ChatResponse(content=[TextBlock(text="已根据答复继续诊断")], is_last=True)
                ask = ToolCallBlock(id="ask-user", name="AskUser", input=json.dumps({"questions": ASK_QUESTIONS}))
                return ChatResponse(content=[ask, call] if question == "询问并审批" else [ask], is_last=True)
            if len(results) >= (2 if question in {"连续审批", "同批审批"} else 1):
                return ChatResponse(content=[TextBlock(text="诊断已继续")], is_last=True)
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

    def build_agent(
        state, _profile, *, steering, inbox_bus=None, delegate_tool=None, delegate_inbox=None, memory_index="",
        global_memory_prompt="",
    ):
        middlewares = [SteeringMiddleware(steering)]
        if delegate_inbox is not None:
            middlewares.append(delegate_inbox)
        return Agent(
            name="Agent",
            system_prompt="Local diagnostic fixture.",
            state=state,
            model=FixtureModel(),
            toolkit=Toolkit(tools=[AskUser(), FunctionTool(read_log, name="ReadLog", description="Read a fixture log.")]),
            middlewares=middlewares,
        )

    monkeypatch.setattr(operation, "_build_agent", build_agent)
    monkeypatch.setattr(dispatcher, "SCAN_INTERVAL_SECONDS", 0.05)

    @contextmanager
    def serve():
        app = FastAPI(lifespan=dispatcher.chat_lifespan)
        app.include_router(chat_api.router)
        app.include_router(session_api.router)
        # A real socket lets the test approve while the SSE response is still open.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            config = uvicorn.Config(app, access_log=False, timeout_graceful_shutdown=2, loop="asyncio")
            server = uvicorn.Server(config)
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert server.started
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
                    yield client
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                assert not thread.is_alive()

    return serve, redis_backend, executed


@pytest.fixture
def chat_client(chat_harness):
    serve, redis, executed = chat_harness
    with serve() as client:
        yield client, redis, executed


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


@pytest.mark.parametrize("mixed", [False, True])
def test_ask_user_validates_answers_and_resumes_same_turn(chat_client, mixed):
    client, _, executed = chat_client
    with start_session(client, "询问并审批" if mixed else "询问用户") as response:
        frames = read_frames(response)
        waiting = next((data for name, data in frames if name == "REQUIRE_EXTERNAL_EXECUTION"), None)
        assert waiting is not None
        assert operation.approval_tool_call.await_count == 0
        assert [call["id"] for call in waiting["tool_calls"]] == ["ask-user"]
        detail = client.get("/sessions/session", params={"project_id": "project"}).json()
        assert detail["active_turn_id"] == detail["turns"][-1]["id"]
        assert detail["turns"][-1]["events"][-1]["name"] == "REQUIRE_EXTERNAL_EXECUTION"

        def submit(answers):
            return client.post("/chat/", json={**SESSION, "input": {
                "type": "external", "external_id": waiting["external_id"],
                "answers": [{"call_id": "ask-user", "answers": answers}],
            }})

        answers = [
            {"question": ASK_QUESTIONS[0]["question"], "other": "先核对依赖"},
            {"question": ASK_QUESTIONS[1]["question"], "selected": ["摘要", "详情"]},
        ]
        assert submit(answers[:1]).status_code == 409
        assert submit([answers[0], {**answers[1], "selected": ["无效项"]}]).status_code == 409
        assert submit(answers[::-1]).status_code == 202
        assert submit(answers).status_code == 409
        name, result = next(frames)
        assert name == "EXTERNAL_EXECUTION_RESULT"
        assert result["reply_id"] == waiting["reply_id"]
        if mixed:
            approval = next_approval(frames)
            assert confirm(client, approval["approval_id"], True).status_code == 202
        remaining = list(frames)
    assert remaining[-1] == ("done", {})
    assert executed == (["read-log"] if mixed else [])


def test_ask_user_timeout_finishes_turn(chat_client, monkeypatch):
    client, _, _ = chat_client
    monkeypatch.setattr(chat_service, "EXTERNAL_TIMEOUT_SECONDS", 0)
    with start_session(client, "询问用户") as response:
        frames = list(read_frames(response))
    assert any(name == "REQUIRE_EXTERNAL_EXECUTION" for name, _ in frames)
    assert frames[-1] == ("chat_error", {"message": "等待用户回答已超时，本轮诊断已结束。"})
    detail = client.get("/sessions/session", params={"project_id": "project"}).json()
    assert detail["active_turn_id"] is None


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
        assert redis.get(history_key(("project", "session"))) is None
        assert send_message(client).status_code == 409

        approval_id = approval["approval_id"]
        assert confirm(client, approval_id, str(confirmed)).status_code == 422
        assert confirm(client, approval_id, confirmed, session_id="other").status_code == 409
        assert confirm(client, approval_id, confirmed, project_id="other").status_code == 409
        assert confirm(client, approval_id, confirmed).status_code == 202
        assert confirm(client, approval_id, confirmed).status_code == 409

        remaining = list(frames)
    result = next(data for name, data in remaining if name == "USER_CONFIRM_RESULT")
    assert any(
        name == "CUSTOM" and data["name"] == "steering_open" and data["value"]["reply_id"] == approval["reply_id"]
        for name, data in remaining
    )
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
    saved = json.loads(redis.get(history_key(("project", "session"))))
    assert len(saved["chat_turns"]) == 1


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


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.asyncio
async def test_child_approval_received_and_submitted_on_parent_session(redis_backend, confirmed):
    store = session_service.get_session_store()
    parent_key = SESSION["project_id"], SESSION["session_id"]
    await store.enqueue_message(parent_key, "排查子任务")
    parent = await store.claim(parent_key)
    task_id = await store.enqueue_delegate(
        parent, reply_id="parent-reply", call_id="delegate-call", agent_name="Log-Check", task="检查日志",
    )
    parent_with_task = await store.get_run(parent_key)
    child_key = parent_key[0], parent_with_task.delegate_tasks[task_id].session_id
    child = await store.claim(child_key)

    parent_call = ToolCallBlock(id="parent-call", name="ReadLog", input="{}")
    child_call = ToolCallBlock(id="child-call", name="ReadLog", input="{}")
    await chat_service.park_approval(
        store, parent, {"reply_id": "parent-reply"}, operation.ApprovalRequest("parent-reply", [parent_call], [False]),
    )
    await chat_service.park_approval(
        store, child, {"reply_id": "child-reply"}, operation.ApprovalRequest("child-reply", [child_call], [False]),
    )
    parked_parent = await store.get_run(parent_key)
    parked_child = await store.get_run(child_key)
    approval_id = parked_child.approval.id
    events = await store.read_events(parent_key, 0, 100)
    assert [event.name for event in events] == ["REQUIRE_USER_CONFIRM", "REQUIRE_USER_CONFIRM"]
    assert events[-1].data["approval_id"] == approval_id
    assert events[-1].data["task_id"] == task_id

    app = FastAPI()
    app.include_router(chat_api.router)
    app.state.chat_bus = MessageBus(store)
    body = {**SESSION, "input": {"type": "approval", "approval_id": approval_id, "confirmed": confirmed}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(client.post("/chat/", json=body), client.post("/chat/", json=body))
    assert sorted(response.status_code for response in responses) == [202, 409]
    accepted = next(response for response in responses if response.status_code == 202)
    assert accepted.json() == {"after": int(events[-1].id)}

    updated_parent = await store.get_run(parent_key)
    assert updated_parent.phase == "waiting_approval"
    assert updated_parent.trigger == parked_parent.trigger
    assert updated_parent.approval == parked_parent.approval
    assert approval_id not in updated_parent.approval_routes
    assert updated_parent.delegate_tasks[task_id].status == "queued"

    confirmation, = await store.read_events(parent_key, accepted.json()["after"], 100)
    assert confirmation.name == "USER_CONFIRM_RESULT"
    assert confirmation.data == {
        "approval_id": approval_id,
        "reply_id": "child-reply",
        "confirm_results": [{"tool_call_id": "child-call", "confirmed": confirmed}],
        "task_id": task_id,
        "agent_name": "Log-Check",
    }
    assert await store.cursor(child_key) == 0
    assert await store.due_sessions() == [child_key]
    resumed = await store.claim(child_key)
    assert resumed.trigger.kind == "resume"
    assert resumed.trigger.confirmed is confirmed
    assert resumed.agent_state == parked_child.agent_state


@pytest.mark.parametrize("finish_timing", [
    "before_park", "after_park", "approval_timeout", "ask_before_final", "init_failure",
])
@pytest.mark.asyncio
async def test_parent_resumes_same_turn_with_child_result(monkeypatch, redis_backend, finish_timing):
    store = session_service.get_session_store()
    bus = MessageBus(store)
    parent_key = SESSION["project_id"], SESSION["session_id"]
    await store.enqueue_message(parent_key, "父任务")
    parent = await store.claim(parent_key)
    task_id = await bus.submit_delegate(
        parent, reply_id="parent-reply", call_id="delegate-call", agent_name="Log-Check", task="子任务",
    )
    parent_with_task = await store.get_run(parent_key)
    child_key = parent_key[0], parent_with_task.delegate_tasks[task_id].session_id
    child = await store.claim(child_key)
    parent_hints = []

    class FixtureModel:
        model = "delegate-completion-fixture"
        context_size = 32768
        formatter = SimpleNamespace(supported_input_media_types={"text"})

        async def count_tokens(self, messages, tools=None, **_kwargs):
            return 100

        async def __call__(self, messages, **_kwargs):
            question = next(msg.get_text_content() for msg in messages if msg.role == "user")
            if question == "子任务":
                return ChatResponse(content=[TextBlock(text="子任务完成")], is_last=True)
            hints = [
                block.hint for msg in messages for block in msg.get_content_blocks("hint")
                if block.source == "delegate_result"
            ]
            parent_hints.append(hints)
            if not hints and finish_timing == "before_park":
                await chat_service.run_session(store, child, bus=bus)
            if hints and finish_timing == "ask_before_final" and not any(
                result.id == "follow-up" for msg in messages for result in msg.get_content_blocks("tool_result")
            ):
                return ChatResponse(content=[
                    TextBlock(text="询问前的候选结论"),
                    ToolCallBlock(
                        id="follow-up", name="AskUser",
                        input=json.dumps({"questions": ASK_QUESTIONS[:1]}),
                    ),
                ], is_last=True)
            text = "已综合子任务结果" if hints else "先等待子任务"
            return ChatResponse(content=[TextBlock(text=text)], is_last=True)

    monkeypatch.setenv("ZHIPU_API_KEY", "fixture")
    monkeypatch.setattr(operation, "OpenAIChatModel", lambda **kwargs: FixtureModel())
    monkeypatch.setattr(operation.project_repository, "get_by_id", AsyncMock(
        return_value=SimpleNamespace(id=SESSION["project_id"], environment_type="LOCAL", profile=None),
    ))
    monkeypatch.setattr(operation, "get_global_memory", lambda: "")
    monkeypatch.setattr(operation, "load_memory_index", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(chat_service, "schedule_reflection", lambda *_args: None)
    monkeypatch.setattr(session_repository, "upsert_session", AsyncMock())
    monkeypatch.setattr(session_repository, "touch_session", AsyncMock())

    await chat_service.run_session(store, parent_with_task, bus=bus)
    saved_parent = await store.get_run(parent_key)
    assert saved_parent.phase == ("queued" if finish_timing == "before_park" else "waiting_tasks")
    events = await store.read_events(parent_key, 0, 100)
    assert {"TEXT_BLOCK_DELTA", "REPLY_END", "done"}.isdisjoint(event.name for event in events)

    expected_error = None
    if finish_timing == "approval_timeout":
        monkeypatch.setattr(chat_service, "APPROVAL_TIMEOUT_SECONDS", 0)
        call = ToolCallBlock(id="child-call", name="ReadLog", input="{}")
        await chat_service.park_approval(
            store, child, {}, operation.ApprovalRequest("child-reply", [call], [False]),
        )
        await chat_service.run_session(store, await store.claim(child_key), bus=bus)
        expected_error = "工具审批已超时"
    elif finish_timing == "init_failure":
        with monkeypatch.context() as scoped:
            scoped.setattr(operation.project_repository, "get_by_id", AsyncMock(
                side_effect=RuntimeError("fixture-private-error"),
            ))
            await chat_service.run_session(store, child, bus=bus)
        expected_error = "子任务初始化失败（RuntimeError）"
    elif finish_timing in {"after_park", "ask_before_final"}:
        await chat_service.run_session(store, child, bus=bus)

    resumed = await store.claim(parent_key)
    assert resumed.trigger.kind == "tasks"
    assert resumed.turn.id == parent.turn.id
    task = resumed.delegate_tasks[task_id]
    expected_result = expected_error or "子任务完成"
    assert task.status == ("failed" if expected_error else "completed")
    assert expected_result in (task.error or task.result or "")
    assert not resumed.approval_routes
    await chat_service.run_session(store, resumed, bus=bus)

    if finish_timing == "ask_before_final":
        waiting = await store.get_run(parent_key)
        assert waiting.phase == "waiting_external"
        events = await store.read_events(parent_key, 0, 100)
        assert events[-1].name == "REQUIRE_EXTERNAL_EXECUTION"
        assert not any(event.name == "TEXT_BLOCK_DELTA" for event in events)
        await bus.submit(ChatRequest.model_validate({
            **SESSION,
            "input": {
                "type": "external",
                "external_id": waiting.external.id,
                "answers": [{"call_id": "follow-up", "answers": [{
                    "question": ASK_QUESTIONS[0]["question"], "selected": ["日志"],
                }]}],
            },
        }))
        await chat_service.run_session(store, await store.claim(parent_key), bus=bus)

    assert parent_hints[0] == [] and len(parent_hints) == (3 if finish_timing == "ask_before_final" else 2)
    hint, = parent_hints[-1]
    assert expected_result in hint
    assert "fixture-private-error" not in hint
    events = await store.read_events(parent_key, 0, 100)
    assert [event.data["delta"] for event in events if event.name == "TEXT_BLOCK_DELTA"] == ["已综合子任务结果"]
    assert [event.name for event in events if event.name in {"REPLY_END", "done"}] == ["REPLY_END", "done"]
    assert await store.get_run(parent_key) is None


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
    saved = json.loads(redis.get(history_key(("project", "session"))))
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
    assert redis.get(history_key(("project", "session"))) is None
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


def test_dispatcher_recovers_queued_input_and_approval_after_restart(chat_harness):
    serve, redis, executed = chat_harness
    key = SESSION["project_id"], SESSION["session_id"]

    async def accept_without_dispatcher():
        return await session_service.get_session_store().enqueue_message(key, "重启后继续诊断")

    after = asyncio.run(accept_without_dispatcher())
    cursor = []
    params = {"project_id": SESSION["project_id"], "after": after}
    with serve() as client, client.stream("GET", STREAM_URL, params=params) as response:
        approval = next_approval(read_frames(response, cursor))
        assert executed == []
    assert redis.get(history_key(key)) is None

    with serve() as client:
        detail = client.get("/sessions/session", params=params).json()
        assert detail["active_turn_id"] == detail["turns"][0]["id"]
        assert detail["after"] == int(cursor[0])
        accepted = confirm(client, approval["approval_id"], True)
        assert accepted.status_code == 202
        assert accepted.json()["after"] == int(cursor[0])
        assert confirm(client, approval["approval_id"], True).status_code == 409
        with client.stream("GET", STREAM_URL, params=params, headers={"Last-Event-ID": cursor[0]}) as response:
            remaining = list(read_frames(response, cursor))
        assert remaining[0][0] == "USER_CONFIRM_RESULT"
        assert remaining[-1] == ("done", {})
        assert executed == ["read-log"]
    assert json.loads(redis.get(history_key(key)))["chat_turns"][0]["events"][-1]["id"] == cursor[0]


@pytest.mark.asyncio
async def test_steering_http_input_reaches_next_model_call(monkeypatch):
    app = FastAPI()
    app.include_router(chat_api.router)
    store = AsyncMock()
    store.redis = None
    store.finish.return_value = datetime.now(timezone.utc)
    store.park_for_tasks.return_value = False
    model_hints = []
    text = "优先检查配置加载失败"
    payload = {**SESSION, "reply_id": "", "text": text}
    steering_id = None

    class SteeringFixtureModel:
        model = "steering-fixture"
        context_size = 32768
        formatter = SimpleNamespace(supported_input_media_types={"text"})

        async def count_tokens(self, messages, tools=None, **_kwargs):
            return 100

        async def __call__(self, messages, **_kwargs):
            nonlocal steering_id
            model_hints.append([
                block for message in messages for block in message.get_content_blocks("hint")
                if block.source == "steering"
            ])
            if len(model_hints) == 1:
                payload["reply_id"] = next(
                    call.args[2]["reply_id"]
                    for call in store.append_event.await_args_list if call.args[1] == "REPLY_START"
                )
                for change in ({"project_id": "other"}, {"reply_id": "old"}):
                    conflict = await client.post("/chat/steer", json={**payload, **change})
                    assert conflict.status_code == 409
                invalid = await client.post("/chat/steer", json={**payload, "text": " "})
                assert invalid.status_code == 422
                accepted = await client.post("/chat/steer", json=payload)
                assert accepted.status_code == 202
                steering_id = accepted.json()["steering_id"]
            return ChatResponse(content=[TextBlock(text="诊断回复")], is_last=True)

    monkeypatch.setenv("ZHIPU_API_KEY", "fixture")
    monkeypatch.setattr(operation, "OpenAIChatModel", lambda **kwargs: SteeringFixtureModel())
    monkeypatch.setattr(
        operation.project_repository, "get_by_id",
        AsyncMock(return_value=SimpleNamespace(id=SESSION["project_id"], environment_type="LOCAL", profile=None)),
    )
    monkeypatch.setattr(operation, "global_memory", lambda: "")
    monkeypatch.setattr(operation, "load_memory_index", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(chat_service, "schedule_reflection", lambda *_args: None)
    monkeypatch.setattr(session_repository, "upsert_session", AsyncMock())
    monkeypatch.setattr(session_repository, "touch_session", AsyncMock())
    monkeypatch.setattr(session_service, "load_session_state", AsyncMock(return_value=None))
    run = SessionRun(
        trigger=Trigger(id="trigger", kind="message", turn_id="turn", **SESSION),
        turn=ChatTurn(id="turn", question="排查启动失败", created_at=datetime.now(timezone.utc)),
        after=0,
        phase="running",
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        await chat_service.run_session(store, run)
        assert (await client.post("/chat/steer", json=payload)).status_code == 409

    assert len(model_hints) == 2 and not model_hints[0]
    hint, = model_hints[1]
    assert hint.id == f"{steering_id}:0"
    assert hint.hint[0].text == text
    injected, = [
        data for _, name, data in (call.args for call in store.append_event.await_args_list)
        if name == "HINT_BLOCK" and data["source"] == "steering"
    ]
    assert (injected["reply_id"], injected["block_id"]) == (payload["reply_id"], hint.id)
    assert store.finish.await_args.args[-1] is None


@pytest.mark.asyncio
async def test_dispatcher_archives_abandoned_claim_without_reexecuting(monkeypatch, redis_backend):
    key = "project", "session"
    store = session_service.get_session_store()
    await store.enqueue_message(key, "执行期间进程退出")
    assert await store.claim(key) is not None
    run_session = AsyncMock()
    monkeypatch.setattr(dispatcher, "run_session", run_session)
    monkeypatch.setattr(session_repository, "touch_session", AsyncMock())

    async with dispatcher.Dispatcher(MessageBus(store)):
        events = await store.read_events(key, 0, 1000)
        assert [event.name for event in events] == ["chat_error"]
        assert "中断" in events[0].data["message"]
        assert await store.get_run(key) is None
    run_session.assert_not_called()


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
    redis.set("opsagent:session:project:legacy", json.dumps({"context": [
        {"id": "question", "role": "user", "content": [{"type": "text", "text": "旧会话"}]},
    ]}))
    redis.set("opsagent:session:project:stored", json.dumps({"chat_turns": [{
        "id": "turn", "question": "已保存会话", "created_at": "2026-12-08T01:00:00Z",
        "events": [{"id": "1", "name": "done", "data": {}}],
    }]}))
    params = {"project_id": "project"}
    assert client.get("/sessions", params=params).json() == []
    assert asyncio.run(session_service.backfill_session_summaries()) == 1
    assert [item["session_id"] for item in client.get("/sessions", params=params).json()] == ["stored"]
    assert client.get("/sessions/legacy", params=params).status_code == 404
    detail = client.get("/sessions/stored", params=params)
    assert detail.status_code == 200
    assert detail.json()["turns"][0]["events"] == [{"id": "1", "name": "done", "data": {}}]
    assert client.get("/sessions", params={"project_id": "other"}).json() == []
    assert client.get("/sessions/stored", params={"project_id": "other"}).status_code == 404
    redis.delete("opsagent:session:project:stored")
    detail = client.get("/sessions/stored", params=params).json()
    assert detail["title"] == "已保存会话"
    assert detail["turns"] == []


def test_recent_sessions_include_distinct_projects_with_the_same_session_id(chat_client):
    client, redis, _ = chat_client
    for project, hour in [("project", 1), ("other", 2)]:
        redis.set(history_key((project, "shared")), json.dumps({"chat_turns": [{
            "id": "turn", "question": project, "created_at": f"2026-12-08T0{hour}:00:00Z", "events": [],
        }]}))
    assert asyncio.run(session_service.backfill_session_summaries()) == 2

    recent = client.get("/sessions")
    assert recent.status_code == 200
    assert [(item["project_id"], item["session_id"]) for item in recent.json()] == [
        ("other", "shared"), ("project", "shared"),
    ]
    scoped = client.get("/sessions", params={"project_id": "project"}).json()
    assert [(item["project_id"], item["session_id"]) for item in scoped] == [("project", "shared")]


@pytest.mark.asyncio
async def test_chat_reserves_session_during_database_write_and_releases_it_on_failure(monkeypatch, redis_backend):
    writing, release = asyncio.Event(), asyncio.Event()

    async def failed_upsert(*_args):
        writing.set()
        await release.wait()
        raise RuntimeError("database unavailable")

    load_agent = AsyncMock()
    monkeypatch.setattr(session_repository, "upsert_session", failed_upsert)
    monkeypatch.setattr(session_repository, "touch_session", AsyncMock())
    monkeypatch.setattr(chat_service, "load_agent", load_agent)
    request = ChatRequest(**SESSION, input={"type": "message", "text": "排查 search 容器"})
    key = request.project_id, request.session_id
    store = session_service.get_session_store()
    bus = MessageBus(store)
    async with dispatcher.Dispatcher(bus):
        assert (await bus.submit(request)).after == 0
        await asyncio.wait_for(writing.wait(), timeout=1)
        with pytest.raises(ChatConflict):
            await bus.submit(request)
        release.set()
        events = await store.read_events(key, 0, 1000)
        assert [event.name for event in events] == ["chat_error"]
        assert await store.get_run(key) is None
    load_agent.assert_not_called()
    assert (await bus.submit(request)).after == 1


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
        SimpleNamespace(structured_output={"decision": "allow", "risk": "low", "rule": "fixture", "reason": "read only"}),
        SimpleNamespace(structured_output={"decision": "ask", "risk": "medium", "rule": "fixture", "reason": "needs approval"}),
    ])
    monkeypatch.setattr(approval_agent, "Agent", lambda **_kwargs: SimpleNamespace(reply=reply))

    assert await approval_agent.approval_tool_call("fixture request")
    assert not await approval_agent.approval_tool_call("fixture request")
    assert reply.await_count == 2
