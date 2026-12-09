"""在 PyCharm 中手动调用已启动的 OpsAgent POST /projects。"""

import json
import os
from pathlib import Path

import httpx


def call_create_redbook_project() -> dict[str, str]:
    base_url = os.getenv("OPSAGENT_TEST_BASE_URL", "http://127.0.0.1:8000")
    key_path = os.getenv(
        "OPSAGENT_TEST_SSH_PRIVATE_KEY_PATH",
        str(Path.home() / ".ssh" / "openclaw_codex_ed25519"),
    )
    payload = {
        "name": "redbook-llm-e2e",
        "environment_type": "SSH",
        "project_path": os.getenv("OPSAGENT_TEST_PROJECT_PATH", "/opt/redbook"),
        "connection": {
            "host": os.getenv("OPSAGENT_TEST_SSH_HOST", "124.223.100.53"),
            "port": int(os.getenv("OPSAGENT_TEST_SSH_PORT", "22")),
            "username": os.getenv("OPSAGENT_TEST_SSH_USERNAME", "ubuntu"),
            "auth_type": "KEY",
            "private_key_path": key_path,
        },
        "source_config": {
            "kind": "local",
            "local_path": r"D:\zxq\redbook-project",
        },
    }
    with httpx.Client(base_url=base_url, timeout=httpx.Timeout(3600, connect=10), trust_env=False) as client:
        response = client.post("/projects", json=payload)
        response.raise_for_status()
        return response.json()


if __name__ == "__main__":
    print(json.dumps(call_create_redbook_project(), ensure_ascii=False, indent=2))
