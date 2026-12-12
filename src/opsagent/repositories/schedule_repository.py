import asyncio
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.schedule import Schedule, ScheduleFire, ScheduleSummary


async def list_schedules() -> list[ScheduleSummary]:
    def load_schedules() -> list[ScheduleSummary]:
        with Session(get_engine()) as session:
            rows = session.execute(
                select(
                    Schedule.id, Schedule.project_id, Schedule.name, Schedule.enabled,
                    Schedule.cron_expr, Schedule.timezone_name, Schedule.task, Schedule.next_fire_at,
                ).order_by(Schedule.created_at.desc(), Schedule.id)
            )
            return [
                ScheduleSummary(
                    schedule_id=row.id,
                    project_id=row.project_id,
                    name=row.name,
                    enabled=bool(row.enabled),
                    cron_expr=row.cron_expr,
                    timezone_name=row.timezone_name,
                    task=row.task,
                    next_fire_at=row.next_fire_at.replace(tzinfo=timezone.utc),
                )
                for row in rows
            ]

    return await asyncio.to_thread(load_schedules)


async def create(schedule: Schedule) -> Schedule:
    """保存巡检计划，事务提交成功后返回计划对象。"""

    def insert_schedule() -> Schedule:
        with Session(get_engine(), expire_on_commit=False) as session, session.begin():
            session.add(schedule)
            session.flush()
            session.refresh(schedule)
        return schedule

    return await asyncio.to_thread(insert_schedule)


async def claim_due_schedules(limit: int = 50) -> list[ScheduleFire]:
    """扫描并认领到期巡检计划，返回本次新建的待投递触发记录。

    单个事务内完成：行锁锁定到期计划 → 仍有未结束触发的计划记 skipped_overlap
    → 其余计划创建 pending fire（预先分配 session_id 供重试复用）
    → 推进 next_fire_at。
    多实例并发时靠 SKIP LOCKED 分工、uq_fire_time 唯一约束兜底，同一计划
    同一计划时间只会产生一条 fire。
    """

    def claim() -> list[ScheduleFire]:
        # 时间字段统一使用 UTC naive，与 MySQL DATETIME 约定一致
        current = datetime.now(timezone.utc).replace(tzinfo=None)
        with Session(get_engine(), expire_on_commit=False) as session, session.begin():
            # 行锁 + SKIP LOCKED：多实例同时扫描时各认领各的，互不阻塞
            schedules = session.scalars(
                select(Schedule)
                .where(Schedule.enabled == 1, Schedule.next_fire_at <= current)
                .order_by(Schedule.next_fire_at, Schedule.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ).all()
            fires = []
            for schedule in schedules:
                # 计划触发时间：先取出原 next_fire_at 作为本次 fire 的 scheduled_at
                scheduled_at = schedule.next_fire_at
                # 以当前时间为基准推进下次触发：停机错过的周期只补跑一次，不逐次追赶
                schedule.next_fire_at = (
                    croniter(
                        schedule.cron_expr,
                        current.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(schedule.timezone_name)),
                    )
                    .get_next(datetime)
                    .astimezone(timezone.utc)
                    .replace(tzinfo=None)
                )
                schedule.updated_at = current
                # 该计划仍存在未结束的触发：本次记为重叠跳过，不生成待投递记录
                active = session.scalar(
                    select(ScheduleFire.id).where(
                        ScheduleFire.schedule_id == schedule.id,
                        ScheduleFire.status.in_(("pending", "enqueued")),
                    )
                )
                if active is not None:
                    session.add(ScheduleFire(
                        id=str(uuid4()), schedule_id=schedule.id, scheduled_at=scheduled_at,
                        task_snapshot=schedule.task,
                        status="skipped_overlap", finished_at=current, created_at=current,
                    ))
                    continue
                fire = ScheduleFire(
                    id=str(uuid4()),
                    schedule_id=schedule.id,
                    scheduled_at=scheduled_at,
                    status="pending",
                    # 首次投递前分配会话 ID，重试时复用同一 fire 的会话，保证幂等
                    session_id=str(uuid4()),
                    task_snapshot=schedule.task,
                    next_delivery_at=current,
                    created_at=current,
                )
                session.add(fire)
                fires.append(fire)
            return fires

    return await asyncio.to_thread(claim)
