
from fastapi import APIRouter, BackgroundTasks

from src.opsagent.project import project_service
from src.opsagent.schemas.project import CreateProjectRequest

router = APIRouter()


@router.post("/projects")
async def create_project(request: CreateProjectRequest, background_tasks: BackgroundTasks):
    result = await project_service.create_project(request)
    background_tasks.add_task(
        project_service.discover_project, result["project_id"], result["discovery_id"], request.connection,
    )
    return result
