import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.opsagent.api.project import router
from src.opsagent.graphs.exploration import node
from src.opsagent.repositories import project_repository
from src.opsagent.schemas.project import Project


@pytest.mark.parametrize("local_state", ["configured", "absent", "unreadable", "supplemented"])
def test_create_project_stores_git_and_scans_only_local_source(monkeypatch, tmp_path, local_state):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(project_repository, "get_engine", lambda: engine)
    Project.__table__.create(engine)
    app = FastAPI()
    app.include_router(router)
    prepared = []
    scanned = []

    async def observe_runtime(_state, _runtime):
        return {"host_info": [{"hostname": "demo", "os": "Linux"}]}

    async def prepare_source(config):
        prepared.append(config.kind)
        if local_state == "unreadable":
            raise node.SourcePreparationError("本地源码目录不可用。")
        return tmp_path, None, None

    async def run_agent(state, _factory, *, agent_name, **kwargs):
        round_no = state["discovery_round"]
        history = {f"{agent_name}_history": [{"task_id": f"{agent_name}-{round_no}", "round": round_no, "events": []}]}
        if agent_name == "source":
            scanned.append(round_no)
            if local_state == "supplemented" and round_no == 1:
                return history, {"service_modules": [], "service_sources": [], "errors": []}, None
            return history, {
                "service_modules": [{
                    "service_name": "orders", "module_path": "app", "source_path": "app",
                    "build_file": "app/local.toml",
                }],
                "service_sources": [], "errors": [],
            }, None
        if agent_name == "reviewer":
            return history, {"supplement": kwargs["eligible"]}, None
        return history, {}, None

    monkeypatch.setattr(node, "_observe_runtime", observe_runtime)
    monkeypatch.setattr(node, "prepare_source", prepare_source)
    monkeypatch.setattr(node, "_run_agent_task", run_agent)

    try:
        with TestClient(app) as client:
            git = {"git_url": "https://github.com/example/orders", "git_token": "test-github-token"}
            source_config = {"git": git}
            if local_state != "absent":
                source_config["local"] = {"local_path": str(tmp_path)}
            request = {
                "name": "订单服务", "environment_type": "LOCAL", "project_path": str(tmp_path),
                "source_config": source_config,
            }
            legacy = {**request, "source_config": {"kind": "local", "local_path": str(tmp_path)}}
            assert client.post("/projects", json=legacy).status_code == 422
            response = client.post("/projects", json=request)
            assert response.status_code == 200
            assert response.json()["status"] == "PENDING"
            project_id = response.json()["project_id"]
            with Session(engine) as session:
                assert session.get(Project, project_id).source_config["git"] == git

            response = client.get(f"/projects/{project_id}")
            assert response.status_code == 200
            assert "test-github-token" not in response.text
            body = response.json()
            assert body["status"] == ("PARTIAL" if local_state == "unreadable" else "COMPLETED")
            assert client.get("/projects").json()[0]["status"] == body["status"]
            assert prepared == ([] if local_state == "absent" else ["local"])
            assert scanned == {"configured": [1], "supplemented": [1, 2], "absent": [], "unreadable": []}[local_state]
            assert body["profile"]["schema_version"] == "2"
            assert "sources" not in body["profile"]
            profile_source = body["profile"].get("source")
            assert (profile_source is None) == (local_state == "absent")
            if local_state in {"configured", "supplemented"}:
                assert profile_source["kind"] == "local"
                assert profile_source["service_modules"][0]["build_file"] == "app/local.toml"
            elif local_state == "unreadable":
                assert any(issue["target_id"] == "local" for issue in body["profile"]["issues"])
    finally:
        engine.dispose()


@pytest.mark.parametrize("version", ["2", "3"])
def test_archive_reads_saved_profiles_without_rewriting_them(monkeypatch, version):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(project_repository, "get_engine", lambda: engine)
    Project.__table__.create(engine)
    app = FastAPI()
    app.include_router(router)
    source = {"kind": "local", "location": "/opt/orders"}
    service_source = {"modules": {"orders": "app.py:1"}}
    profile = {
        "schema_version": version, "collected_on": "2026-12-15",
        "server": {"hostname": "demo", "os": "Linux", "environment_type": "LOCAL"},
    }
    if version == "2":
        profile.update(source=source, services={"orders": {"source": service_source}})
    else:
        profile.update(
            sources={"local": {**source, "status": "COMPLETED"}},
            services={"orders": {"sources": {"local": service_source}}},
        )
    try:
        with Session(engine) as session, session.begin():
            session.add(Project(id="archive", name="订单服务", environment_type="LOCAL", status="COMPLETED", profile=profile))
        with TestClient(app) as client:
            response = client.get("/projects/archive")
            assert response.status_code == 200
            archived = response.json()["profile"]
            assert archived["schema_version"] == version
            if version == "2":
                assert archived["source"]["location"] == source["location"]
                assert archived["services"]["orders"]["source"]["modules"] == service_source["modules"]
            else:
                assert archived["sources"]["local"]["status"] == "COMPLETED"
                assert archived["services"]["orders"]["sources"]["local"]["modules"] == service_source["modules"]
        with Session(engine) as session:
            assert session.get(Project, "archive").profile == profile
    finally:
        engine.dispose()
