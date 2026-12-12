import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from src.opsagent.api.schedule import router
from src.opsagent.repositories import schedule_fire_repository, schedule_repository
from src.opsagent.schedule import inspection
from src.opsagent.schemas.session import ChatTurn, ScheduledInspection, SessionRun, Trigger


@pytest.fixture
def schedule_database(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    monkeypatch.setattr(schedule_fire_repository, "get_engine", lambda: engine)
    monkeypatch.setattr(schedule_repository, "get_engine", lambda: engine)
    monkeypatch.setattr(inspection, "get_engine", lambda: engine)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TABLE schedule (
                    id TEXT PRIMARY KEY, project_id TEXT, name TEXT, enabled INTEGER,
                    cron_expr TEXT, timezone_name TEXT, task TEXT, alert_state JSON,
                    next_fire_at DATETIME, created_at DATETIME, updated_at DATETIME
                )
            """)
            connection.exec_driver_sql("""
                CREATE TABLE schedule_fire (
                    id TEXT PRIMARY KEY, schedule_id TEXT, scheduled_at DATETIME, status TEXT,
                    active_slot INTEGER, session_id TEXT, turn_id TEXT, task_snapshot TEXT,
                    result JSON, delivery_attempts INTEGER, next_delivery_at DATETIME,
                    last_delivery_error TEXT, enqueued_at DATETIME, finished_at DATETIME,
                    created_at DATETIME
                )
            """)
            connection.exec_driver_sql("""
                INSERT INTO schedule (
                    id, project_id, name, enabled, cron_expr, timezone_name, task,
                    next_fire_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                ("task", "project", "例行巡检", 1, "0 9 * * *", "Asia/Shanghai", "查看状态",
                 "2026-12-13 01:00:00.000000", "2026-12-11 01:00:00.000000"),
                ("empty", "project", "暂停巡检", 0, "0 9 * * *", "Asia/Shanghai", "查看日志",
                 "2026-12-12 01:00:00.000000", "2026-12-10 01:00:00.000000"),
                ("other", "other-project", "另一项目", 1, "0 8 * * *", "UTC", "查看状态",
                 "2026-12-13 08:00:00.000000", "2026-12-12 01:00:00.000000"),
            ])
            connection.exec_driver_sql("""
                INSERT INTO schedule_fire (id, schedule_id, scheduled_at, status, session_id, turn_id, result)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, [
                ("new", "task", "2026-12-12 01:00:00.000000", "enqueued", "session", "turn", None),
                ("old", "task", "2026-12-11 01:00:00.000000", "completed", None, None,
                 json.dumps({"outcome": "normal", "summary": "巡检正常", "evidence": ["token=fixture-secret"]})),
                ("hidden", "other", "2026-12-12 02:00:00.000000", "completed", None, None, None),
            ])
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            yield client
    finally:
        engine.dispose()


def test_schedule_list_reads_existing_and_new_schedules(schedule_database):
    client = schedule_database
    response = client.get("/schedules")
    assert response.status_code == 200
    schedules = response.json()
    assert [row["schedule_id"] for row in schedules] == ["other", "task", "empty"]
    assert schedules[1] == {
        "schedule_id": "task", "project_id": "project", "name": "例行巡检",
        "enabled": True, "cron_expr": "0 9 * * *", "timezone_name": "Asia/Shanghai",
        "task": "查看状态", "next_fire_at": "2026-12-13T01:00:00Z",
    }
    assert schedules[2]["enabled"] is False

    request = {
        "project_id": "project", "name": "新建巡检", "enabled": True,
        "cron_expr": "0 10 * * *", "timezone_name": "Asia/Shanghai", "task": "查看日志",
    }
    created = client.post("/schedules", json=request)
    assert created.status_code == 201
    assert {**request, **created.json()} in client.get("/schedules").json()


def test_schedule_runs_scope_cursor_and_redaction(schedule_database):
    client = schedule_database
    url = "/schedules/task/runs"
    assert client.get(url, params={"project_id": "other-project"}).status_code == 404
    assert client.get("/schedules/empty/runs", params={"project_id": "project"}).json() == {
        "runs": [], "next_before": None,
    }
    first = client.get(url, params={"project_id": "project", "limit": 1})
    assert first.status_code == 200
    assert first.json() == {
        "runs": [{
            "run_id": "new", "status": "enqueued", "scheduled_at": "2026-12-12T01:00:00Z",
            "finished_at": None, "result": None,
        }],
        "next_before": "2026-12-12T01:00:00Z",
    }
    second = client.get(url, params={"project_id": "project", "limit": 1, "before": "2026-12-12T09:00:00+08:00"})
    assert second.status_code == 200
    assert second.json()["next_before"] is None
    assert [run["run_id"] for run in second.json()["runs"]] == ["old"]
    assert second.json()["runs"][0]["result"]["evidence"] == ["[已脱敏]"]


def test_scheduled_worker_writes_result_for_trigger_project(schedule_database, monkeypatch):
    project = SimpleNamespace(
        name="项目", environment_type="LOCAL", project_path="/example", connection_config=None,
        profile={
            "collected_on": "2026-12-12",
            "server": {"hostname": "test", "os": "Windows", "environment_type": "LOCAL"},
        },
    )
    get_project = AsyncMock(return_value=project)
    agent = SimpleNamespace(reply=AsyncMock(return_value=SimpleNamespace(structured_output={
        "task": "例行巡检", "outcome": "normal", "summary": "可用性正常", "evidence": ["服务已响应"],
    })))
    finish = AsyncMock()
    monkeypatch.setattr(inspection.project_repository, "get_by_id", get_project)
    monkeypatch.setattr(inspection, "load_scheduled_agent", AsyncMock(return_value=agent))
    monkeypatch.setattr(inspection, "finish_turn", finish)
    run = SessionRun(
        trigger=Trigger(id="trigger", kind="message", project_id="project", session_id="session", turn_id="turn"),
        turn=ChatTurn(id="turn", question="定时巡检", created_at=datetime(2026, 12, 12, tzinfo=timezone.utc)),
        after=0,
        scheduled=ScheduledInspection(fire_id="new", task_snapshot="例行巡检"),
        phase="running",
    )
    store = SimpleNamespace()
    asyncio.run(inspection.run_scheduled_session(store, run))
    get_project.assert_awaited_once_with("project")
    finish.assert_awaited_once_with(store, run, error=None)
    result = schedule_database.get("/schedules/task/runs", params={"project_id": "project"}).json()["runs"][0]
    assert result["status"] == "completed"
    assert result["finished_at"].endswith("Z")
    assert result["result"]["summary"] == "可用性正常"
