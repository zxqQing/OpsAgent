import asyncio
import logging
from datetime import datetime, timezone
from uuid import uuid4
import json
from agentscope.message import UserMsg
from agentscope.tool import Glob, Grep, Read, Toolkit
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.opsagent.agent.operation.agent import load_scheduled_agent
from src.opsagent.agent.operation.chat import finish_turn
from src.opsagent.database.database import get_engine
from src.opsagent.repositories import project_repository
from src.opsagent.schemas.profile import ProjectProfile
from src.opsagent.schemas.project import Project
from src.opsagent.schemas.schedule import InspectionResult, NotificationOutbox, ScheduleFire
from src.opsagent.schemas.session import SessionRun
from src.opsagent.session.runtime_store import SessionStore
from src.opsagent.tools.environment import open_project_environment
from src.opsagent.tools.redaction import redact

logger = logging.getLogger(__name__)


async def run_scheduled_session(store: SessionStore, run: SessionRun) -> None:
    schedule = run.scheduled
    if schedule is None:
        raise ValueError("会话缺少定时巡检信息")

    project_id = run.trigger.project_id
    project = await project_repository.get_by_id(project_id)
    if project is None:
        raise ValueError(f"项目不存在: {project_id}")

    error = None
    env = None
    stage = "读取项目档案"

    try:
        profile = ProjectProfile.model_validate(project.profile)
        project_json = json.dumps(
            redact(profile.model_dump(mode="json", exclude_none=True)),
            ensure_ascii=False,
        )
        message = UserMsg(
            name="user",
            content=(
                f"<project>\n{project_json}\n</project>\n\n"
                f"<scheduled-task>\n{schedule.task_snapshot}\n</scheduled-task>"
            ),
        )

        stage = "连接项目环境"
        env = await open_project_environment(
            project.environment_type,
            project.connection_config,
        )

        stage = "执行巡检"
        agent = await load_scheduled_agent(env, profile)
        reply = await agent.reply(message, structured_schema=InspectionResult)

        stage = "生成巡检结果"
        if reply.structured_output is None:
            awaiting = agent.state.has_awaiting_tool_calls(agent.name)
            raise RuntimeError(
                "巡检未产出结构化结果"
                f"（finished_reason={reply.finished_reason}，等待人工介入={awaiting}）"
            )
        result = InspectionResult.model_validate(reply.structured_output)

    except Exception:
        logger.exception("%s失败，fire_id=%s", stage, schedule.fire_id)
        error = f"{stage}失败，请查看服务端日志。"
        result = InspectionResult(
            task=schedule.task_snapshot,
            outcome="unknown",
            failure_reason=error,
            summary="本次巡检未能取得有效结果。",
        )
    finally:
        if env is not None:
            try:
                await env.close()
            except Exception:
                logger.exception("关闭巡检环境失败，fire_id=%s", schedule.fire_id)

    payload = redact(result.model_dump(mode="json", exclude_none=True))

    def save_result() -> None:
        with Session(get_engine()) as session, session.begin():
            fire = session.get(ScheduleFire, schedule.fire_id, with_for_update=True)
            if fire is None or fire.session_id != run.trigger.session_id:
                raise ValueError("巡检触发记录与当前会话不匹配")
            if fire.turn_id is not None and fire.turn_id != run.turn.id:
                raise ValueError("巡检触发记录与当前轮次不匹配")
            if fire.status == "completed" and fire.turn_id == run.turn.id:
                return
            if fire.status not in ("pending", "enqueued"):
                raise ValueError(f"巡检触发状态无法回写: {fire.status}")

            finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            fire.result = payload
            fire.turn_id = run.turn.id
            fire.status = "completed"
            fire.finished_at = finished_at
            fire.next_delivery_at = None

            if result.outcome == "abnormal":
                project_name = session.scalar(
                    select(Project.name).where(Project.id == project_id)
                )
                session.add(
                    NotificationOutbox(
                        id=str(uuid4()),
                        fire_id=fire.id,
                        destination_key=f"project:{project_id}",
                        payload={
                            "project_name": project_name or "未知项目",
                            "schedule_id": fire.schedule_id,
                            "session_id": run.trigger.session_id,
                            "turn_id": run.turn.id,
                            "result": payload,
                        },
                        available_at=finished_at,
                        created_at=finished_at,
                    )
                )

    await asyncio.to_thread(save_result)
    await finish_turn(store, run, error=error)
