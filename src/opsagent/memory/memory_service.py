"""更新排查事件，提炼诊断方法和有证据依据的修复经验。"""

import asyncio
import json
import logging
import re
from datetime import datetime
from weakref import WeakValueDictionary

from src.opsagent.agent.operation.reflection_agent import EXPERIENCE_PROMPT, INCIDENT_PROMPT, reflect_structured
from src.opsagent.memory.trajectory import build_trajectory
from src.opsagent.repositories import incident_repository, memory_repository
from src.opsagent.schemas.memory import (
    ExperienceDraft, ExperienceSignal, IncidentDraft, IncidentReflection, ReflectedExperience, TroubleshootingIncident,
)
from src.opsagent.schemas.session import ChatTurn
from src.opsagent.session import session_service
from src.opsagent.tools.redaction import redact

logger = logging.getLogger(__name__)
_session_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
_key_pattern = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")


async def build_experience_summaries(project_id: str) -> list[dict[str, str | None]]:
    """组装当前项目经验摘要，保留诊断 Agent 查询详情所需的 ID。"""
    return redact(await memory_repository.list_active_summaries(project_id))


def _incident_payload(incident: TroubleshootingIncident) -> dict:
    fields = (
        "id", "title", "status", "scope_type", "scope_key", "anomaly_key", "summary", "findings",
        "hypotheses", "failed_attempts", "next_steps", "root_cause", "solution",
    )
    return {name: getattr(incident, name) for name in fields}


def _incident_candidate(incident: TroubleshootingIncident) -> dict:
    evidence = {item["ref"]: item["summary"] for item in incident.evidence or [] if item["type"] == "tool_result"}
    signals = list((incident.experience_signals or {}).values())
    root_cause = next((item for item in reversed(signals) if item["kind"] == "root_cause"), None)
    refs = dict.fromkeys([*(root_cause["evidence_refs"] if root_cause else []), *list(evidence)[-8:]])
    return _incident_payload(incident) | {
        "tool_evidence": [{"ref": ref, "summary": redact(evidence[ref])[:600]} for ref in refs if ref in evidence],
    }


def _pending_signal(
    turn: ChatTurn, signal: ExperienceSignal | None, current: dict, previous: dict,
    *, solution: str | None, saved_signals: dict,
) -> dict | None:
    if not signal:
        return None
    refs = list(dict.fromkeys(signal.evidence_refs))
    is_fix_candidate = signal.kind == "fix_candidate"
    available = previous | current if is_fix_candidate else current
    if any(ref not in available or available[ref]["type"] != "tool_result" for ref in refs):
        return None
    if is_fix_candidate:
        if not solution:
            return None
        plan = " ".join(solution.casefold().split())
        if any(
            item["kind"] == "fix_candidate" and " ".join(item["conclusion"].casefold().split()) == plan
            for item in saved_signals.values()
        ):
            return None
    else:
        old_text = {" ".join(item["summary"].casefold().split()) for item in previous.values()}
        if all(" ".join(current[ref]["summary"].casefold().split()) in old_text for ref in refs):
            return None
    return {
        "kind": signal.kind, "conclusion": redact(solution if is_fix_candidate else signal.conclusion),
        "evidence_refs": refs,
        "observed_at": turn.created_at.isoformat(), "processed": False,
    }


def _resolve_experience_evidence(
    evidence_refs: list[str], sources: dict[str, dict[str, str]], signal_refs: list[str],
) -> list[dict[str, str]]:
    refs = list(dict.fromkeys(evidence_refs))
    if any(ref not in sources for ref in refs):
        raise ValueError("经验引用了不在候选范围内的证据")
    if not set(refs).intersection(signal_refs):
        raise ValueError("经验缺少本次信号的证据")
    return [redact(sources[ref]) for ref in refs]


async def _extract_experience(incident: TroubleshootingIncident, signal: dict) -> str | None:
    project_id, scope_type, scope_key = incident.project_id, incident.scope_type, incident.scope_key
    if not (scope_type and scope_key and incident.anomaly_key):
        return None

    # 4.1 同作用域先拿锁，再读取候选，避免两个会话同时为同一种方法新建经验。
    async with memory_repository.lock_experience_scope(project_id, scope_type, scope_key):
        candidates = {item.id: item for item in await memory_repository.find_candidates(
            project_id, scope_type, scope_key, anomaly_key=incident.anomaly_key,
        )}
        # 4.2 把信号证据与近期证据交给经验 Agent，优先复用匹配的经验。
        evidence = {item["ref"]: item for item in incident.evidence or [] if item["type"] == "tool_result"}
        refs = dict.fromkeys([*signal["evidence_refs"], *list(evidence)[-24:]])
        sources = {ref: evidence[ref] for ref in refs}
        result = await reflect_structured(EXPERIENCE_PROMPT, {
            "incident": _incident_payload(incident),
            "signal": {key: signal[key] for key in ("kind", "conclusion", "evidence_refs")},
            "evidence": list(sources.values()),
            "existing_experiences": [
                {field: getattr(item, field) for field in (
                    "id", "anomaly_key", "procedure_key", "title", "steps", "status", "trigger_condition",
                )}
                for item in candidates.values()
            ],
        }, ReflectedExperience)
        if result.action == "skip":
            return None
        if result.draft is None:
            raise ValueError("经验 Agent 缺少经验草稿")

        # 5.1 校验证据引用，从已归档的工具结果组装入库证据。
        selected_evidence = _resolve_experience_evidence(
            result.draft.evidence_refs, sources, signal["evidence_refs"],
        )

        # 5.2 匹配时沿用库里的两个 key，新方法沿用事件 anomaly_key 并检查 procedure_key。
        anomaly_key = incident.anomaly_key
        if result.action == "match":
            matched = candidates.get(result.experience_id or "")
            if matched is None:
                raise ValueError("经验 Agent 返回了无效的候选 ID")
            procedure_key, anomaly_key = matched.procedure_key, matched.anomaly_key or anomaly_key
        else:
            procedure_key = (result.procedure_key or "").lower()
            if not _key_pattern.fullmatch(procedure_key):
                raise ValueError("经验 Agent 返回了无效的方法标识")
            if await memory_repository.procedure_exists(project_id, scope_type, scope_key, procedure_key):
                logger.info("新排障经验的方法标识已存在 incident_id=%s", incident.id)
                return None

        # 5.3 证据支持并通过核对的经验标记为 active，其余候选为 pending。
        draft = ExperienceDraft.model_validate(redact(result.draft.model_dump(exclude={"evidence_refs"})) | {
            "scope_type": scope_type, "scope_key": scope_key,
            "anomaly_key": anomaly_key, "evidence": selected_evidence,
        })
        verified = result.verified and signal["kind"] != "fix_candidate"
        saved = await memory_repository.upsert_experience(
            project_id, procedure_key, draft,
            verified_at=datetime.fromisoformat(signal["observed_at"]) if verified else None,
        )
        return saved.anomaly_key


async def reflect_memory(project_id: str, session_id: str, turn_id: str) -> None:
    # 1. 同会话按顺序归档和总结，重复执行时读取已保存的事件。
    async with _session_locks.setdefault((project_id, session_id), asyncio.Lock()):
        incident = await incident_repository.get_for_turn(project_id, session_id, turn_id)
        if incident is None:
            # 1.1 从 Redis 读取本轮，提取问题、工具结果和答复。
            history = await session_service.load_session_state(project_id, session_id) or {}
            archived = next((turn for turn in history.get("chat_turns", []) if turn["id"] == turn_id), None)
            if archived is None:
                logger.warning("排查总结找不到轮次归档 project_id=%s session_id=%s turn_id=%s",
                               project_id, session_id, turn_id)
                return
            turn = ChatTurn.model_validate(archived)
            if not turn.events or turn.events[-1].name != "done":
                return
            trajectory, sources = build_trajectory(turn)

            # 2. 查本会话的累计事件，并给出本项目已有的异常标识。
            # 2.1 Agent 判断新建或续查，同时给出可能值得提炼的经验信号。
            candidates = {item.id: item for item in await incident_repository.list_session(project_id, session_id)}
            anomalies = await incident_repository.list_anomalies(project_id)
            keys = [key for key in anomalies if _key_pattern.fullmatch(key)]
            decision = await reflect_structured(
                INCIDENT_PROMPT + "\n项目已有的异常标识\n" + json.dumps(keys),
                {"trajectory": trajectory, "incidents": [_incident_candidate(item) for item in candidates.values()],
                 "anomaly_examples": anomalies},
                IncidentReflection,
            )
            if decision.action in ("skip", "defer"):
                return
            previous = candidates.get(decision.incident_id or "") if decision.action == "update" else None
            if decision.draft is None or (decision.action == "update" and previous is None):
                raise ValueError("事件 Agent 缺少摘要或引用了无效的事件")

            # 3. 保存累计事件，新信号和事件在同一个事务中提交。
            # 3.1 已识别的异常沿用原 key，新事件可复用项目 key 或建议新 key。
            draft = IncidentDraft.model_validate(redact(decision.draft.model_dump()))
            key = draft.anomaly_key.lower() if draft.anomaly_key else ""
            anomaly_key = (previous.anomaly_key if previous else None) or (
                key if _key_pattern.fullmatch(key) else None
            )
            draft = draft.model_copy(update={"anomaly_key": anomaly_key})
            # 3.2 候选修复可以复用已有诊断证据，其余信号要求本轮的新工具证据。
            old = {item["ref"]: item for item in (previous.evidence or [])} if previous else {}
            if any(ref not in sources for ref in draft.evidence_refs):
                raise ValueError("事件 Agent 引用了无法定位的证据")
            current = {ref: sources[ref] for ref in draft.evidence_refs}
            signal = _pending_signal(
                turn, decision.experience_signal, current, old,
                solution=draft.solution, saved_signals=(previous.experience_signals or {}) if previous else {},
            )
            incident = await incident_repository.save_turn(
                project_id, session_id, turn_id, draft, list((old | current).values()), previous, signal,
            )

        # 4. 仅处理本轮的新信号。无信号、证据重复或已处理时直接结束。
        signal = (incident.experience_signals or {}).get(turn_id)
        if not signal or signal["processed"]:
            return
        # 5. 提炼经验，校验证据后按候选 ID 去重入库。
        anomaly_key = await _extract_experience(incident, signal)
        # 6. 成功写入或明确跳过后标记已处理。异常会保留信号供同轮重试。
        await incident_repository.complete_signal(incident, turn_id, anomaly_key)



