"""在 PyCharm 中手动提交 QCode 的本地项目发现任务。"""

import json
import os
from pathlib import Path

import httpx


DEFAULT_QCODE_PATH = Path(__file__).resolve().parents[2] / "QCode"


def call_create_qcode_project(project_path: str | Path | None = None) -> dict[str, str]:
    base_url = os.getenv("OPSAGENT_TEST_BASE_URL", "http://127.0.0.1:8000")
    root = Path(project_path or os.getenv("OPSAGENT_TEST_QCODE_PATH") or DEFAULT_QCODE_PATH).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"QCode 项目目录不存在：{root}。请设置 OPSAGENT_TEST_QCODE_PATH。")

    payload = {
        "name": "qcode-local-test",
        "environment_type": "LOCAL",
        "project_path": str(root),
        "source_config": {"kind": "local", "local_path": str(root)},
    }
    with httpx.Client(base_url=base_url, timeout=httpx.Timeout(30, connect=5), trust_env=False) as client:
        response = client.post("/projects", json=payload)
        response.raise_for_status()
        return response.json()


if __name__ == "__main__":
    print(json.dumps(call_create_qcode_project(), ensure_ascii=False, indent=2))
