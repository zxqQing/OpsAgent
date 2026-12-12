import asyncio
import logging

from src.opsagent.bus.message_bus import MessageBus
from src.opsagent.repositories import schedule_fire_repository, schedule_repository
from src.opsagent.schemas.schedule import ScheduleFire
from src.opsagent.tools.redaction import redact

logger = logging.getLogger(__name__)

SCAN_INTERVAL_SECONDS = 5
DELIVERY_TIMEOUT_SECONDS = 10


class ScheduleDispatcher:
    """认领到期计划，将已提交的巡检触发投递到会话队列。"""

    def __init__(self, bus: MessageBus) -> None:
        self.bus = bus
        self._tasks: list[asyncio.Task[None]] = []

    async def __aenter__(self):
        self._tasks = [
            asyncio.create_task(self._dispatch(), name="schedule-claim"),
            asyncio.create_task(self._deliver(), name="schedule-deliver"),
        ]
        return self

    async def __aexit__(self, *_exc):
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _dispatch(self) -> None:
        """扫描主循环：与 Dispatcher 同款节奏，单轮异常只记日志不退出循环"""
        while True:
            try:
                await schedule_repository.claim_due_schedules()
            except Exception:
                logger.exception("巡检计划认领失败，等待下次扫描")
            await asyncio.sleep(SCAN_INTERVAL_SECONDS)

    async def _deliver(self) -> None:
        """补投已提交的 pending 记录，包括上次进程退出时留下的记录。"""
        while True:
            try:
                # 认领失败（MySQL 挂了等）→ 记日志，等下一轮，循环不死
                deliveries = await schedule_fire_repository.claim_pending_deliveries()
            except Exception:
                logger.exception("认领巡检投递记录失败，等待下次扫描")
            else:
                for fire, project_id in deliveries:
                    try:
                        # 单条投递出现"意外"异常 → 记日志，跳过本条，其余 fire 继续
                        await self._deliver_fire(fire, project_id)
                    except Exception:
                        logger.exception("写回巡检投递状态失败，fire_id=%s", fire.id)
            await asyncio.sleep(SCAN_INTERVAL_SECONDS)

    # （_deliver_fire 内部）：投递本身的"预期"失败 → 走重试，不抛出
    async def _deliver_fire(self, fire: ScheduleFire, project_id: str) -> None:
        try:
            if fire.session_id is None or not fire.task_snapshot:
                raise ValueError("待投递触发缺少 session_id 或任务快照")
            async with asyncio.timeout(DELIVERY_TIMEOUT_SECONDS):
                receipt = await self.bus.submit_scheduled(
                    (project_id, fire.session_id), fire_id=fire.id, task_snapshot=fire.task_snapshot,
                )
        except Exception as exc:
            error = f"{type(exc).__name__}: {redact(str(exc))}"[:2000]
            logger.warning("巡检投递失败，fire_id=%s，等待重试", fire.id)
            await schedule_fire_repository.retry_delivery(fire.id, fire.delivery_attempts, error)
        else:
            await schedule_fire_repository.mark_enqueued(fire.id, fire.delivery_attempts, receipt.turn_id)
