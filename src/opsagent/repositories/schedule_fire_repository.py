import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, load_only

from src.opsagent.database.database import get_engine
from src.opsagent.schemas.schedule import Schedule, ScheduleFire


DELIVERY_LEASE_SECONDS = 60


async def list_runs(
    project_id: str, schedule_id: str, *, limit: int, before: datetime | None = None,
) -> list[ScheduleFire] | None:
    def read() -> list[ScheduleFire] | None:
        with Session(get_engine()) as session:
            schedule = session.scalar(select(Schedule.id).where(
                Schedule.id == schedule_id,
                Schedule.project_id == project_id,
            ))
            if schedule is None:
                return None
            query = select(ScheduleFire).options(load_only(
                ScheduleFire.id, ScheduleFire.status, ScheduleFire.scheduled_at,
                ScheduleFire.finished_at, ScheduleFire.result,
            )).where(ScheduleFire.schedule_id == schedule_id)
            if before is not None:
                query = query.where(ScheduleFire.scheduled_at < before.astimezone(timezone.utc).replace(tzinfo=None))
            return list(session.scalars(query.order_by(ScheduleFire.scheduled_at.desc()).limit(limit)))

    return await asyncio.to_thread(read)


async def claim_pending_deliveries(limit: int = 5) -> list[tuple[ScheduleFire, str]]:
    """认领待投递记录，事务提交后再请求 Redis。"""
    def claim() -> list[tuple[ScheduleFire, str]]:
        # 时间字段统一使用 UTC naive，与 MySQL DATETIME 不存时区信息的约定一致
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with Session(get_engine(), expire_on_commit=False) as session, session.begin():
            # 查询待投递且已到期的记录：
            #   - status = pending：还没成功入队 Redis 的 fire（enqueued 的不在投递循环职责内）
            #   - next_delivery_at 为 NULL：从未被认领过，立即可投；
            #     否则须到点才可投，实现失败退避与租约未到期不被重复认领
            fires = session.scalars(
                select(ScheduleFire)
                .where(
                    ScheduleFire.status == "pending",
                    or_(ScheduleFire.next_delivery_at.is_(None), ScheduleFire.next_delivery_at <= now),
                )
                # 最早到期的优先投递，id 作为次序兜底保证多实例认领顺序稳定
                .order_by(ScheduleFire.next_delivery_at, ScheduleFire.id)
                # 单轮限量，避免积压时一次认领过多、拖长本轮投递耗时
                .limit(limit)
                # 行锁 + SKIP LOCKED：多实例并发扫描时跳过已被其他实例锁住的行，
                # 各认各的互不阻塞，也不会同一 fire 被两个实例同时投递
                .with_for_update(skip_locked=True)
            ).all()
            if not fires:
                return []

            # 批量取出这批 fire 所属计划的 project_id，组装成 schedule_id -> project_id 映射；
            # 一次 IN 查询替代逐条查询，避免 N+1
            projects = dict(session.execute(
                select(Schedule.id, Schedule.project_id)
                .where(Schedule.id.in_({fire.schedule_id for fire in fires}))
            ).all())
            for fire in fires:
                # 把 next_delivery_at 推到租约到期时刻：投递期间其他扫描不会再认领本条；
                # 若本进程投递途中崩溃，租约到期后记录重新变为可认领，由其他轮次补投
                fire.next_delivery_at = now + timedelta(seconds=DELIVERY_LEASE_SECONDS)
                # 认领序号递增：后续回写以它作为乐观锁条件，
                # 迟到的旧认领回写因序号不匹配而失效，防止覆盖新认领的状态
                fire.delivery_attempts += 1
            # 返回 fire 与其所属项目 ID，project_id 是 Redis 入队时 SessionKey 的组成部分
            return [(fire, projects[fire.schedule_id]) for fire in fires]

    return await asyncio.to_thread(claim)


async def mark_enqueued(fire_id: str, attempt: int, turn_id: str) -> None:
    await _update_pending_delivery(
        fire_id, attempt,
        status="enqueued", turn_id=turn_id,
        enqueued_at=datetime.now(timezone.utc).replace(tzinfo=None),
        next_delivery_at=None, last_delivery_error=None,
    )


async def retry_delivery(fire_id: str, attempt: int, error: str) -> None:
    delay = min(300, 5 * 2 ** min(attempt - 1, 6))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await _update_pending_delivery(
        fire_id, attempt, next_delivery_at=now + timedelta(seconds=delay), last_delivery_error=error,
    )


async def _update_pending_delivery(fire_id: str, attempt: int, **values: Any) -> None:
    def write() -> None:
        with Session(get_engine()) as session, session.begin():
            session.execute(
                update(ScheduleFire)
                .where(
                    ScheduleFire.id == fire_id,
                    ScheduleFire.status == "pending",
                    ScheduleFire.delivery_attempts == attempt,
                )
                .values(**values)
            )

    await asyncio.to_thread(write)
