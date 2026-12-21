from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from src.opsagent.schemas.session import SessionDetail, SessionSummary
from src.opsagent.session import session_service

router = APIRouter()


@router.get("/sessions")
async def get_session_list(project_id: Annotated[str | None, Query(min_length=1)] = None) -> list[SessionSummary]:
    return await session_service.get_session_list(project_id)


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, project_id: Annotated[str, Query(min_length=1)]) -> SessionDetail:
    session = await session_service.get_session(project_id, session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在或已过期。")
    return session
