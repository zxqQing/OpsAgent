"""项目环境发现图。"""

from contextlib import ExitStack
from typing import cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph

from src.opsagent.agent.exploration.planner import DiscoveryPlan
from src.opsagent.agent.exploration.reviewer_agent import ReviewResult
from src.opsagent.agent.exploration.service_agent import ServiceDiscoveryResult
from src.opsagent.agent.exploration.source_agent import SourceDiscoveryResult
from src.opsagent.graphs.exploration.context import DiscoveryContext
from src.opsagent.graphs.exploration.node import (
    load_project_node,
    merge_profile_node,
    planner_node,
    reviewer_node,
    route_after_review,
    save_profile_node,
    service_exploration_node,
    source_exploration_node,
)
from src.opsagent.graphs.exploration.state import AgentState
from src.opsagent.tools.environment import Environment


builder = StateGraph(AgentState, context_schema=DiscoveryContext)
builder.add_node("load_project", load_project_node)
builder.add_node("plan", planner_node)
builder.add_node("service", service_exploration_node)
builder.add_node("source", source_exploration_node)
builder.add_node("merge_profile", merge_profile_node)
builder.add_node("review", reviewer_node)
builder.add_node("save_profile", save_profile_node)
builder.add_edge(START, "load_project")
builder.add_edge("load_project", "plan")
builder.add_edge("plan", "service")
builder.add_edge("plan", "source")
builder.add_edge(["service", "source"], "merge_profile")
builder.add_edge("merge_profile", "review")
builder.add_conditional_edges("review", route_after_review)
builder.add_edge("save_profile", END)


def _create_agent_checkpointer() -> InMemorySaver:
    schemas = (DiscoveryPlan, ReviewResult, ServiceDiscoveryResult, SourceDiscoveryResult)
    serializer = JsonPlusSerializer(allowed_msgpack_modules=[
        (schema.__module__, schema.__qualname__) for schema in schemas
    ])
    return InMemorySaver(serde=serializer)


class DiscoveryGraph:
    """管理图运行期间使用的环境连接。"""

    def __init__(self) -> None:
        self._graph = builder.compile()

    async def ainvoke(
        self, input: dict, config: RunnableConfig | None = None,
        *, context: DiscoveryContext | None = None, **kwargs,
    ):
        run_context: DiscoveryContext = context.copy() if context is not None else {}
        # 本地运行也需要非空上下文，供节点写入本次连接。
        run_context["environment"] = None
        run_context["agent_checkpointer"] = _create_agent_checkpointer()
        with ExitStack() as resources:
            run_context["source_resources"] = resources
            try:
                return await self._graph.ainvoke(input, config, context=run_context, **kwargs)
            finally:
                environment = cast(Environment | None, run_context.pop("environment", None))
                if environment is not None:
                    await environment.close()

    def get_graph(self, *args, **kwargs):
        return self._graph.get_graph(*args, **kwargs)


graph = DiscoveryGraph()
