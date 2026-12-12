from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, status
from pydantic import AwareDatetime, BaseModel

from src.opsagent.repositories import schedule_repository
from src.opsagent.schedule.schedule_service import create_schedule_task, list_schedule_runs
from src.opsagent.schemas.schedule import CreateScheduleRequest, ScheduleRunPage, ScheduleSummary


router = APIRouter()


class ScheduleCreated(BaseModel):
    schedule_id: str
    next_fire_at: datetime


@router.get("/schedules")
async def get_schedules() -> list[ScheduleSummary]:
    return await schedule_repository.list_schedules()


@router.get("/schedules/{schedule_id}/runs")
async def get_schedule_runs(
    schedule_id: Annotated[str, Path(min_length=1, max_length=36)],
    project_id: Annotated[str, Query(min_length=1, max_length=36)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: AwareDatetime | None = None,
) -> ScheduleRunPage:
    page = await list_schedule_runs(project_id, schedule_id, limit=limit, before=before)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该项目下没有找到此任务。")
    return page


@router.post("/schedules", status_code=status.HTTP_201_CREATED)
async def create_schedule(request: CreateScheduleRequest) -> ScheduleCreated:
    schedule = await create_schedule_task(request)
    return ScheduleCreated(
        schedule_id=schedule.id,
        next_fire_at=schedule.next_fire_at.replace(tzinfo=timezone.utc),
    )
