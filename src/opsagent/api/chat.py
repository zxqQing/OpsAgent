from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError
from starlette.types import Send

from src.opsagent.agent.operation import chat as chat_service
from src.opsagent.runtime.steering import submit_steering
from src.opsagent.schemas.chat import ChatAccepted, ChatConflict, ChatRequest, SteerAccepted, SteerRequest

router = APIRouter()


class SessionStream(StreamingResponse):
    media_type = "text/event-stream"

    async def stream_response(self, send: Send) -> None:
        # A disconnect during send can leave the generator suspended at yield.
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


@router.post("/chat/", status_code=status.HTTP_202_ACCEPTED)
async def chat(request: Request, command: ChatRequest) -> ChatAccepted:
    try:
        return await request.app.state.chat_bus.submit(command)
    except ChatConflict as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    except RedisError as error:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="诊断存储暂不可用。") from error


@router.get("/chat/sessions/{session_id}/stream", response_class=SessionStream)
async def stream_session(
    request: Request,
    session_id: str,
    project_id: Annotated[str, Query(min_length=1)],
    after: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[int | None, Header(ge=0)] = None,
) -> SessionStream:
    cursor = last_event_id if last_event_id is not None else after
    return SessionStream(
        chat_service.stream_events(request.app.state.chat_bus.store, project_id, session_id, cursor),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/chat/steer", status_code=status.HTTP_202_ACCEPTED)
async def steer(command: SteerRequest) -> SteerAccepted:
    try:
        steering_id = await submit_steering(
            (command.project_id, command.session_id),
            command.reply_id,
            command.text,
        )
    except ChatConflict as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(error),
        ) from error

    return SteerAccepted(steering_id=steering_id)
