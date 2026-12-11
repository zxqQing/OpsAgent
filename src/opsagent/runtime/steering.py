import asyncio
import json

from agentscope.message import UserMsg
from agentscope.middleware import SteeringInput, SteeringQueue, SteeringSource

from src.opsagent.schemas.chat import ChatConflict
from src.opsagent.schemas.session import SessionKey


def agent_session_id(key: SessionKey) -> str:
    return json.dumps(["opsagent", *key], separators=(",", ":"))


class TurnSteeringQueue(SteeringSource):
    def __init__(self, key: SessionKey, turn_id: str) -> None:
        self.turn_id = turn_id
        self.lifecycle_lock = asyncio.Lock()
        self._session_id = agent_session_id(key)
        self._queue = SteeringQueue()
        self._reply_ids: set[str] = set()
        self._active_reply_id: str | None = None
        self._closed = False

    async def start_reply(self, session_id: str, reply_id: str) -> None:
        if self._closed or session_id != self._session_id:
            raise RuntimeError("补充队列已关闭或会话不匹配。")
        if self._active_reply_id is not None:
            raise RuntimeError("本轮已有活跃回复。")

        if not self._reply_ids:
            await self._queue.start_reply(self._session_id, self.turn_id)

        self._reply_ids.add(reply_id)
        self._active_reply_id = reply_id

    async def finish_reply(self, session_id: str, reply_id: str) -> None:
        if session_id == self._session_id and reply_id == self._active_reply_id:
            self._active_reply_id = None

    def _check_active(self, session_id: str, reply_id: str) -> None:
        if (
            self._closed
            or session_id != self._session_id
            or reply_id != self._active_reply_id
        ):
            raise RuntimeError("补充队列的活跃回复不匹配。")

    async def read(self, session_id: str, reply_id: str) -> list[SteeringInput]:
        self._check_active(session_id, reply_id)
        return await self._queue.read(self._session_id, self.turn_id)

    async def acknowledge(
        self, session_id: str, reply_id: str, inputs: list[SteeringInput],
    ) -> None:
        self._check_active(session_id, reply_id)
        await self._queue.acknowledge(self._session_id, self.turn_id, inputs)

    async def reject(
        self, session_id: str, reply_id: str, item: SteeringInput, error: str,
    ) -> None:
        self._check_active(session_id, reply_id)
        await self._queue.reject(self._session_id, self.turn_id, item, error)

    def submit(self, reply_id: str, text: str) -> str:
        if self._closed or reply_id not in self._reply_ids:
            raise ChatConflict("该回复当前无法接收补充信息。")

        receipt = self._queue.submit(
            UserMsg(name="user", content=text),
            session_id=self._session_id,
            reply_id=self.turn_id,
        )
        return receipt.id

    async def close(self) -> None:
        self._closed = True
        self._active_reply_id = None
        await self._queue.finish_reply(self._session_id, self.turn_id)


_queues: dict[SessionKey, TurnSteeringQueue] = {}


def get_steering_queue(key: SessionKey, turn_id: str) -> TurnSteeringQueue:
    queue = _queues.get(key)
    if queue is None:
        queue = TurnSteeringQueue(key, turn_id)
        _queues[key] = queue
    elif queue.turn_id != turn_id:
        raise RuntimeError("上一轮补充队列尚未释放。")
    return queue


def find_steering_queue(key: SessionKey, turn_id: str) -> TurnSteeringQueue | None:
    queue = _queues.get(key)
    if queue is not None and queue.turn_id == turn_id:
        return queue
    return None


async def release_steering_queue(key: SessionKey, turn_id: str) -> None:
    queue = find_steering_queue(key, turn_id)
    if queue is not None:
        del _queues[key]
        await queue.close()


async def submit_steering(key: SessionKey, reply_id: str, text: str) -> str:
    queue = _queues.get(key)
    if queue is None:
        raise ChatConflict("该回复当前无法接收补充信息。")

    async with queue.lifecycle_lock:
        return queue.submit(reply_id, text)