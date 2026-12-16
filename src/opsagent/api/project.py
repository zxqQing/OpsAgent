
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import ValidationError

from src.opsagent.project import project_service
from src.opsagent.repositories import project_repository
from src.opsagent.schemas.project import CreateProjectRequest, ProjectDetail, ProjectSummary

router = APIRouter()


@router.get("/projects")
async def list_projects() -> list[ProjectSummary]:
    return await project_service.list_projects()


@router.get("/projects/{project_id}")
async def get_project(project_id: str) -> ProjectDetail:
    try:
        project = await project_repository.get_detail(project_id)
    except ValidationError:
        raise HTTPException(status_code=409, detail="档案格式与当前版本不匹配，请重新创建项目。") from None
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


@router.post("/projects")
async def create_project(request: CreateProjectRequest, background_tasks: BackgroundTasks):
    result = await project_service.create_project(request)
    background_tasks.add_task(
        project_service.discover_project, result["project_id"], result["discovery_id"], request.connection,
    )
    return result
