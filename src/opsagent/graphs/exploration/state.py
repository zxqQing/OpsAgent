import operator
from typing import Annotated, Literal, TypedDict

from src.opsagent.graphs.exploration.agent_history import AgentRun
from src.opsagent.schemas.profile import ProjectProfile
from src.opsagent.schemas.project import SourceConfigRequest


class AgentState(TypedDict):
    """一次发现运行中，两条并行分支各自提交结果和历史。"""

    # 项目上下文
    project_id: str           # 所属项目 ID，同一项目可以多次运行环境发现
    discovery_id: str         # 本次运行的 ID
    environment_type: Literal["LOCAL", "SSH"]  # 本次运行通过本机或 SSH 访问目标环境
    project_path: str | None  # 目标环境中的项目目录，未知时为 None
    connection_config: dict | None  # 项目保存的 SSH 主机连接配置，本地项目为 None
    source_config: SourceConfigRequest | None
    git_url: str | None
    git_ref: str | None
    git_commit: str | None
    source_root: str | None
    source_status: Literal["NOT_CONFIGURED", "READY", "FAILED"]
    source_note: str | None

    # 主机基础扫描
    host_info: list[dict]        # 各目标主机的基础信息，如主机标识、操作系统和架构
    available_tools: list[dict]  # 各主机上发现的工具，如名称、版本和可执行路径
    permissions: dict            # 当前连接身份在目标环境中的访问权限，如可读目录
    runtime_inventory: dict      # 已确认归属的容器、进程和 Compose 观测
    discovery_round: int
    discovery_plan: dict

    # 各 Agent 的结构化输出和完整执行历史。
    service_results: Annotated[list[dict], operator.add]        # 业务服务和中间件的运行信息
    source_results: Annotated[list[dict], operator.add]         # SourceDiscoveryResult，含源码模块及声明依赖
    service_history: Annotated[list[AgentRun], operator.add]
    source_history: Annotated[list[AgentRun], operator.add]
    planner_history: Annotated[list[AgentRun], operator.add]
    reviewer_history: Annotated[list[AgentRun], operator.add]

    # 信息融合与档案审查
    project_profile: ProjectProfile | None
    review_result: dict
    errors: Annotated[list[dict], operator.add]

    status: Literal[           # 整次运行的生命周期状态
        "PENDING",             # 已创建，等待开始
        "RUNNING",             # 正在执行发现流程
        "WAITING_CONFIRMATION",  # 档案已提交给用户，等待确认
        "COMPLETED",           # 已确认并成功保存完整档案
        "PARTIAL",             # 发现结束，档案记录仍存在的缺口
        "FAILED",              # 发现或审查失败，若已生成档案则保留结果和问题
    ]
