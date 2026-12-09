"""为环境发现图采集主机信息和可用工具。"""

import platform

from src.opsagent.tools.environment import Environment, LocalEnvironment


TOOLS_TO_CHECK = ("git", "docker", "podman", "python", "python3", "java", "kubectl")


async def inspect_host(environment: Environment) -> dict:
    """获取目标环境的操作系统、主机名和架构。"""
    if isinstance(environment, LocalEnvironment):
        return {
            "os": platform.system(),
            "hostname": platform.node(),
            "architecture": platform.machine(),
        }

    system = await environment.run("uname -s")
    if system.exit_code == 0 and system.stdout.strip():
        architecture = await environment.run("uname -m")
        os_name = system.stdout.strip()
        if os_name.lower().startswith(("mingw", "msys", "cygwin")):
            os_name = "Windows"
        machine = architecture.stdout.strip() if architecture.exit_code == 0 else None
    else:
        windows = await environment.run("cmd /c ver")
        if windows.exit_code != 0:
            raise RuntimeError("无法识别远程主机操作系统")
        os_name = "Windows"
        architecture = await environment.run("cmd /c echo %PROCESSOR_ARCHITECTURE%")
        machine = architecture.stdout.strip() if architecture.exit_code == 0 else None

    hostname = await environment.run("hostname")
    return {
        "os": os_name,
        "hostname": hostname.stdout.strip() if hostname.exit_code == 0 else None,
        "architecture": machine,
    }


async def inspect_available_tools(environment: Environment, os_name: str) -> list[dict]:
    """查询目标主机上已安装的常见探查工具。"""
    windows = os_name.lower().startswith("windows")
    available = []
    for name in TOOLS_TO_CHECK:
        command = f"where.exe {name}" if windows else f"command -v {name}"
        result = await environment.run(command)
        if result.exit_code == 0 and result.stdout.strip():
            available.append({"name": name, "path": result.stdout.splitlines()[0].strip()})
    return available
