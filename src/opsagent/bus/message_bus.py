import asyncio

from src.opsagent.schemas.chat import ChatAccepted, ChatRequest, MessageInput
from src.opsagent.schemas.session import EnqueueReceipt, SessionKey, SessionRun
from src.opsagent.session.runtime_store import SessionStore


class MessageBus:
    """
        消息总线：基于 SessionStore 做消息排队，配合 asyncio.Event 实现唤醒等待机制
        职责：接收请求入队、唤醒等待的消费者、阻塞等待新消息信号
    """
    def __init__(self, store: SessionStore):
        self.store = store
        # 唤醒事件：有新消息提交时 set，通知等待中的任务
        #event.wait () 在标志为 False 时挂起当前协程、为 True 时立即返回；
        # event.set () 将标志置为 True 并唤醒所有正在 await wait () 的协程；
        # event.clear () 将标志复位为 False，后续 wait () 会再次阻塞。
        self._wakeup = asyncio.Event()

    async def submit(self, request: ChatRequest) -> ChatAccepted:
        # 会话键：按 (项目, 会话) 维度隔离排队
        key = request.project_id, request.session_id
        if isinstance(request.input, MessageInput):
            # 普通用户消息：进入会话 FIFO 队列，返回最新事件游标
            receipt = await self.store.enqueue_message(key, request.input.text, with_receipt=True)
            accepted = ChatAccepted(after=receipt.after, turn_id=receipt.turn_id)
        else:
            # 审批结果、续跑等控制类输入：走独立的 resume 通道，不占用会话 FIFO
            after = await self.store.enqueue_resume(key, request.input)
            accepted = ChatAccepted(after=after)
        # 入队成功后发出唤醒信号，仅作瞬时通知，丢失也不影响正确性
        self.wake()
        return accepted

    async def submit_scheduled(
        self, key: SessionKey, *, fire_id: str, task_snapshot: str,
    ) -> EnqueueReceipt:
        receipt = await self.store.enqueue_message(
            key, "定时巡检", source="scheduled", fire_id=fire_id, task_snapshot=task_snapshot,
        )
        self.wake()
        return receipt

    # 放在 MessageBus 类里，SessionRun 从 schemas.session 导入
    async def submit_delegate(
            self,
            parent_run: SessionRun,
            *,
            reply_id: str,
            call_id: str,
            agent_name: str,
            task: str,
    ) -> str:
        task_id = await self.store.enqueue_delegate(
            parent_run,
            reply_id=reply_id,
            call_id=call_id,
            agent_name=agent_name,
            task=task,
        )
        self.wake()
        return task_id

    def wake(self) -> None:
        """唤醒等待中的消费者：置位事件，让 wait 立即返回"""
        self._wakeup.set()

    async def wait(self, timeout: float) -> None:
        """阻塞等待新消息信号，超时后静默返回，供消费者循环做兜底轮询"""
        try:
            await asyncio.wait_for(self._wakeup.wait(), timeout)
        except TimeoutError:
            # 超时属于正常情况：没有新消息，交给调用方决定是否继续轮询
            pass
        # 无论是否超时都清除事件，避免下一次 wait 被旧信号立即唤醒
        self._wakeup.clear()
