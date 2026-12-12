from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from croniter import croniter

from src.opsagent.repositories import schedule_fire_repository, schedule_repository
from src.opsagent.schemas.schedule import CreateScheduleRequest, Schedule, ScheduleRunPage, ScheduleRunResult
from src.opsagent.tools.redaction import redact


async def list_schedule_runs(
    project_id: str, schedule_id: str, *, limit: int, before: datetime | None = None,
) -> ScheduleRunPage | None:
    fires = await schedule_fire_repository.list_runs(project_id, schedule_id, limit=limit + 1, before=before)
    if fires is None:
        return None
    runs = [
        ScheduleRunResult(
            run_id=fire.id,
            status=fire.status,
            scheduled_at=fire.scheduled_at.replace(tzinfo=timezone.utc),
            finished_at=fire.finished_at.replace(tzinfo=timezone.utc) if fire.finished_at else None,
            result=redact(fire.result),
        )
        for fire in fires[:limit]
    ]
    return ScheduleRunPage(runs=runs, next_before=runs[-1].scheduled_at if len(fires) > limit else None)


async def create_schedule_task(request: CreateScheduleRequest) -> Schedule:
    """创建巡检计划：按 cron 与时区计算首次触发时间，组装后交 repository 落库。"""
    # 以计划时区的当前时间为基准计算下次触发时间，避免服务器本地时区干扰
    next_fire_at = (
        croniter(request.cron_expr, datetime.now(ZoneInfo(request.timezone_name)))
        .get_next(datetime)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )
    # 时间字段统一存 UTC naive，与 MySQL DATETIME 不存时区信息的约定一致
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    schedule = Schedule(
        id=str(uuid4()),
        project_id=request.project_id,
        name=request.name,
        enabled=int(request.enabled),
        cron_expr=request.cron_expr,
        timezone_name=request.timezone_name,
        task=request.task,
        next_fire_at=next_fire_at,
        created_at=now,
        updated_at=now,
    )
    return await schedule_repository.create(schedule)
