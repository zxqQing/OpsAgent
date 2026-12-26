import asyncio
import logging
from contextlib import asynccontextmanager, AsyncExitStack

from agentscope.app.message_bus import MessageBus as AgentMessageBus, RedisMessageBus
from fastapi import FastAPI

from src.opsagent.agent.operation.chat import finish_turn, run_session
from src.opsagent.bus.message_bus import MessageBus
from src.opsagent.memory.memory_service import drain_reflections
from src.opsagent.schedule.dispatcher import ScheduleDispatcher
from src.opsagent.schedule.inspection import run_scheduled_session
from src.opsagent.schedule.notification_dispatcher import notification_lifespan
from src.opsagent.schemas.session import SessionKey, SessionRun
from src.opsagent.session.session_service import get_session_store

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
            *,
            inbox_bus: AgentMessageBus | None = None,
    ):
        # 消息总线：既是待调度数据的读取入口，也是等待/唤醒信号的载体
        self.bus = bus
        self.inbox_bus = inbox_bus
        # 本进程内正在执行的会话任务；key 存在即视为在跑，用于防止重复认领
        self._running: dict[SessionKey, asyncio.Task[None]] = {}
        # 调度主循环的常驻任务句柄，供退出时取消
        self._loop: asyncio.Task[None] | None = None
        self._interrupt_sent: set[asyncio.Task[None]] = set()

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

        # 先处理已登记的停止请求，并恢复上次进程遗留的运行轮次。
        for key in await store.running_sessions():
            run = await store.get_run(key)
            if run is None:
                continue

            task = self._running.get(key)
            # 停止请求只在这里落地：HTTP 侧仅写标记，真正的取消与收尾都由调度器完成，
            # 这样挂起中（无 Task）和运行中（有 Task）两种情况走同一条收敛路径。
            if run.stop_requested:
                if task is not None:
                    # 运行中：取消协程，由 run_session 的 CancelledError 分支保存停稳快照。
                    # _interrupt_sent 防止重复取消打断中断流程里的事件写入。
                    if (
                            run.phase == "running"
                            and run.trigger.kind != "interrupt"
                            and not task.done()
                            and task not in self._interrupt_sent
                    ):
                        self._interrupt_sent.add(task)
                        task.cancel()
                    continue

                if run.phase == "stopping":
                    # 已停稳，但子任务未结清不能归档，否则父任务表会留下悬空记录。
                    # 注意：这里没有超时兜底，子任务若永久卡在 queued，父轮次会一直停在 stopping。
                    if any(child.status == "queued" for child in run.delegate_tasks.values()):
                        continue

                    await finish_turn(store, run, interrupted=True)
                    self.bus.wake()
                    continue

                # 挂起中（等审批/等外部回答/等子任务）没有 Task，补一个中断轮次来收尾：
                # 它会重建 Agent、平掉 SDK 未结算的工具调用，再把阶段推进到 stopping。
                claimed = await store.claim_interrupt(key)
                if claimed is not None:
                    self._start_execution(claimed)
            elif task is None and run.phase == "running":
                # 有 running 标记但本进程没有对应 Task：多为进程重启遗留，
                # 直接写失败终态释放会话，避免它永久占位。
                await finish_turn(store, run, error="诊断执行中断，请重新发起诊断。")

        # 认领到期的新消息、恢复请求和定时巡检。
        for key in await store.due_sessions():
            if key in self._running:
                continue
            run = await store.claim(key)
            if run is not None:
                self._start_execution(run)

    def _start_execution(self, run: SessionRun) -> None:
        key = run.trigger.key
        task = asyncio.create_task(self._execute(run))
        self._running[key] = task

        def done(finished: asyncio.Task[None]) -> None:
            self._interrupt_sent.discard(finished)
            if self._running.get(key) is finished:
                self._running.pop(key)
            self.bus.wake()

        task.add_done_callback(done)

    async def _execute(self, run: SessionRun) -> None:
        """执行单个会话的轮次，直到需要人工介入或结束。"""
        try:
            if run.scheduled is not None:
                await run_scheduled_session(self.bus.store, run)
                return
            await run_session(
                self.bus.store,
                run,
                inbox_bus=self.inbox_bus,
                bus=self.bus,
            )
        except Exception:
            # 终态可能尚未写入，保留运行记录交给恢复扫描处理。
            logger.exception("诊断任务退出时未能写入终态")


@asynccontextmanager
async def chat_lifespan(app: FastAPI):
    bus = MessageBus(get_session_store())

    async with AsyncExitStack() as stack:
        stack.push_async_callback(bus.store.redis.aclose)

        sdk_bus = await stack.enter_async_context(
            RedisMessageBus(connection_pool=bus.store.redis.connection_pool),
        )
        app.state.chat_bus = bus
        app.state.sdk_bus = sdk_bus

        stack.push_async_callback(drain_reflections, SHUTDOWN_TIMEOUT_SECONDS)
        await stack.enter_async_context(notification_lifespan())
        await stack.enter_async_context(
            Dispatcher(bus, inbox_bus=sdk_bus),
        )
        # 新增：先停任务来源、后停执行器，退出顺序由 AsyncExitStack 保证
        await stack.enter_async_context(ScheduleDispatcher(bus))
        yield
