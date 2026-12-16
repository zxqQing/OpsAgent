from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.opsagent.api.project import router
from src.opsagent.repositories import project_repository
from src.opsagent.schemas.project import Project


def test_project_list_is_sorted_and_exposes_only_summary_fields(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    monkeypatch.setattr(project_repository, "get_engine", lambda: engine)
    Project.__table__.create(engine)
    app = FastAPI()
    app.include_router(router)

    try:
        with TestClient(app) as client:
            empty = client.get("/projects")
            assert empty.status_code == 200
            assert empty.json() == []

            with Session(engine) as session, session.begin():
                for project_id, name, day in [
                    ("c", "项目 C", 2),
                    ("b", "项目 B", 1),
                    ("a", "项目 A", 2),
                ]:
                    session.add(Project(
                        id=project_id,
                        name=name,
                        environment_type="SSH",
                        created_at=datetime(2026, 1, day),
                        connection_config={"host": "internal.example"},
                        source_config={"git": {"git_token": "test-token"}},
                    ))

            response = client.get("/projects")
            assert response.status_code == 200
            assert response.json() == [
                {"project_id": "a", "name": "项目 A", "environment_type": "SSH", "status": "PENDING"},
                {"project_id": "c", "name": "项目 C", "environment_type": "SSH", "status": "PENDING"},
                {"project_id": "b", "name": "项目 B", "environment_type": "SSH", "status": "PENDING"},
            ]
    finally:
        engine.dispose()
