import asyncio
import logging
from contextlib import asynccontextmanager, AsyncExitStack

from agentscope.app._manager import BackgroundTaskManager
from agentscope.app.message_bus import RedisMessageBus
from fastapi import FastAPI
from numpy.ma.extras import stack

from src.opsagent.agent.operation.chat import finish_turn, run_session
from src.opsagent.bus.message_bus import MessageBus
from src.opsagent.config import redis
from src.opsagent.schedule.dispatcher import ScheduleDispatcher
from src.opsagent.schedule.inspection import run_scheduled_session
from src.opsagent.schedule.notification_dispatcher import notification_lifespan
from src.opsagent.schemas.session import SessionKey, SessionRun
from src.opsagent.session.session_service import get_session_store
from contextlib import  asynccontextmanager
from agentscope.app._manager import BackgroundTaskManager
from agentscope.app.message_bus import RedisMessageBus
from src.opsagent.agent.operation.agent import BackgroundTools

logger = logging.getLogger(__name__)
SCAN_INTERVAL_SECONDS = 5
SHUTDOWN_TIMEOUT_SECONDS = 10


class Dispatcher:
    """
        会话运行调度器：全进程唯一的执行入口。

        职责：
        - 常驻循环扫描待调度会话，认领到期任务并拉起执行
        - 通过 MessageBus 的唤醒信号即时响应新提交，并以超时轮询兜底
        - 追踪本进程内正在执行的任务，退出时优雅收敛
        - 启动后识别"标记为 running 但本进程无对应任务"的中断轮次并补写错误终态

        并发模型：单事件循环内，同一会话同时只允许一个 asyncio.Task（会话级串行）。
    """

    def __init__(
            self,
            bus: MessageBus,
            # 星号 * 之后为仅关键字参数：调用时必须写成 background_tools=...
            *,
            background_tools: BackgroundTools | None = None,
    ):
        # 消息总线：既是待调度数据的读取入口，也是等待/唤醒信号的载体
        self.bus = bus
        # 可选的 SDK 后台任务工具，透传给 run_session，供子 agent 委派等场景使用
        self.background_tools = background_tools
        # 本进程内正在执行的会话任务；key 存在即视为在跑，用于防止重复认领
        self._running: dict[SessionKey, asyncio.Task[None]] = {}
        # 调度主循环的常驻任务句柄，供退出时取消
        self._loop: asyncio.Task[None] | None = None

    async def __aenter__(self):
        """进入上下文时启动常驻调度循环"""
        self._loop = asyncio.create_task(self._dispatch(), name="opsagent-dispatcher")
        return self

    async def __aexit__(self, *_exc):
        """退出上下文：先停调度循环，再等待执行中的任务收敛，超时则强制取消"""
        # 先取消调度循环，避免退出过程中继续认领新任务
        if self._loop is not None:
            self._loop.cancel()
            await asyncio.gather(self._loop, return_exceptions=True)
        # 给在跑的任务留出收尾时间，超时未结束的强制取消并回收异常
        if self._running:
            _, pending = await asyncio.wait(tuple(self._running.values()), timeout=SHUTDOWN_TIMEOUT_SECONDS)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _dispatch(self) -> None:
        """调度主循环：处理一轮待办 → 短等待（可被 submit 立即唤醒）→ 继续。

        这是一个常驻任务，由 __aenter__ 创建，只有 __aexit__ 调用 cancel() 时才会退出。
        采用"先扫后等"的节奏：启动时立即处理一次积压任务，之后每次处理完再进入等待，
        因此新提交的消息可以被立刻响应，而不是傻等一个固定周期。
        """
        while True:
            # 单轮异常只记日志，不能退出循环，否则整个调度会停摆
            # 注意：except Exception 不会捕获 CancelledError（它继承 BaseException），
            # 所以 __aexit__ 中的 cancel() 仍能正常终止本循环
            try:
                await self._dispatch_due()
            except Exception:
                logger.exception("诊断调度失败，等待下次扫描")
            # 等待下一次"有活干"的信号：
            #   - 有 submit() / 任务结束调用 wake() 时，wait() 立即返回，进入下一轮扫描；
            #   - 没有任何信号时，最多阻塞 SCAN_INTERVAL_SECONDS 秒后超时返回，
            #     作为信号丢失、跨进程提交等场景的兜底轮询。
            # wait() 内部会在返回后 clear() 事件，因此不存在旧信号导致空转的问题。
            await self.bus.wait(SCAN_INTERVAL_SECONDS)

    async def _dispatch_due(self) -> None:
        """执行一轮调度扫描：先收敛中断轮次，再认领可运行的会话。

        扫描顺序很关键：
        1) 先做中断恢复，避免上一进程遗留的 running 记录长期占住会话；
        2) 再认领到期会话，确保本次拿到的都是"确实可执行"的任务。
        本方法不持有跨 await 的写锁，依赖 claim() 的 Redis 事务做原子认领。
        """
        store = self.bus.store

        # ===== 第一步：中断恢复 =====
        # running 集合记录"存储层认为正在执行"的会话。
        # 若某个 key 在集合里、却不在本进程的 _running 映射中，说明它由上一个
        # 进程实例认领，但进程退出时任务未正常结束（或状态写入不完整）。
        # 这类轮次不会再有人推进，必须主动补写错误终态，否则会话会永久卡住。
        for key in await store.running_sessions():
            # 本进程正在执行的任务属于正常在跑，跳过
            if key in self._running:
                continue
            # 重新读取 run：running_sessions() 返回后状态可能已被正常结束的流程清掉，
            # 只有仍处于 running 的才需要补终态
            run = await store.get_run(key)
            if run is not None and run.phase == "running":
                # 以错误终态归档，前端收到 chat_error 后用户可重新发起诊断
                await finish_turn(store, run, error="诊断执行中断，请重新发起诊断。")

        # ===== 第二步：认领到期会话 =====
        # due 有序集合的 score 是"最早可调度时间"：
        #   - 新消息入队时写当前时间，立即可调度；
        #   - 审批挂起时写审批过期时间，只有超时后才会在这里被扫到。
        # due_sessions() 只返回 score <= 当前时间的 key，即真正到期、该被处理的会话。
        for key in await store.due_sessions():
            # 本进程已有任务在跑，跳过以免重复拉起
            if key in self._running:
                continue

            # claim() 是原子认领：内部用 WATCH + MULTI 校验状态并把轮次置为 running。
            # 返回 None 表示本次无需执行，常见原因：
            #   - 会话不存在或已被其他流程处理；
            #   - 已处于 running 阶段（重复调度）；
            #   - 处于审批等待且审批尚未到期；
            # 若审批刚过期，claim 内部会把触发器切换为 resume 后返回 run，继续执行。
            run = await store.claim(key)
            if run is not None:
                # 先登记再启动：create_task 立即返回，任务要到下一个事件循环 tick 才真正运行，
                # 提前写入 _running 可让后续扫描立刻看到该会话已在跑
                self._running[key] = asyncio.create_task(self._execute(run))

    async def _execute(self, run: SessionRun) -> None:
        """执行单个会话的轮次，直到阻塞点（审批/后台任务）或结束"""
        try:
            if run.scheduled is not None:
                # 巡检轮次：共用执行链路，结束后按 fire_id 回写结果、关闭 fire
                await run_scheduled_session(self.bus.store, run)
                return
            await run_session(
                self.bus.store,
                run,
                background_tools=self.background_tools,
            )
        except Exception:
            # 异常时终态可能没写入成功，保留 claim 记录交给恢复扫描兜底
            logger.exception("诊断任务退出时未能写入终态")
        finally:
            # 无论成功失败都要释放会话占位，并唤醒调度器立即重新扫描
            self._running.pop(run.trigger.key, None)
            self.bus.wake()


@asynccontextmanager
async def chat_lifespan(app: FastAPI):
    bus = MessageBus(get_session_store())

    async with AsyncExitStack() as stack:
        stack.push_async_callback(bus.store.redis.aclose)

        sdk_bus = await stack.enter_async_context(
            RedisMessageBus(connection_pool=bus.store.redis.connection_pool),
        )
        manager = await stack.enter_async_context(
            BackgroundTaskManager(message_bus=sdk_bus),
        )

        app.state.chat_bus = bus
        app.state.sdk_bus = sdk_bus
        app.state.background_task_manager = manager

        await stack.enter_async_context(notification_lifespan())
        await stack.enter_async_context(
            Dispatcher(bus, background_tools=BackgroundTools(sdk_bus, manager)),
        )
        # 新增：先停任务来源、后停执行器，退出顺序由 AsyncExitStack 保证
        await stack.enter_async_context(ScheduleDispatcher(bus))
        yield
