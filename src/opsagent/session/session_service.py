import json
import logging
from datetime import datetime, timezone

from redis.asyncio import Redis

from src.opsagent.config.redis import get_redis_client
from src.opsagent.repositories import session_repository
from src.opsagent.schemas.session import ChatTurn, SessionDetail, SessionKey, SessionSummary
from src.opsagent.session.runtime_store import HISTORY_PREFIX, SessionStore, history_key

logger = logging.getLogger(__name__)


def get_session_store() -> SessionStore:
    return SessionStore(get_redis_client())


async def load_session_state(project_id: str, session_id: str, *, redis: Redis | None = None) -> dict | None:
    client = redis if redis is not None else get_redis_client()
    saved = await client.get(history_key((project_id, session_id)))
    if saved is None:
        return None
    state = json.loads(saved)
    return state if "chat_turns" in state else None


def _message_time(value: str | None) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc) if value else datetime.fromtimestamp(0, timezone.utc)


def session_title(question: str) -> str:
    title = " ".join(question.split())
    return (title[:22] + "…" if len(title) > 22 else title) or "诊断会话"


def _session_summary(key: SessionKey, state: dict, active: ChatTurn | None) -> SessionSummary:
    history = state.get("chat_turns")
    if history:
        title = history[0]["question"]
        updated_at = _message_time(state.get("chat_updated_at") or history[-1]["created_at"])
    else:
        title = active.question if active is not None else ""
        updated_at = _message_time(None)
    return SessionSummary(
        project_id=key[0],
        session_id=key[1],
        title=session_title(title),
        updated_at=active.created_at if active is not None else updated_at,
    )


async def backfill_session_summaries() -> int:
    redis = get_redis_client()
    count = 0
    async for redis_key in redis.scan_iter(match=f"{HISTORY_PREFIX}*", count=100):
        project_id, _, session_id = redis_key.removeprefix(HISTORY_PREFIX).partition(":")
        if not (0 < len(project_id) <= 36 and 0 < len(session_id) <= 128):
            logger.warning("跳过 ID 格式不符合会话表的 Redis 记录")
            continue
        state = await load_session_state(project_id, session_id, redis=redis) or {}
        history = state.get("chat_turns", [])
        if not history:
            continue
        key = (project_id, session_id)
        summary = _session_summary(key, state, None)
        created_at = _message_time(history[0]["created_at"])
        await session_repository.upsert_session(key, summary.title, created_at, summary.updated_at)
        count += 1
    return count


async def get_session_list(project_id: str | None) -> list[SessionSummary]:
    return await session_repository.list_sessions(project_id.strip() if project_id is not None else None)


async def get_session(project_id: str, session_id: str) -> SessionDetail | None:
    key = (project_id.strip(), session_id.strip())
    state, active, after = await get_session_store().detail(key)
    if state or active is not None:
        summary = _session_summary(key, state, active)
    else:
        summary = await session_repository.get_session_summary(key)
        if summary is None:
            return None
    turns = [ChatTurn.model_validate(turn) for turn in state.get("chat_turns", [])]
    if active is not None:
        turns.append(active)
    return SessionDetail(
        **summary.model_dump(), turns=turns,
        active_turn_id=active.id if active is not None else None, after=after,
    )
