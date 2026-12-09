from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from starlette.types import Send

from src.opsagent.agent.operation import chat as chat_service
from src.opsagent.schemas.chat import ChatAccepted, ChatConflict, ChatRequest

router = APIRouter()


class SessionStream(StreamingResponse):
    media_type = "text/event-stream"

    async def stream_response(self, send: Send) -> None:
        # A disconnect during send can leave the generator suspended at yield.
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


@router.post("/chat/", status_code=status.HTTP_202_ACCEPTED)
async def chat(request: ChatRequest) -> ChatAccepted:
    try:
        return await chat_service.submit_chat(request)
    except ChatConflict as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error


@router.get("/chat/sessions/{session_id}/stream", response_class=SessionStream)
async def stream_session(
    session_id: str,
    project_id: Annotated[str, Query(min_length=1)],
    after: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[int | None, Header(ge=0)] = None,
) -> SessionStream:
    cursor = last_event_id if last_event_id is not None else after
    return SessionStream(
        chat_service.stream_events(project_id, session_id, cursor),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
