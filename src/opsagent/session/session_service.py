import asyncio
import json
import logging
from collections import deque
from datetime import datetime, timezone

from src.opsagent.config.redis import get_redis_client
from src.opsagent.repositories import session_repository
from src.opsagent.schemas.session import ChatEvent, ChatTurn, Session, SessionDetail, SessionKey, SessionSummary

logger = logging.getLogger(__name__)

REPLAY_RETENTION_SECONDS = 300
REPLAY_MAX_EVENTS = 4096
_SESSION_PREFIX = "opsagent:session:"


_sessions: dict[SessionKey, Session] = {}


def get_live_session(key: SessionKey) -> Session | None:
    return _sessions.get(key)


def get_or_create_session(key: SessionKey) -> Session:
    session = get_live_session(key)
    if session is None:
        session = _sessions[key] = Session(events=deque(maxlen=REPLAY_MAX_EVENTS))
    return session


def publish_event(session: Session, event: str, data: dict) -> None:
    session.cursor += 1
    published = ChatEvent(id=str(session.cursor), name=event, data=data)
    session.events.append((session.cursor, published))
    if session.turn is not None:
        session.turn.events.append(published)
    session.changed.set()
    session.changed = asyncio.Event()

# 撤掉“300 秒后回收会话”的定时器
def cancel_cleanup(session: Session) -> None:
    if session.cleanup is not None:
        session.cleanup.cancel()
        session.cleanup = None


def retire_when_idle(key: SessionKey, session: Session) -> None:
    if session.submit_lock.locked() or session.task is not None or session.approval is not None or session.subscribers:
        return
    # 撤销旧的回收计划
    cancel_cleanup(session)
    if not session.events:
        _sessions.pop(key, None) # 分支 A：从没产生过事件 → 立即删
        return
    # 分支 B：延迟 300s 删
    session.cleanup = asyncio.get_running_loop().call_later(REPLAY_RETENTION_SECONDS, _sessions.pop, key, None)


def _session_key(project_id: str, session_id: str) -> str:
    return f"{_SESSION_PREFIX}{project_id}:{session_id}"


async def load_session_state(project_id: str, session_id: str) -> dict | None:
    saved = await get_redis_client().get(_session_key(project_id, session_id))
    if saved is None:
        return None
    state = json.loads(saved)
    return state if "chat_turns" in state else None


async def _save_session_state(project_id: str, session_id: str, state: dict) -> None:
    await get_redis_client().set(
        _session_key(project_id, session_id),
        json.dumps(state, ensure_ascii=False),
        ex=7 * 24 * 3600,
    )


def _message_time(value: str | None) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc) if value else datetime.fromtimestamp(0, timezone.utc)


def _stored_turns(state: dict) -> list[ChatTurn]:
    return [ChatTurn.model_validate(turn) for turn in state.get("chat_turns", [])]


def session_title(question: str) -> str:
    title = " ".join(question.split())
    return (title[:22] + "…" if len(title) > 22 else title) or "诊断会话"


def _session_summary(session_id: str, state: dict, active: ChatTurn | None) -> SessionSummary:
    history = state.get("chat_turns")
    if history:
        title = history[0]["question"]
        updated_at = _message_time(state.get("chat_updated_at") or history[-1]["created_at"])
    else:
        title = active.question if active is not None else ""
        updated_at = _message_time(None)
    return SessionSummary(
        session_id=session_id,
        title=session_title(title),
        updated_at=active.created_at if active is not None else updated_at,
    )


async def backfill_session_summaries() -> int:
    redis = get_redis_client()
    count = 0
    async for redis_key in redis.scan_iter(match=f"{_SESSION_PREFIX}*", count=100):
        project_id, _, session_id = redis_key.removeprefix(_SESSION_PREFIX).partition(":")
        if not (0 < len(project_id) <= 36 and 0 < len(session_id) <= 128):
            logger.warning("跳过 ID 格式不符合会话表的 Redis 记录")
            continue
        state = await load_session_state(project_id, session_id) or {}
        history = state.get("chat_turns", [])
        if not history:
            continue
        summary = _session_summary(session_id, state, None)
        created_at = _message_time(history[0]["created_at"])
        await session_repository.upsert_session((project_id, session_id), summary.title, created_at, summary.updated_at)
        count += 1
    return count


async def get_session_list(project_id: str) -> list[SessionSummary]:
    return await session_repository.list_sessions(project_id.strip())


async def get_session(project_id: str, session_id: str) -> SessionDetail | None:
    key = (project_id.strip(), session_id.strip())
    previous = _sessions[key].turn if key in _sessions else None
    state = await load_session_state(*key)
    stored_summary = await session_repository.get_session_summary(key) if state is None else None
    live = _sessions.get(key)
    active = live.turn if live is not None else None
    if state is None and stored_summary is None and active is None and previous is None:
        return None
    turns = _stored_turns(state or {})
    if previous is not None and previous is not active and all(turn.id != previous.id for turn in turns):
        turns.append(previous.model_copy(update={"events": list(previous.events)}))
    # 正在完成 Redis 写入时，当前轮可能已经出现在读取的快照里。
    if active is not None:
        turns = [turn for turn in turns if turn.id != active.id]
        turns.append(active.model_copy(update={"events": list(active.events)}))
    return SessionDetail(
        **(stored_summary or _session_summary(key[1], state or {}, active)).model_dump(),
        turns=turns,
        active_turn_id=active.id if active else None,
        after=live.cursor if active and live else 0,
    )

# 把这一轮的事件流封存成历史、写进 Redis/MySQL，广播终态事件，然后清空会话上的轮次引用
async def finish_turn(key: SessionKey, session: Session, state: dict, error: str | None = None) -> None:
    completed_at = datetime.now(timezone.utc)
    # 终态事件
    terminal = ChatEvent(
        id=str(session.cursor + 1), name="chat_error" if error else "done",
        data={"message": error} if error else {},
    )
    turn = session.turn
    # 把本轮并入`chat_turns`
    if turn is not None and session.saved_state is not None:
        try:
            history = _stored_turns(session.saved_state)  # 取已有历史
            history.append(turn.model_copy(update={"events": [*turn.events, terminal]}))
            await _save_session_state(*key, {
                **state, # 新的 AgentState
                "session_id": key[1],
                "chat_turns": [item.model_dump(mode="json") for item in history], # 展示层历史
                "chat_updated_at": completed_at.isoformat(),
            })
        except Exception:
            logger.exception("保存诊断会话失败")
            terminal = ChatEvent(name="chat_error", data={"message": "保存诊断会话失败。"})
    if turn is not None:
        try:
            await session_repository.touch_session(key, completed_at)
        except Exception:
            logger.exception("更新会话活动时间失败")
    publish_event(session, terminal.name, terminal.data)
    session.turn = None
    session.saved_state = None
