"""Redis state transitions for one active diagnostic turn per session."""

import json
from datetime import datetime, timezone
from typing import Literal, TypeGuard, overload
from uuid import uuid4

from agentscope.tool import AskUserParams
from redis.asyncio import Redis

from src.opsagent.schemas.chat import ApprovalInput, ChatConflict, ExternalInput
from src.opsagent.schemas.session import (
    ApprovalRecord, ChatEvent, ChatTurn, EnqueueReceipt, ExternalAnswer, ExternalCallAnswer,
    ExternalRecord, ScheduledInspection, SessionKey, SessionRun, Trigger,
)

HISTORY_PREFIX = "opsagent:session:"
RETENTION_SECONDS = 7 * 24 * 3600
REPLAY_MAX_EVENTS = 4096
_DUE = "opsagent:runtime:due"
_RUNNING = "opsagent:runtime:running"


def _member(key: SessionKey) -> str:
    return json.dumps(key, ensure_ascii=False, separators=(",", ":"))


def _key(member: str) -> SessionKey:
    project_id, session_id = json.loads(member)
    return project_id, session_id


def _run_key(key: SessionKey) -> str:
    return f"opsagent:runtime:run:{_member(key)}"


def _stream_key(key: SessionKey) -> str:
    return f"opsagent:runtime:events:{_member(key)}"


def history_key(key: SessionKey) -> str:
    project_id, session_id = key
    if ":" in project_id:
        return f"opsagent:runtime:history:{_member(key)}"
    return f"{HISTORY_PREFIX}{project_id}:{session_id}"


def _parse_run(raw: str | None) -> SessionRun | None:
    return SessionRun.model_validate_json(raw) if raw is not None else None


def _parse_history(raw: str | None) -> dict:
    history = json.loads(raw) if raw else {}
    return history if "chat_turns" in history else {}


async def _cursor(redis: Redis, key: SessionKey) -> int:
    entries = await redis.xrevrange(_stream_key(key), count=1)
    return int(entries[0][0].split("-")[0]) if entries else 0


def _event_entries(entries: list) -> list[ChatEvent]:
    return [ChatEvent.model_validate_json(fields["event"]) for _, fields in entries]


def _write_event(pipe, key: SessionKey, event: ChatEvent) -> None:
    pipe.xadd(_stream_key(key), {"event": event.model_dump_json()}, id=f"{event.id}-0")


def _matches(current: SessionRun | None, expected: SessionRun) -> TypeGuard[SessionRun]:
    return (
        current is not None
        and current.phase == "running"
        and current.trigger.id == expected.trigger.id
        and current.turn.id == expected.turn.id
    )


def _external_answers(record: ExternalRecord, submission: ExternalInput) -> list[ExternalCallAnswer]:
    groups = {group.call_id: group.answers for group in submission.answers}
    conflict = "答复与当前提问不匹配，请检查每道题的选项或补充内容。"
    if len(groups) != len(submission.answers) or groups.keys() != {call.id for call in record.calls}:
        raise ChatConflict(conflict)

    result = []
    for call in record.calls:
        if call.name != "AskUser":
            raise ChatConflict("当前外部调用类型不支持提交用户答复。")
        questions = AskUserParams.model_validate_json(call.input).questions
        group = groups[call.id]
        answers = {answer.question: answer for answer in group}
        if len(answers) != len(group) or answers.keys() != {question.question for question in questions}:
            raise ChatConflict(conflict)
        ordered = []
        for question in questions:
            answer = answers[question.question]
            labels = set(answer.selected)
            other = (answer.other or "").strip()
            if (
                len(labels) != len(answer.selected)
                or not labels <= {option.label for option in question.options}
                or (not question.multi_select and len(labels) > 1)
                or bool(labels) == bool(other)
            ):
                raise ChatConflict(conflict)
            ordered.append(ExternalAnswer(question=question.question, selected=answer.selected, other=other or None))
        result.append(ExternalCallAnswer(call_id=call.id, answers=ordered))
    return result


class SessionStore:
    """
        会话运行时存储：用 Redis 管理"同一会话同一时刻只允许一轮诊断"的状态机。

        涉及的关键数据：
        - run 键：当前诊断轮的阶段、触发器、Agent 快照、待审批信息
        - 事件流 Stream：按自增序号追加本轮事件，供 SSE 回放与历史汇总
        - due 有序集合：到期可被调度的会话（新消息提交、审批恢复、审批超时兜底）
        - running 集合：正在执行中的会话，用于进程重启后识别并收敛中断状态
        - history 键：轮次结束后的历史归档（chat_turns），保留 7 天

        阶段流转：queued -> running -> waiting_approval -> running ... -> 结束
        所有写操作都通过 redis.transaction 在单个事务内完成，保证状态与事件写入的原子性。
    """

    def __init__(self, redis: Redis):
        self.redis = redis

    @overload
    async def enqueue_message(self, key: SessionKey, question: str) -> int: ...

    @overload
    async def enqueue_message(
        self, key: SessionKey, question: str, *, source: Literal["scheduled"],
        fire_id: str, task_snapshot: str,
    ) -> EnqueueReceipt: ...

    async def enqueue_message(
        self, key: SessionKey, question: str, *, source: Literal["user", "scheduled"] = "user",
        fire_id: str | None = None, task_snapshot: str | None = None,
    ) -> int | EnqueueReceipt:
        """普通消息返回事件游标，定时消息按 fire_id 返回可重试的入队回执。"""
        scheduled = None
        receipt_key = None
        if source == "scheduled":
            if not fire_id or not task_snapshot or not task_snapshot.strip():
                raise ValueError("定时入队需要 fire_id 和任务描述快照")
            scheduled = ScheduledInspection(fire_id=fire_id, task_snapshot=task_snapshot)
            # 每个 fire 一条回执键：重投时先查它，命中直接返回原回执，实现幂等 保存EnqueueReceipt
            receipt_key = f"opsagent:runtime:schedule-receipt:{fire_id}"

        # 事务回调：pipe 由 redis.transaction 创建并以 WATCH 模式传入。
        # 回调内 multi() 之前的读命令会立即执行并返回真实结果，
        # multi() 之后的写命令先缓冲，等回调返回后由 transaction 统一 EXEC；
        # 期间被 WATCH 的键一旦被其他客户端改动，EXEC 失败并自动重跑整个回调。
        async def accept(pipe):
            # 回执独立于 run 和历史保留期，轮次结束后补投仍返回原回执。
            if receipt_key is not None:
                # 定时入队先查回执：该 fire 已成功入队过（含上次入队成功但回写 MySQL 前崩溃的场景），
                # 直接返回原回执，不再创建新轮次，保证重投/补投不产生重复会话
                raw_receipt = await pipe.get(receipt_key)
                if raw_receipt is not None:
                    receipt = EnqueueReceipt.model_validate_json(raw_receipt)
                    # 回执归属校验：fire 绑定的会话必须与本次请求一致，
                    # 防止 fire_id 被错配到其他会话后静默串数据
                    if (receipt.project_id, receipt.session_id) != key:
                        raise ChatConflict("该定时触发已绑定其他会话。")
                    return receipt
            # 1. 单轮串行校验：run 键存在说明该会话已有轮次（排队/执行/等审批），直接拒绝
            if await pipe.exists(_run_key(key)):
                raise ChatConflict("此会话已有诊断在进行中。")
            # 2. 读取事件流当前最新游标，作为本轮事件起点，本轮事件从 after+1 开始编号
            after = await _cursor(pipe, key)
            # 3. 构造本轮对话记录与运行记录，初始阶段为 queued（等待调度器认领）
            now = datetime.now(timezone.utc)
            turn = ChatTurn(id=str(uuid4()), question=question, created_at=now)
            run = SessionRun(
                trigger=self._trigger(key, turn.id, "message"), turn=turn, after=after, scheduled=scheduled,
            )
            # 4. 进入事务模式：以下命令不再立即执行，而是缓冲到 EXEC 时一次性提交
            pipe.multi()
            # 4.1 写入 run 状态，作为该会话"有轮次进行中"的标记
            pipe.set(_run_key(key), run.model_dump_json())
            # 4.2 清除事件流上的过期时间：历史轮次结束时会设置 TTL，
            #     本轮复用同一条事件流，需先取消过期避免执行途中被 Redis 清理
            pipe.persist(_stream_key(key))
            # 4.3 以当前时间戳作为 score 写入 due 有序集合，
            #     调度器扫描 due 时即可发现并认领这个待执行会话
            pipe.zadd(_DUE, {_member(key): now.timestamp()})
            # 普通用户消息只需返回事件游标，无回执概念
            if receipt_key is None:
                return after
            # 首次定时入队：回执与 run、due 在同一事务写入，要么一起成功要么一起失败，
            # 不会出现"入队成功但回执丢失"导致重投时重复建轮次
            receipt = EnqueueReceipt(project_id=key[0], session_id=key[1], turn_id=turn.id, after=after)
            pipe.set(receipt_key, receipt.model_dump_json())
            return receipt

        watched_keys = [_run_key(key), _stream_key(key)]
        if receipt_key is not None:
            # 回执键一并 WATCH：并发重投时若其他实例已写入回执，
            # EXEC 失败自动重试，重试后命中上面的回执分支直接返回，而不是重复建轮次
            watched_keys.append(receipt_key)
        return await self.redis.transaction(accept, *watched_keys, value_from_callable=True)

    async def enqueue_resume(self, key: SessionKey, input: ApprovalInput | ExternalInput) -> int:
        """提交人工审批结果，校验通过后把该轮改回待调度以继续执行。

        参数:
            key: (project_id, session_id) 组合键
            decision: 前端传来的审批结论，含 approval_id 与 confirmed
        返回:
            本轮事件最新游标，前端可从该位置继续回放（会收到 USER_CONFIRM_RESULT 事件）
        异常:
            审批不存在、已处理、ID 不匹配或已过期时抛 ChatConflict（HTTP 409）。
        """
        # 事务回调：WATCH run 与事件流，保证状态切换与确认事件写入原子完成
        async def accept(pipe):
            run = _parse_run(await pipe.get(_run_key(key)))
            now = datetime.now(timezone.utc)
            after = await _cursor(pipe, key)
            if isinstance(input,ApprovalInput):
                # 取出当前待审批记录：只有处于 waiting_approval 阶段的 run 才有 approval
                approval = run.approval if run is not None and run.phase == "waiting_approval" else None
                # 三重校验，任一不满足都拒绝，避免重复提交/过期审批被放行：
                #   1) approval 为 None：轮次不存在、已结束，或阶段不对（已被处理）
                #   2) approval.id 不匹配：前端弹窗对应的审批已不是当前轮的审批
                #   3) 已到过期时间：审批超时，应走 claim 的超时恢复分支而非人工提交
                if approval is None or approval.id != input.approval_id or now >= approval.expires_at:
                    raise ChatConflict("该审批已处理或失效。")
                # 替换为 resume 触发器并带上用户结论，让调度器恢复时按"同意/拒绝"继续
                run.trigger = self._trigger(key, run.turn.id, "resume", input.confirmed)
                # 切回 queued，等待调度器认领后重新进入 running
                run.phase = "queued"
                # 构造 USER_CONFIRM_RESULT 事件：本次决策对所有待人工确认的工具调用统一生效
                event = ChatEvent(id=str(after + 1), name="USER_CONFIRM_RESULT", data={
                    "approval_id": approval.id,
                    "reply_id": approval.reply_id,
                    "confirm_results": [
                        {"tool_call_id": call.id, "confirmed": input.confirmed}
                        for call in approval.human_calls
                    ],
                })
            else:
                # 外部请求：阶段、ID、过期、重复提交四重校验
                external = run.external if run is not None and run.phase == "waiting_external" else None
                if external is None or external.id != input.external_id or now >= external.expires_at:
                    raise ChatConflict("该提问已处理或失效。")
                if external.answers is not None:
                    raise ChatConflict("该提问已提交。")
                answers = _external_answers(external, input)
                external.answers = answers
                run.trigger = self._trigger(
                    key, run.turn.id, "external", external_id=external.id,
                )
                run.phase = "queued"  # 历史/前端可读的事件，和 USER_CONFIRM_RESULT 对称
                event = ChatEvent(id=str(after + 1), name="EXTERNAL_EXECUTION_RESULT", data={
                    "external_id": external.id,
                    "reply_id": external.reply_id,
                    "answers": [group.model_dump() for group in answers],
                })
            # 进入事务模式：事件与状态必须一起提交，避免前端先收到确认结果却读不到更新后的状态
            pipe.multi()
            # 先写确认事件，前端会据此关闭审批弹窗并展示结果
            _write_event(pipe, key, event)
            # 再回写 run（含新触发器与 queued 阶段）
            pipe.set(_run_key(key), run.model_dump_json())
            # 以当前时间重新写入 due 集合，覆盖之前按过期时间设的 score，
            # 让调度器立即把它当作可执行任务认领
            pipe.zadd(_DUE, {_member(key): now.timestamp()})
            # 返回最新游标，提交接口会把它作为 after 返回给前端
            return after

        # WATCH run 键与事件流：任一被并发改动都会触发 WatchError 并重试整个回调
        return await self.redis.transaction(accept, _run_key(key), _stream_key(key), value_from_callable=True)

    @staticmethod
    def _trigger(
        key: SessionKey, turn_id: str, kind: Literal["message", "resume","external"], confirmed: bool | None = None,external_id: str | None = None
    ) -> Trigger:
        """构造触发器；kind 区分普通消息触发与审批恢复触发"""
        return Trigger(
            id=str(uuid4()), kind=kind, project_id=key[0], session_id=key[1],
            turn_id=turn_id, confirmed=confirmed,external_id = external_id,
        )

    async def due_sessions(self) -> list[SessionKey]:
        """取出所有已到期（score <= 当前时间）的会话，供调度器扫描认领"""
        members = await self.redis.zrangebyscore(_DUE, "-inf", datetime.now(timezone.utc).timestamp())
        return [_key(member) for member in members]

    async def running_sessions(self) -> list[SessionKey]:
        """取出当前标记为运行中的会话，供进程重启时识别中断的任务"""
        return [_key(member) for member in await self.redis.smembers(_RUNNING)]

    async def claim(self, key: SessionKey) -> SessionRun | None:
        """原子认领一个到期会话：成功则把轮次置为 running 并登记到 running 集合。

        参数:
            key: (project_id, session_id) 组合键
        返回:
            认领成功返回更新后的 SessionRun，调用方据此拉起执行任务；
            返回 None 表示本次无需执行，调用方应跳过。
        并发保证:
            通过 WATCH run 键 + MULTI/EXEC 实现"检查并置位"的原子性；
            多个调度者同时认领同一会话时只有一个能成功，其余会在重试后读到 running。
        """

        # 事务回调：pipe 由 redis.transaction 传入，处于 WATCH 模式。
        # multi() 之前的读命令立即执行，multi() 之后的写命令缓冲到 EXEC 统一提交。
        async def claim_due(pipe):
            # 读取当前轮次状态（WATCH 模式下 get 会立刻返回真实值）
            run = _parse_run(await pipe.get(_run_key(key)))

            # 情况一：轮次已被删除（上一轮已正常结束）或已被其他调度者认领为 running。
            # 这类 due 记录是扫描与状态更新之间残留的脏数据，顺手清理后放弃认领
            if run is None or run.phase == "running":
                # 进入事务模式后从 due 集合移除残留成员
                pipe.multi()
                pipe.zrem(_DUE, _member(key))
                return None

            # 情况二：轮次正处于等待人工审批阶段
            if run.phase == "waiting_approval":
                # 审批信息缺失（脏数据）或审批尚未到期：保持等待，不认领
                if run.approval is None or run.approval.expires_at > datetime.now(timezone.utc):
                    return None
                # 审批已超时：自动把触发器切换为 resume 继续执行，
                # 由 Agent 恢复时按"审批超时"处理（confirmed 为 None）
                run.trigger = self._trigger(key, run.turn.id, "resume")
            # 情况三：waiting_external
            if run.phase == "waiting_external":
                if run.external is None or run.external.expires_at > datetime.now(timezone.utc):
                    return None
                # 超时：切 external 触发器但答案仍为 None，由 run_session 识别并错误终态结束
                run.trigger = self._trigger(key, run.turn.id, "external", external_id=run.external.id)
            # 情况四：queued（新消息入队或审批恢复）正常认领，
            # 标记为 running 表示该轮次已被当前调度者接管
            run.phase = "running"
            # 进入事务模式：以下三个写操作在 EXEC 时原子提交
            pipe.multi()
            # 回写 run 状态（包含可能被替换成 resume 的触发器）
            pipe.set(_run_key(key), run.model_dump_json())
            # 从 due 集合移除，表示该会话不再等待调度
            pipe.zrem(_DUE, _member(key))
            # 登记到 running 集合，供进程重启后识别中断任务
            pipe.sadd(_RUNNING, _member(key))
            # 返回认领到的轮次，调用方据此创建执行任务
            return run

        # 只 WATCH run 键：本方法只读写轮次状态，不涉及事件流
        return await self.redis.transaction(claim_due, _run_key(key), value_from_callable=True)

    async def get_run(self, key: SessionKey) -> SessionRun | None:
        """读取当前诊断轮状态，不存在时返回 None"""
        return _parse_run(await self.redis.get(_run_key(key)))

    async def append_event(self, run: SessionRun, name: str, data: dict) -> None:
        """追加一条运行期事件到事件流"""
        key = run.trigger.key

        async def append(pipe):
            # 执行权校验：触发器与轮次 ID 必须仍匹配且处于 running，避免过期任务写入
            if not _matches(_parse_run(await pipe.get(_run_key(key))), run):
                raise RuntimeError("诊断轮次已失去执行权")
            seq = await _cursor(pipe, key) + 1
            pipe.multi()
            _write_event(pipe, key, ChatEvent(id=str(seq), name=name, data=data))

        await self.redis.transaction(append, _run_key(key), _stream_key(key))

    async def park(
            self,
            run: SessionRun,
            state: dict,
            record: ApprovalRecord | ExternalRecord,
            data: dict,
    ) -> None:
        """把本轮挂起为人工介入等待（工具审批或外部执行），保存 Agent 快照并发出对应事件。

        挂起后本轮让出执行权：
          - 审批记录：等 enqueue_resume（人工决策）或 claim（审批超时）
          - 外部记录：等 enqueue_resume（用户回答）或 claim（提问超时）

        参数:
            run: 当前正在执行的轮次（用于执行权校验）
            state: agent.state 的完整快照，恢复时据此重建 Agent
            record: 待人工处理记录，按具体类型决定挂起阶段与事件
            data: 推送给前端的事件载荷
        """
        key = run.trigger.key

        # 按记录类型确定阶段、要写入的 run 字段与对外事件名
        if isinstance(record, ApprovalRecord):
            phase: Literal["waiting_approval", "waiting_external"] = "waiting_approval"
            event_name = "REQUIRE_USER_CONFIRM"
        else:
            phase = "waiting_external"
            event_name = "REQUIRE_EXTERNAL_EXECUTION"

        # 事务回调：WATCH run 与事件流，保证状态变更与事件写入原子完成
        async def pause(pipe):
            current = _parse_run(await pipe.get(_run_key(key)))
            # 执行权校验：必须由持有当前 trigger.id 且 phase 仍为 running 的任务挂起，
            # 防止过期/重复的写入把状态改乱
            if not _matches(current, run):
                raise RuntimeError("诊断轮次已失去执行权")
            # 计算待写入事件的游标序号，保证事件流序号连续递增
            seq = await _cursor(pipe, key) + 1
            # 切换到对应的等待阶段并保存快照与待处理记录
            current.phase = phase
            current.agent_state = state
            if isinstance(record, ApprovalRecord):
                current.approval = record
            else:
                current.external = record
            # 进入事务模式，以下写操作在 EXEC 时原子提交
            pipe.multi()
            # 回写 run 状态（包含快照与待处理记录，供后续恢复使用）
            pipe.set(_run_key(key), current.model_dump_json())
            # 审批写 REQUIRE_USER_CONFIRM，外部执行写 REQUIRE_EXTERNAL_EXECUTION
            _write_event(pipe, key, ChatEvent(id=str(seq), name=event_name, data=data))
            # 从 running 集合移除：调度器不再把它当成在跑任务，避免中断恢复误杀
            pipe.srem(_RUNNING, _member(key))
            # 以记录的过期时间作为 score 放入 due 集合：
            #   - 用户按时提交 → enqueue_resume 重新入队（score 更新为当前时间）
            #   - 超时未操作 → 调度器扫描 due 时由 claim 走对应的超时分支
            pipe.zadd(_DUE, {_member(key): record.expires_at.timestamp()})

        # WATCH run 键与事件流：任一被改动都会触发 WatchError 并重试整个回调
        await self.redis.transaction(pause, _run_key(key), _stream_key(key))

    async def finish(self, run: SessionRun, state: dict | None, error: str | None) -> datetime | None:
        """结束本轮诊断：汇总本轮事件、写入终态、归档历史并清理所有运行状态。

        这是每轮对话的统一结算入口（正常结束、异常兜底、审批超时都走这里），幂等：
        若执行权校验失败说明本轮已被其他流程结束，直接返回 None，不重复归档。

        参数:
            run: 本轮运行记录（用于执行权校验与归档轮次元数据）
            state: 正常完成时的 Agent 状态快照；为 None 表示异常结束，保留原历史状态不更新
            error: 错误信息；有值时终态事件记为 chat_error，否则记为 done
        返回:
            完成时间戳；若本轮已被结束则返回 None
        """
        key = run.trigger.key
        history = history_key(key)

        # 事务回调：WATCH run 键、事件流、history 键，保证归档与清理原子完成
        async def archive(pipe):
            # 执行权校验：触发器/轮次不匹配或已非 running，说明本轮已被别处结束，
            # 直接跳过，避免重复归档把已完成的轮次再追加一遍
            if not _matches(_parse_run(await pipe.get(_run_key(key))), run):
                return None
            # 读取本轮（after 游标之后）产生的所有事件，用于归档与计算终态序号
            events = await self._turn_events(pipe, run)
            # 读取已归档的历史，chat_turns 会在其基础上追加本轮
            stored = _parse_history(await pipe.get(history))
            completed_at = datetime.now(timezone.utc)
            # 终态事件序号：本轮有事件则接在最后一条之后；没有事件则接在起始游标之后
            seq = int(events[-1].id) if events else run.after
            # 终态事件：有错误记 chat_error（带 message），否则记 done
            terminal = ChatEvent(
                id=str(seq + 1), name="chat_error" if error else "done",
                data={"message": error} if error else {},
            )
            # 把本轮事件与终态拼成完整轮次，作为历史存档的一项
            turn = run.turn.model_copy(update={"events": [*events, terminal]})
            # 归档状态：正常完成用新 state 覆盖（推进 Agent 状态供下一轮使用）；
            # 异常结束 state 为 None，保留 stored 中已有的状态，避免把脏快照写进去
            archive_state = {
                **(stored if state is None else state),
                "session_id": key[1],
                "chat_turns": [*stored.get("chat_turns", []), turn.model_dump(mode="json")],
                "chat_updated_at": completed_at.isoformat(),
            }
            # 进入事务模式，以下写操作在 EXEC 时原子提交
            pipe.multi()
            # 1. 归档完整历史（含 Agent 状态 + 所有轮次），保留 7 天
            pipe.set(history, json.dumps(archive_state, ensure_ascii=False), ex=RETENTION_SECONDS)
            # 2. 终态事件也写一份到事件流，供实时 SSE 推送与断线回放
            #    （先落库再由上层广播，避免前端收到完成通知却读不到对应历史）
            _write_event(pipe, key, terminal)
            # 3. 裁剪事件流：保留长度不小于 max(回放上限, 本轮事件数+1)，
            #    保证本轮完整可回放，同时不无限增长；approximate=False 精确裁剪
            pipe.xtrim(_stream_key(key), maxlen=max(REPLAY_MAX_EVENTS, len(events) + 1), approximate=False)
            # 4. 给事件流设 7 天过期，结束后不再 persist
            pipe.expire(_stream_key(key), RETENTION_SECONDS)
            # 5. 删除 run 键 → 会话释放，下一条消息可正常 enqueue
            pipe.delete(_run_key(key))
            # 6. 从 running 集合移除
            pipe.srem(_RUNNING, _member(key))
            # 7. 兜底清理 due 集合中的残留成员
            pipe.zrem(_DUE, _member(key))
            return completed_at

        # WATCH run 键、事件流、history 键：任一被并发改动都会触发 WatchError 并重试
        return await self.redis.transaction(
            archive, _run_key(key), _stream_key(key), history, value_from_callable=True,
        )

    @staticmethod
    async def _turn_events(redis: Redis, run: SessionRun) -> list[ChatEvent]:
        """读取本轮游标之后产生的事件"""
        return _event_entries(await redis.xrange(_stream_key(run.trigger.key), min=f"{run.after + 1}-0"))

    async def detail(self, key: SessionKey) -> tuple[dict, ChatTurn | None, int]:
        """读取会话详情：返回历史归档、进行中的轮次（含事件）以及最新游标"""
        async def read(pipe):
            run = _parse_run(await pipe.get(_run_key(key)))
            stored = _parse_history(await pipe.get(history_key(key)))
            # 没有进行中的轮次时，只返回历史归档，游标为 0
            if run is None:
                return stored, None, 0
            events = await self._turn_events(pipe, run)
            after = int(events[-1].id) if events else run.after
            return stored, run.turn.model_copy(update={"events": events}), after

        return await self.redis.transaction(read, _run_key(key), value_from_callable=True)

    async def read_events(self, key: SessionKey, after: int, block_ms: int) -> list[ChatEvent]:
        """从指定游标之后阻塞读取事件，供 SSE 推流使用"""
        streams = await self.redis.xread({_stream_key(key): f"{after}-0"}, count=128, block=block_ms)
        return _event_entries(streams[0][1]) if streams else []

    async def cursor(self, key: SessionKey) -> int:
        """返回事件流当前最新游标，无事件时为 0"""
        return await _cursor(self.redis, key)
