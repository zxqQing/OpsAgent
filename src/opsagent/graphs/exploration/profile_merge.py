"""将运行环境和源码的结构化输出融合成项目档案。"""

from collections import defaultdict
from datetime import UTC, datetime
from pathlib import PurePosixPath

from src.opsagent.graphs.exploration.state import AgentState
from src.opsagent.schemas.profile import (
    ContainerProfile, LogFile, MiddlewareProfile, ProcessProfile, ProjectProfile, ServerProfile, ServiceProfile,
    ServiceSource, SourceModule, SourceOrigin, UnknownItem,
)


# 同一档案字段可以由不同 Agent 提供。
RESULT_FIELDS = {
    "service_results": {
        "services": "services", "service_instances": "service_instances", "middleware": "middleware",
        "config_files": "configs", "log_sources": "logs", "health_endpoints": "monitoring",
        "capabilities": "capabilities", "connectivity": "connectivity",
    },
    "source_results": {"service_modules": "service_modules", "service_sources": "service_sources"},
}

RECORD_KEYS = {
    "services": ("service_id",),
    "service_instances": ("instance_id",),
    "service_modules": ("service_name", "module_path"),
    "service_sources": ("service_name",),
    "configs": ("service_id", "path"),
    "middleware": ("middleware_id",),
    "connectivity": ("middleware_id", "layer"),
    "logs": ("source_id",),
    "monitoring": ("source_id",),
    "capabilities": ("target_id", "action"),
    "unknown_items": ("target_id", "item", "reason"),
}


def _merge_container(previous: dict, current: dict) -> dict:
    merged = dict(previous)
    for key, value in current.items():
        if key not in previous or value not in (None, "", "unknown", "未知", []):
            merged[key] = value
    old_logs, new_logs = previous.get("logs", {}), current.get("logs", {})
    logs = {**old_logs, **{key: value for key, value in new_logs.items() if value is not None}}
    if old_logs.get("files") and new_logs.get("files") is not None:
        files = {(row["scope"], row["path"]): row for row in [*old_logs["files"], *new_logs["files"]]}
        logs["files"] = list(files.values())
    merged["logs"] = logs
    return merged


def _merge_records(field: str, observations: list[tuple[int, dict]]) -> list[dict]:
    records: dict[tuple, dict] = {}
    field_rounds: dict[tuple, int] = {}
    for round_no, observation in observations:
        key = tuple(observation.get(name) for name in RECORD_KEYS[field])
        record = records.setdefault(key, {})
        for name, value in observation.items():
            if value is None or value == [] or value == "":
                record.setdefault(name, value)
                continue
            if name == "containers":
                containers = {item["name"]: item for item in record.get(name, [])}
                containers.update((item["name"], item) for item in value)
                record[name] = list(containers.values())
                continue
            if name in {"keys", "evidence_ids", "declared_dependencies"}:
                record[name] = list(dict.fromkeys([*record.get(name, []), *value]))
                continue
            if name == "modules":
                record[name] = {**record.get(name, {}), **value}
                continue
            if name in {"confidence", "verification"}:
                rank = {"UNKNOWN": 0, "DECLARED": 1, "INFERRED": 1, "VERIFIED": 2, "CONFIRMED": 2}
                if name not in record or rank[value] > rank[record[name]]:
                    record[name] = value
                continue
            if name == "verified":
                record[name] = record.get(name, False) or value
                continue
            if field in {"connectivity", "capabilities"} and name == "status" and value in {"UNKNOWN", "NOT_CONFIGURED"}:
                record.setdefault(name, value)
                continue
            identity = (*key, name)
            if name not in record or field_rounds.get(identity, -1) < round_no:
                record[name] = value
                field_rounds[identity] = round_no
    return list(records.values())


def merge_discovery_results(state: AgentState) -> dict[str, list[dict]]:
    """合并已校验的 Agent 结果，供本次发现流程使用。"""
    evidence: dict[str, dict] = {}
    containers: dict[str, dict] = {}
    buckets: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    entries = [
        (result_key, item)
        for result_key in RESULT_FIELDS
        for item in state.get(result_key, [])
    ]
    seen_tasks = set()
    for result_key, item in sorted(entries, key=lambda pair: (pair[1]["round"], pair[1]["task_id"])):
        task_id = item["task_id"]
        if task_id in seen_tasks:
            continue
        seen_tasks.add(task_id)
        result = item["result"]
        ids = {row["evidence_id"]: f"{task_id}/{row['evidence_id']}" for row in result.get("evidence", [])}
        for row in result.get("evidence", []):
            evidence_id = ids[row["evidence_id"]]
            evidence[evidence_id] = {**row, "evidence_id": evidence_id}
        for source, destination in {**RESULT_FIELDS[result_key], "unknown_items": "unknown_items"}.items():
            for row in result.get(source, []):
                record = dict(row)
                if result_key == "source_results" and source == "unknown_items":
                    record["target_id"] = "/".join(filter(None, ("local", record.get("target_id"))))
                if "evidence_ids" in record:
                    record["evidence_ids"] = [ids.get(ref, ref) for ref in record["evidence_ids"]]
                observed = [record["container"]] if record.get("container") else record.get("containers", [])
                for container in observed:
                    name = container["name"]
                    containers[name] = _merge_container(containers.get(name, {}), container)
                buckets[destination].append((item["round"], record))

    merged = {field: _merge_records(field, observations) for field, observations in buckets.items()}
    for instance in merged.get("service_instances", []):
        if instance.get("container"):
            instance["container"] = containers[instance["container"]["name"]]
    for item in merged.get("middleware", []):
        item["containers"] = [containers[row["name"]] for row in item["containers"]]
    if evidence:
        merged["evidence"] = list(evidence.values())
    return merged


def build_project_profile(state: AgentState, results: dict[str, list[dict]]) -> ProjectProfile:
    """将已融合的发现结果投影为可直接查找容器的运维档案。"""
    services = {
        entry["service_id"]: ServiceProfile(compose_file=entry.get("compose_file"), endpoint=entry.get("endpoint"))
        for entry in results.get("services", [])
    }
    access_status = {"AVAILABLE": True, "DENIED": False, "UNAVAILABLE": False}
    access_by_middleware = {
        entry["middleware_id"]: access_status.get(entry["status"])
        for entry in results.get("connectivity", [])
        if entry["layer"] == "application"
    }
    middleware = {
        entry["middleware_id"]: MiddlewareProfile(
            compose_file=entry.get("compose_file"),
            endpoint=_host_endpoint(entry.get("host"), entry.get("port")),
            containers=entry.get("containers", []),
            accessible=access_by_middleware.get(entry["middleware_id"]),
        )
        for entry in results.get("middleware", [])
    }
    for instance in results.get("service_instances", []):
        workload = services.setdefault(instance["service_id"], ServiceProfile())
        container = instance.get("container")
        if container is not None and all(c.name != container["name"] for c in workload.containers):
            workload.containers.append(ContainerProfile.model_validate(container))
        pid = instance.get("pid")
        if container is None and pid is not None and pid > 0 and not instance.get("container_id"):
            workload.processes.append(ProcessProfile.model_validate({key: instance.get(key) for key in ProcessProfile.model_fields}))

    middleware_containers = {container.name for item in middleware.values() for container in item.containers}
    middleware_aliases = {
        (item.compose_file, name)
        for middleware_id, item in middleware.items()
        if item.compose_file
        for name in [middleware_id, *(container.name for container in item.containers)]
    }
    for service_id, item in list(services.items()):
        if not item.containers:
            if not item.processes and (item.compose_file, service_id) in middleware_aliases:
                del services[service_id]
            continue
        item.containers = [container for container in item.containers if container.name not in middleware_containers]
        if not item.containers and not item.processes:
            del services[service_id]

    workloads = {**services, **middleware}
    for config in results.get("configs", []):
        workload = workloads.get(config.get("service_id"))
        if workload is not None and config["path"] not in workload.config_paths:
            workload.config_paths.append(config["path"])

    for source in results.get("logs", []):
        workload = workloads.get(source["service_id"])
        if workload is None or not source.get("verified") or not source.get("container_name"):
            continue
        for container in workload.containers:
            if source["container_name"] != container.name:
                continue
            if source["kind"] == "docker":
                container.logs.docker_logs = True
            elif source["kind"] == "file" and source.get("path") and source.get("file_scope"):
                log_file = LogFile(path=source["path"], scope=source["file_scope"])
                if container.logs.files is None:
                    container.logs.files = []
                if not any(f.path == log_file.path and f.scope == log_file.scope for f in container.logs.files):
                    container.logs.files.append(log_file)

    for workload in workloads.values():
        for container in workload.containers:
            _remove_log_directories(container)

    for check in results.get("monitoring", []):
        workload = workloads.get(check.get("service_id"))
        if workload is not None and check.get("endpoint"):
            status = "已验证" if check.get("verified") else "待验证"
            workload.checks[check["endpoint"]] = f"{check['kind']} 入口{status}"

    host = next(iter(state.get("host_info", [])), {})
    source = _attach_source(state, results, services)
    notes = [UnknownItem.model_validate(item).as_note() for item in results.get("unknown_items", [])]
    run = state["source_run"]
    if run is not None and run["note"]:
        notes.append(f"local · {run['note']}")
    return ProjectProfile(
        project_path=state.get("project_path"),
        collected_on=datetime.now(UTC).date(),
        server=ServerProfile(
            hostname=host.get("hostname") or "unknown",
            os=host.get("os") or "unknown",
            architecture=host.get("architecture"),
            environment_type=state["environment_type"],
        ),
        source=source,
        services=services,
        middleware=middleware,
        notes=list(dict.fromkeys(notes)),
    )


def _remove_log_directories(container: ContainerProfile) -> None:
    files = container.logs.files
    if not files:
        return
    paths = [(file, PurePosixPath(file.path.replace("\\", "/"))) for file in files]
    directories = {(file.scope, parent) for file, path in paths for parent in path.parents}
    container.logs.files = [file for file, path in paths if (file.scope, path) not in directories]


def _host_endpoint(host: str | None, port: int | None) -> str | None:
    if not host or port is None:
        return host
    return f"[{host}]:{port}" if ":" in host and not host.startswith("[") else f"{host}:{port}"


def _attach_source(
    state: AgentState, results: dict[str, list[dict]], services: dict[str, ServiceProfile],
) -> SourceOrigin | None:
    config = state["local_source"]
    run = state["source_run"]
    if config is None or run is None:
        return None
    prefix = PurePosixPath(config.subdir or ".")
    modules = []
    for item in results.get("service_modules", []):
        data = dict(item)
        for key in ("module_path", "source_path", "config_path", "build_file"):
            if data.get(key) is not None:
                data[key] = (prefix / data[key]).as_posix()
        modules.append(SourceModule.model_validate(data))
    for item in results.get("service_sources", []):
        service = services.get(item["service_name"])
        if service is not None:
            service.source = ServiceSource(
                modules={(prefix / path).as_posix(): entry for path, entry in item.get("modules", {}).items()},
                declared_dependencies=item.get("declared_dependencies", []),
            )
    return SourceOrigin(kind=config.kind, location=config.local_path, commit=run["commit"], service_modules=modules)
