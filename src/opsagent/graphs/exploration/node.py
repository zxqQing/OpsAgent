import asyncio
import json
import platform
from collections.abc import Callable
from contextlib import suppress
from contextvars import Context
from pathlib import Path
from time import perf_counter
from typing import Literal, cast
from uuid import uuid4

from langchain.agents.structured_output import StructuredOutputError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, message_to_dict
from langchain_core.runnables import Runnable, RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from openai import APIConnectionError
from pydantic import BaseModel, ValidationError

from src.opsagent.agent.exploration.planner import DiscoveryPlan, get_planner_agent
from src.opsagent.agent.exploration.reviewer_agent import ReviewResult, get_reviewer_agent
from src.opsagent.agent.exploration.service_agent import ServiceDiscoveryResult, get_service_agent
from src.opsagent.agent.exploration.source_agent import SourceDiscoveryResult, get_source_agent
from src.opsagent.agent.exploration.output_diagnostics import print_rejected_output
from src.opsagent.graphs.exploration.agent_history import AgentOutputCapture, AgentRun
from src.opsagent.graphs.exploration.context import DiscoveryContext
from src.opsagent.graphs.exploration.profile_merge import build_project_profile, merge_discovery_results
from src.opsagent.graphs.exploration.runtime_inventory import collect_runtime_inventory, scoped_runtime_tools
from src.opsagent.graphs.exploration.state import AgentState
from src.opsagent.prompt.UserPrompt import EXPLORATION_USER_PROMPT
from src.opsagent.repositories import project_repository
from src.opsagent.schemas.profile import ProfileIssue, ProjectProfile
from src.opsagent.schemas.project import SourceConfigRequest
from src.opsagent.tools.environment import Environment, LocalEnvironment, open_project_environment
from src.opsagent.tools.file_tools import build_file_tools
from src.opsagent.tools.host import inspect_available_tools, inspect_host
from src.opsagent.tools.source_checkout import SourcePreparationError, prepare_source


class AgentOutputValidationError(RuntimeError):
    """Agent 返回的内容无法通过预期的结构化输出校验。"""


MAX_DISCOVERY_ROUNDS = 2
AGENT_PROGRESS_INTERVAL = 15
MISSING_VALUES = {None, "", "unknown", "未知"}


def _print_discovery_progress(state: AgentState, message: str, *, started_at: float | None = None) -> None:
    if started_at is not None:
        message += f"，耗时 {perf_counter() - started_at:.2f} 秒"
    print(f"[discovery {state['discovery_id']}] {message}", flush=True)


async def load_project_node(state: AgentState) -> dict:
    """加载项目配置，为后续环境发现节点准备输入。"""
    started_at = perf_counter()
    _print_discovery_progress(state, "正在加载项目配置")
    project = await project_repository.get_by_id(state["project_id"])
    if project is None:
        raise ValueError(f"项目不存在: {state['project_id']}")
    source = SourceConfigRequest.model_validate({
        key: value for key, value in project.source_config.items() if key != "git_token"
    }) if project.source_config else None
    source_kind = source.kind if source else "未配置"
    _print_discovery_progress(state, f"项目配置已加载，部署环境 {project.environment_type}，源码 {source_kind}", started_at=started_at)
    return {
        "environment_type": project.environment_type,
        "project_path": project.project_path,
        "connection_config": project.connection_config,
        "source_config": source,
        "git_url": source.git_url if source else None,
        "git_ref": (source.ref or "HEAD") if source and source.kind == "git" else None,
        "git_commit": None,
        "source_root": None,
        "source_status": "NOT_CONFIGURED",
        "source_note": None,
        "status": "RUNNING",
    }

async def _open_environment(state: AgentState, runtime: Runtime[DiscoveryContext]) -> Environment:
    credentials = runtime.context or {}
    return await open_project_environment(
        state["environment_type"], state.get("connection_config"),
        ssh_password=credentials.get("ssh_password"), ssh_private_key=credentials.get("ssh_private_key"),
    )


async def connect_environment_node(
    state: AgentState, runtime: Runtime[DiscoveryContext]
) -> dict:
    """建立本次运行使用的连接，并验证基础命令可用。"""
    started_at = perf_counter()
    _print_discovery_progress(state, "正在连接并验证目标环境")
    if state["environment_type"] == "LOCAL":
        project_path = state.get("project_path")
        if not project_path or not Path(project_path).is_dir():
            raise FileNotFoundError(f"本地项目目录不存在: {project_path}")

    context = runtime.context
    if context is None:
        raise RuntimeError("环境发现图运行缺少连接上下文")
    if context.get("environment") is None:
        context["environment"] = await _open_environment(state, runtime)

    result = await get_environment(runtime).run("hostname")
    if result.exit_code != 0:
        raise RuntimeError("目标环境无法执行 hostname 命令")
    _print_discovery_progress(state, "目标环境连接已验证", started_at=started_at)
    return {"permissions": {"connection_verified": True}}


def get_environment(runtime: Runtime[DiscoveryContext]) -> Environment:
    """获取 connect_environment_node 为本次图运行建立的环境。"""
    environment = (runtime.context or {}).get("environment")
    if environment is None:
        raise RuntimeError("本次图运行尚未建立环境连接")
    return cast(Environment, environment)


async def scan_host_node(
    state: AgentState, runtime: Runtime[DiscoveryContext]
) -> dict:
    """扫描目标主机的操作系统和可用工具。"""
    started_at = perf_counter()
    _print_discovery_progress(state, "正在扫描主机和工具")
    environment = get_environment(runtime)
    host = await inspect_host(environment)
    tools = await inspect_available_tools(environment, host["os"])
    _print_discovery_progress(state, "主机和工具扫描完成", started_at=started_at)
    return {"host_info": [host], "available_tools": tools}


async def prepare_source_node(state: AgentState, runtime: Runtime[DiscoveryContext]) -> dict:
    config = state.get("source_config")
    if config is None:
        return {}
    started_at = perf_counter()
    _print_discovery_progress(state, "正在准备 Git 源码" if config.kind == "git" else "正在准备本地源码")
    try:
        token = None
        if config.kind == "git":
            token_started_at = perf_counter()
            _print_discovery_progress(state, "正在读取项目 Git 凭据")
            token = await project_repository.get_git_token(state["project_id"])
            _print_discovery_progress(state, "Git 凭据读取完成", started_at=token_started_at)
        root, commit, note = await prepare_source(
            config, runtime.context["source_resources"], git_token=token,
            progress=lambda message: _print_discovery_progress(state, message),
        )
    except (SourcePreparationError, OSError, TimeoutError) as exc:
        reason = str(exc) if isinstance(exc, SourcePreparationError) else "无法读取源码目录或 Git 操作失败。"
        _print_discovery_progress(state, f"源码准备失败。{reason} 继续检查部署环境", started_at=started_at)
        return {
            "source_status": "FAILED",
            "source_note": reason,
            "errors": [{"operation": "prepare_source", "reason": reason}],
        }
    _print_discovery_progress(state, "源码准备完成", started_at=started_at)
    return {"source_root": str(root), "git_commit": commit, "source_note": note, "source_status": "READY"}


async def _invoke_agent(
    agent: Runnable, template: str, *, result_type: type[BaseModel], capture: AgentOutputCapture,
    thread_id: str, **fields,
) -> dict:
    content = template.format(**{
        name: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        for name, value in fields.items()
    })
    task_message = HumanMessage(content=content, id=str(uuid4()))
    request = {"messages": [task_message]}
    config: RunnableConfig = {"callbacks": [capture], "configurable": {"thread_id": thread_id}}
    last_ai = None
    try:
        # 各 Agent 使用独立会话，避免继承外层图的临时检查点命名空间。
        response = await asyncio.create_task(agent.ainvoke(request, config=config), context=Context())
        messages = response.get("messages", [])
        task_index = next((index for index, message in enumerate(messages) if message.id == task_message.id), -1)
        messages = messages[task_index + 1:]
        output_messages = [
            message_to_dict(message) for message in messages if isinstance(message, (AIMessage, ToolMessage))
        ]
        if output_messages:
            capture.record("agent_messages", output_messages)
        last_ai = next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)
        result = response.get("structured_response")
        if result is None:
            if last_ai is not None and not last_ai.tool_calls:
                answer = last_ai.text.strip()
                if answer.startswith("```json") and answer.endswith("```"):
                    answer = answer.removeprefix("```json").removesuffix("```").strip()
                result = result_type.model_validate_json(answer)
        if not isinstance(result, result_type):
            raise AgentOutputValidationError(f"未返回 {result_type.__name__} 格式的结果")
        output = result.model_dump(mode="json")
        capture.record("structured_output", output)
        return output
    except (StructuredOutputError, ValidationError) as error:
        capture.record_error("agent_error", error)
        print_rejected_output(f"[{thread_id}]", result_type.__name__, error, message=last_ai)
        raise AgentOutputValidationError(f"结果不符合 {result_type.__name__} 格式") from None
    except AgentOutputValidationError as error:
        capture.record_error("agent_error", error)
        print_rejected_output(f"[{thread_id}]", result_type.__name__, error, message=last_ai)
        raise
    except Exception as error:
        capture.record_error("agent_error", error)
        raise


def _target_os(state: AgentState) -> str:
    hosts = state.get("host_info", [])
    if not hosts or not hosts[0].get("os"):
        raise RuntimeError("请先扫描目标主机的操作系统")
    return hosts[0]["os"]


def _file_tools(state: AgentState, environment: Environment) -> list[BaseTool]:
    project_path = state.get("project_path")
    if not project_path:
        return []
    return build_file_tools(environment, project_path, os_name=_target_os(state))


async def _run_agent_task(
    state: AgentState, agent_factory: Callable[[], Runnable], *, agent_name: str, result_type: type[BaseModel], template: str,
    **fields,
) -> tuple[dict, dict | None, str | None]:
    round_no = state["discovery_round"]
    task_ref = {"task_id": f"{agent_name}-{round_no}", "round": round_no}
    capture = AgentOutputCapture(label=f"[discovery {state['discovery_id']}][{agent_name}]")
    history: list[AgentRun] = [{**task_ref, "events": capture.events}]
    update = {f"{agent_name}_history": history}
    started_at = perf_counter()
    action = "探查" if agent_name in {"source", "service"} else {"planner": "规划", "reviewer": "审查"}[agent_name]
    _print_discovery_progress(state, f"[{agent_name}] 开始{action}，第 {round_no} 轮")
    invocation = None
    try:
        invocation = asyncio.create_task(_invoke_agent(
            agent_factory(), template, result_type=result_type, capture=capture,
            thread_id=f"{state['discovery_id']}:{agent_name}", **fields,
        ))
        while not invocation.done():
            done, _ = await asyncio.wait({invocation}, timeout=AGENT_PROGRESS_INTERVAL)
            if not done:
                elapsed = perf_counter() - started_at
                _print_discovery_progress(state, f"[{agent_name}] 第 {round_no} 轮{action}仍在执行，已用 {elapsed:.1f} 秒")
        result = await invocation
    except Exception as error:
        if not capture.events:
            capture.record_error("agent_error", error)
        if isinstance(error, APIConnectionError):
            reason = "连接模型接口失败。"
        elif isinstance(error, AgentOutputValidationError):
            reason = f"输出不符合 {result_type.__name__} 格式。"
        else:
            reason = f"{action}失败（{type(error).__name__}）。"
        _print_discovery_progress(state, f"[{agent_name}] {reason}", started_at=started_at)
        return update, None, reason
    finally:
        if invocation is not None and not invocation.done():
            invocation.cancel()
            with suppress(asyncio.CancelledError):
                await invocation
    _print_discovery_progress(state, f"[{agent_name}] {action}完成，第 {round_no} 轮", started_at=started_at)
    _print_discovery_progress(state, f"[{agent_name}][第 {round_no} 轮输出] {json.dumps(result, ensure_ascii=False)}")
    return update, result, None


async def _run_exploration(
    state: AgentState, agent_factory: Callable[[], Runnable], *, agent_name: str, result_type: type[BaseModel],
    task: dict | str,
) -> dict:
    project_info = {
        "environment_type": state["environment_type"],
        "project_path": state.get("project_path"),
    }
    if agent_name == "source":
        source = state["source_config"]
        project_info = {
            "kind": source.kind if source else None,
            "ref": state.get("git_ref"),
            "commit": state.get("git_commit"),
            "subdir": source.subdir if source else None,
        }
    update, result, reason = await _run_agent_task(
        state, agent_factory, agent_name=agent_name, result_type=result_type, template=EXPLORATION_USER_PROMPT,
        project_info=project_info, host_info=[] if agent_name == "source" else state.get("host_info", []),
        available_tools=[] if agent_name == "source" else state.get("available_tools", []), task=task,
    )
    if result is None:
        update["errors"] = [{"operation": f"discover_{agent_name}", "reason": reason}]
        if agent_name == "source":
            update.update(source_status="FAILED", source_note=reason)
        return update

    if agent_name == "service":
        result = _scope_runtime_result(state, result, cast(dict, task))
        counts = f"业务服务 {len(result['services'])}，运行实例 {len(result['service_instances'])}，中间件 {len(result['middleware'])}"
    else:
        counts = f"源码模块 {len(result['service_modules'])}，源码关联服务 {len(result['service_sources'])}"
        update.update(source_status="READY")
        if state.get("source_status") == "FAILED":
            update["source_note"] = None
    task_ref = {key: update[f"{agent_name}_history"][0][key] for key in ("task_id", "round")}
    update[f"{agent_name}_results"] = [{**task_ref, "result": result}]
    update["errors"] = result["errors"]
    _print_discovery_progress(state, f"[{agent_name}] 第 {task_ref['round']} 轮结果已收集，{counts}，采集错误 {len(result['errors'])} 条")
    return update


async def _observe_runtime(state: AgentState, runtime: Runtime[DiscoveryContext]) -> dict:
    started_at = perf_counter()
    try:
        permissions = await connect_environment_node(state, runtime)
        host = await scan_host_node(state, runtime)
        observations = {**permissions, **host}
    except Exception as error:
        reason = f"无法连接或扫描目标环境（{type(error).__name__}）。"
        _print_discovery_progress(state, f"[planner] {reason}", started_at=started_at)
        return {"errors": [{"operation": "prepare_environment", "reason": reason}]}
    started_at = perf_counter()
    _print_discovery_progress(state, "[planner] 正在核对容器和进程的项目归属")
    try:
        inventory = await collect_runtime_inventory(
            get_environment(runtime), os_name=_target_os({**state, **observations}),
            available_tools=host["available_tools"], project_path=state.get("project_path"),
        )
    except Exception as error:
        reason = f"无法确认项目部署范围（{type(error).__name__}）。"
        _print_discovery_progress(state, f"[planner] {reason}", started_at=started_at)
        return {**observations, "errors": [{"operation": "runtime_scope", "reason": reason}]}
    _print_discovery_progress(
        state, f"[planner] 已确认 {len(inventory['containers'])} 个项目容器、{len(inventory['processes'])} 个项目进程，归属查询问题 {len(inventory['errors'])} 条",
        started_at=started_at,
    )
    return {**observations, "runtime_inventory": inventory, "errors": inventory["errors"]}


async def planner_node(state: AgentState, runtime: Runtime[DiscoveryContext]) -> dict:
    """首轮确定项目归属，第二轮仅规划 Reviewer 确认的缺口。"""
    round_no = state.get("discovery_round", 0) + 1
    started_at = perf_counter()
    _print_discovery_progress(state, f"第 {round_no}/{MAX_DISCOVERY_ROUNDS} 轮开始")
    observed = await _observe_runtime(state, runtime) if round_no == 1 else {}
    planning_state = {**state, **observed, "discovery_round": round_no}
    inventory = planning_state.get("runtime_inventory", {})
    gaps = state.get("review_result", {}).get("supplement", [])
    targets = {(item["kind"], item["target"]) for item in gaps}
    containers = [row for row in inventory.get("containers", []) if round_no == 1 or ("container", row["name"]) in targets]
    processes = [row for row in inventory.get("processes", []) if round_no == 1 or ("process", str(row["pid"])) in targets]
    source_needed = (
        bool(state.get("source_config")) if round_no == 1
        else bool(state.get("source_root")) and ("source", "service_modules") in targets
    )
    source = state.get("source_config")
    history, result, reason = await _run_agent_task(
        planning_state, lambda: get_planner_agent(checkpointer=runtime.context["agent_checkpointer"]),
        agent_name="planner", result_type=DiscoveryPlan,
        template="轮次 {round_no}\n项目 {project}\n已确认的容器 {containers}\n已确认的进程 {processes}\n可补查缺口 {gaps}",
        round_no=round_no, project={
            "path": state.get("project_path"), "environment": state["environment_type"],
            "source": source.kind if source_needed and source else None,
        }, containers=containers, processes=processes, gaps=gaps,
    )
    assigned = (result or {}).get("service") or {}
    names = [row["name"] for row in containers]
    pids = [row["pid"] for row in processes]
    # 采用 Planner 的顺序，补上遗漏的已确认目标。
    planned_names = dict.fromkeys([*(name for name in assigned.get("containers", []) if name in names), *names])
    planned_pids = dict.fromkeys([*(pid for pid in assigned.get("pids", []) if pid in pids), *pids])
    plan = {
        "service": {
            "objective": assigned.get("objective") or (
                "盘点已分配的业务容器、中间件和直接部署进程。" if round_no == 1
                else "补齐已分配容器或进程的基本定位信息。"
            ),
            "containers": list(planned_names), "pids": list(planned_pids),
        } if names or pids else None,
        "source": ((result or {}).get("source") or "识别源码模块、入口、构建文件和声明依赖。") if source_needed else None,
    }
    errors = list(observed.get("errors", []))
    if reason:
        errors.append({"operation": "plan_discovery", "reason": reason})
        _print_discovery_progress(state, "[planner] 已用确认过的项目范围生成备用任务")
    service_dispatch = f"{len(planned_names)} 个容器、{len(planned_pids)} 个进程" if plan["service"] else "跳过"
    source_dispatch = source.kind if plan["source"] and source else "跳过"
    if plan["source"] and round_no > 1:
        source_dispatch = "复用已准备源码"
    _print_discovery_progress(
        state, f"第 {round_no} 轮任务已分派，service {service_dispatch}，source {source_dispatch}", started_at=started_at,
    )
    return {**observed, **history, "discovery_round": round_no, "discovery_plan": plan, "errors": errors}


def _scope_runtime_result(state: AgentState, result: dict, task: dict) -> dict:
    names = set(task["containers"])
    processes = {row["pid"]: row for row in state["runtime_inventory"]["processes"] if row["pid"] in task["pids"]}
    aliases = {}
    previous = merge_discovery_results(state)
    prior_services = {row["instance_id"]: row["service_id"] for row in previous.get("service_instances", [])}
    prior_middleware = {
        container["name"]: row["middleware_id"]
        for row in previous.get("middleware", []) for container in row["containers"]
    }
    instances = []
    for row in result["service_instances"]:
        container = row.get("container")
        if container:
            if container["name"] not in names:
                continue
            identity = f"container:{container['name']}"
        else:
            process = processes.get(row.get("pid"))
            if process is None or row.get("container_id"):
                continue
            identity = f"process:{row['pid']}"
            row = {**row, "workdir": process.get("workdir"), "executable": process.get("executable"),
                   "runtime": row.get("runtime") or process.get("name"), "status": row.get("status") or process.get("status")}
        service_id = prior_services.get(identity, row["service_id"])
        aliases[row["service_id"]] = service_id
        instances.append({**row, "service_id": service_id, "instance_id": identity})

    middleware = []
    for row in result["middleware"]:
        grouped = {}
        for container in row["containers"]:
            if container["name"] in names:
                middleware_id = prior_middleware.get(container["name"], row["middleware_id"])
                grouped.setdefault(middleware_id, []).append(container)
        for middleware_id, containers in grouped.items():
            aliases[row["middleware_id"]] = middleware_id
            middleware.append({**row, "middleware_id": middleware_id, "containers": containers})

    service_ids = {row["service_id"] for row in instances}
    middleware_ids = {row["middleware_id"] for row in middleware}
    result["service_instances"], result["middleware"] = instances, middleware
    for field, key, accepted in (
        ("services", "service_id", service_ids), ("config_files", "service_id", service_ids | middleware_ids),
        ("log_sources", "service_id", service_ids | middleware_ids),
        ("health_endpoints", "service_id", service_ids | middleware_ids), ("connectivity", "middleware_id", middleware_ids),
        ("capabilities", "target_id", middleware_ids), ("required_configuration", "target_id", middleware_ids),
    ):
        result[field] = [
            {**row, key: aliases.get(row[key], row[key])} for row in result[field]
            if aliases.get(row[key], row[key]) in accepted and
            (not row.get("container_name") or row["container_name"] in names)
        ]
    return result


async def service_exploration_node(state: AgentState, runtime: Runtime[DiscoveryContext]) -> dict:
    """探查 Planner 分配的项目容器和直接部署进程。"""
    task = state["discovery_plan"]["service"]
    if task is None:
        _print_discovery_progress(state, f"[service] 第 {state['discovery_round']} 轮跳过，当前无运行环境任务")
        return {}
    environment = get_environment(runtime)
    return await _run_exploration(
        state, lambda: get_service_agent(
            [*scoped_runtime_tools(environment, _target_os(state), state["runtime_inventory"], task),
             *_file_tools(state, environment)],
            checkpointer=runtime.context["agent_checkpointer"],
        ), agent_name="service", result_type=ServiceDiscoveryResult, task=task,
    )


async def source_exploration_node(state: AgentState, runtime: Runtime[DiscoveryContext]) -> dict:
    """在源码分支准备 Git 或本地源码，然后分析模块和声明依赖。"""
    task = state["discovery_plan"]["source"]
    if not task:
        _print_discovery_progress(state, f"[source] 第 {state['discovery_round']} 轮跳过，当前无源码任务")
        return {}
    _print_discovery_progress(state, f"[source] 第 {state['discovery_round']} 轮分支启动")
    try:
        prepared = await prepare_source_node(state, runtime) if state["discovery_round"] == 1 else {}
    except Exception as error:
        reason = f"源码准备失败（{type(error).__name__}）。"
        _print_discovery_progress(state, reason)
        return {"source_status": "FAILED", "source_note": reason, "errors": [{"operation": "prepare_source", "reason": reason}]}

    source_state = {**state, **prepared}
    if not source_state.get("source_root"):
        _print_discovery_progress(state, "[source] 源码未就绪，结束当前分支")
        return prepared
    result = await _run_exploration(
        source_state, lambda: get_source_agent(
            build_file_tools(LocalEnvironment(), source_state["source_root"], os_name=platform.system(), source_only=True),
            checkpointer=runtime.context["agent_checkpointer"],
        ), agent_name="source", result_type=SourceDiscoveryResult, task=task,
    )
    return {**prepared, **result}


async def merge_profile_node(state: AgentState) -> dict:
    """将两路结构化结果及明确的采集错误写入档案。"""
    started_at = perf_counter()
    _print_discovery_progress(state, f"第 {state['discovery_round']} 轮分支已结束，正在合并档案")
    try:
        profile = build_project_profile(state, merge_discovery_results(state))
        profile.issues.extend(
            ProfileIssue(kind="error", item=error["operation"], reason=error["reason"], target_id=error.get("target_id"))
            for error in state.get("errors", [])
        )
    except ValidationError:
        _print_discovery_progress(state, "档案合并失败", started_at=started_at)
        error = {"operation": "merge_profile", "reason": "本轮结果无法合并成有效档案。"}
        previous = state.get("project_profile")
        if previous is not None:
            previous = previous.model_copy(deep=True)
            previous.issues.append(ProfileIssue(kind="error", item=error["operation"], reason=error["reason"]))
        return {"project_profile": previous, "errors": [error]}
    _print_discovery_progress(state, "档案合并完成", started_at=started_at)
    return {"project_profile": profile}


def _profile_gaps(state: AgentState, profile: ProjectProfile) -> list[dict]:
    inventory = state.get("runtime_inventory", {})
    complete_names = {
        container.name for entry in (*profile.services.values(), *profile.middleware.values())
        for container in entry.containers
        if not any(value.strip().casefold() in MISSING_VALUES for value in (container.image, container.status))
    }
    complete_pids = {
        process.pid for entry in profile.services.values() for process in entry.processes
        if process.workdir or process.executable
    }
    gaps = [{"kind": "container", "target": row["name"]} for row in inventory.get("containers", []) if row["name"] not in complete_names]
    gaps.extend({"kind": "process", "target": str(row["pid"])} for row in inventory.get("processes", []) if row["pid"] not in complete_pids)
    if profile.source is not None and not profile.source.service_modules:
        gaps.append({"kind": "source", "target": "service_modules"})
    return gaps


async def reviewer_node(state: AgentState, runtime: Runtime[DiscoveryContext]) -> dict:
    """校验 JSON 并判断有哪些基本缺口值得补查。"""
    started_at = perf_counter()
    profile = state["project_profile"]
    try:
        validated = ProjectProfile.model_validate_json(profile.model_dump_json()) if profile is not None else None
    except ValidationError:
        validated = None
    review = {"schema": "ProjectProfile", "valid": validated is not None}
    message = "档案 JSON 格式校验通过" if validated is not None else "档案 JSON 格式校验失败"
    _print_discovery_progress(state, message, started_at=started_at)
    if validated is None:
        return {"review_result": review, "project_profile": None}

    gaps = _profile_gaps(state, validated)
    eligible = [gap for gap in gaps if gap["kind"] != "source" or state.get("source_root")]
    if state["discovery_round"] >= MAX_DISCOVERY_ROUNDS:
        eligible = []
    profile_info = {
        "server": validated.server.model_dump(mode="json"),
        "services": {name: {"containers": [c.name for c in entry.containers], "pids": [p.pid for p in entry.processes]}
                     for name, entry in validated.services.items()},
        "middleware": {name: [c.name for c in entry.containers] for name, entry in validated.middleware.items()},
        "source_modules": len(validated.source.service_modules) if validated.source else None,
    }
    history, result, reason = await _run_agent_task(
        state, lambda: get_reviewer_agent(checkpointer=runtime.context["agent_checkpointer"]),
        agent_name="reviewer", result_type=ReviewResult,
        template="轮次 {round_no}\n档案 {profile}\n基本缺口 {gaps}\neligible_gaps {eligible}",
        round_no=state["discovery_round"], profile=profile_info, gaps=gaps, eligible=eligible,
    )
    requested = (result or {}).get("supplement", [])
    supplement = [gap for gap in eligible if gap in requested]
    review.update(remaining=gaps, supplement=supplement, summary=(result or {}).get("summary"))
    _print_discovery_progress(state, f"[reviewer] 基本缺口 {len(gaps)} 项，安排补查 {len(supplement)} 项")
    if reason:
        review["failed"] = True
        validated.issues.append(ProfileIssue(kind="error", item="review_discovery", reason=reason))
    return {**history, "review_result": review, "project_profile": validated}


def route_after_review(state: AgentState) -> Literal["plan", "save_profile"]:
    review = state["review_result"]
    if state["discovery_round"] < MAX_DISCOVERY_ROUNDS and review.get("supplement"):
        targets = json.dumps(review["supplement"], ensure_ascii=False)
        _print_discovery_progress(state, f"[reviewer] 进入第 {state['discovery_round'] + 1} 轮，补查目标 {targets}")
        return "plan"
    if state["discovery_round"] >= MAX_DISCOVERY_ROUNDS:
        _print_discovery_progress(state, "[reviewer] 已达到轮次上限，进入保存")
    else:
        _print_discovery_progress(state, "[reviewer] 本轮审查结束，进入保存")
    return "save_profile"


async def save_profile_node(state: AgentState) -> dict:
    """写回经格式校验的档案及发现状态。"""
    started_at = perf_counter()
    profile = state["project_profile"]
    if profile is None:
        status = "FAILED"
    else:
        review = state["review_result"]
        for gap in review.get("remaining", []):
            item, reason = {
                "container": ("容器基本信息", "缺少容器记录、镜像或运行状态。"),
                "process": ("进程定位信息", "缺少进程记录、工作目录或可执行文件。"),
                "source": ("源码模块", "没有取得可保存的源码模块。"),
            }[gap["kind"]]
            profile.issues.append(ProfileIssue(kind="error", item=item, reason=reason, target_id=gap["target"]))
        coverage_errors = {"prepare_environment", "runtime_scope", "list_containers", "inspect_container", "list_processes", "merge_profile"}
        partial = review.get("remaining") or review.get("failed") or any(
            error["operation"] in coverage_errors for error in state.get("errors", [])
        )
        status = "PARTIAL" if partial else "COMPLETED"
    issue_count = len(profile.issues) if profile is not None else 0
    _print_discovery_progress(state, f"正在写回项目数据库，状态 {status}，档案问题 {issue_count} 条")
    await project_repository.finish_discovery(state["project_id"], status=status, profile=profile)
    message = f"档案已保存，状态 {status}" if profile is not None else "档案格式校验失败，状态 FAILED"
    _print_discovery_progress(state, message, started_at=started_at)
    return {"status": status}
