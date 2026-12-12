import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

# 让 main.py 既能用 `python opsagent/main.py` 直接跑，也能用 -m 或 uvicorn 跑
_SRC_DIR = str(Path(__file__).resolve().parent.parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)
_PROJECT_DIR = str(Path(__file__).resolve().parents[2])
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

from opsagent.api.chat import router as chat_router
from opsagent.api.project import router as project_router
from opsagent.api.schedule import router as schedule_router
from opsagent.api.session import router as session_router
from src.opsagent.runtime.dispatcher import chat_lifespan

load_dotenv()


app = FastAPI(title="OpsAgent", lifespan=chat_lifespan)
app.include_router(project_router)
app.include_router(chat_router)
app.include_router(session_router)
app.include_router(schedule_router)


@app.exception_handler(RequestValidationError)
async def request_validation_error(_request, error: RequestValidationError) -> JSONResponse:
    """Keep validation feedback without reflecting request credentials."""
    return JSONResponse(
        status_code=422,
        content={"detail": [{key: item[key] for key in ("loc", "msg", "type")} for item in error.errors()]},
    )

# 默认监听地址和端口，可通过环境变量覆盖
HOST = os.getenv("OPSAGENT_HOST", "127.0.0.1")
PORT = int(os.getenv("OPSAGENT_PORT", "8000"))


async def chat_events(message: str) -> AsyncIterator[str]:
    """将 agent_chat 的文本片段包装为 SSE 事件流。"""
    try:
        from opsagent.agent.chat import chat as agent_chat

        async for text in agent_chat(message):
            data = json.dumps({"text": text}, ensure_ascii=False)
            yield f"event: delta\ndata: {data}\n\n"
    except Exception:
        yield 'event: chat_error\ndata: {"message":"模型调用失败，请重试"}\n\n'
        return
    yield "event: done\ndata: {}\n\n"


@app.get(
    "/chat",
    responses={200: {"content": {"text/event-stream": {}}}},
    response_class=StreamingResponse,
)
async def chat(message: Annotated[str, Query(min_length=1)]) -> StreamingResponse:
    return StreamingResponse(
        chat_events(message),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/health")
async def health() -> dict[str, str]:
    """检查 OpsAgent API 是否正在运行。"""
    return {"service": "opsagent", "status": "ok"}


if __name__ == "__main__":
    print(f"OpsAgent 启动中  http://{HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT)
