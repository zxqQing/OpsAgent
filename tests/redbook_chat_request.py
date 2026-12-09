"""手动向已启动的 OpsAgent 发送 Redbook 诊断请求。"""

import argparse
import json
import os

import httpx


PROJECT_ID = "2b71267a-32b3-47e8-8cbb-0a2760133672"
SESSION_ID = "test-redbook-liunx"
DEFAULT_MESSAGE = (
    "调用工具看一下退出容器的日志 看看为什么退出了"
)


def call_redbook_chat(message: str = DEFAULT_MESSAGE) -> None:
    base_url = os.getenv("OPSAGENT_TEST_BASE_URL", "http://127.0.0.1:8000")
    session = {"project_id": PROJECT_ID, "session_id": SESSION_ID}
    with httpx.Client(base_url=base_url, timeout=httpx.Timeout(300, connect=10), trust_env=False) as client:
        accepted = client.post("/chat/", json={**session, "input": {"type": "message", "text": message}})
        accepted.raise_for_status()
        params = {"project_id": PROJECT_ID, "after": accepted.json()["after"]}
        with client.stream("GET", f"/chat/sessions/{SESSION_ID}/stream", params=params) as response:
            if not response.is_success:
                response.read()
            response.raise_for_status()
            event = None
            data = None
            for line in response.iter_lines():
                print(line, flush=True)
                if line.startswith("event: "):
                    event = line.removeprefix("event: ")
                elif line.startswith("data: "):
                    data = json.loads(line.removeprefix("data: "))
                elif not line:
                    if event in {"done", "chat_error"}:
                        return
                    if event == "REQUIRE_USER_CONFIRM" and data is not None:
                        confirmed = input("允许执行以上工具？[y/N] ").strip().lower() == "y"
                        decision = {
                            "type": "approval", "approval_id": data["approval_id"], "confirmed": confirmed,
                        }
                        client.post("/chat/", json={**session, "input": decision}).raise_for_status()
                    event, data = None, None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("message", nargs="?", default=DEFAULT_MESSAGE, help="要发送的诊断问题")
    args = parser.parse_args()
    try:
        call_redbook_chat(args.message)
    except httpx.HTTPStatusError as error:
        parser.exit(1, f"{error.request.method} {error.request.url.path} 返回 {error.response.status_code}\n{error.response.text}\n")
    except httpx.RequestError as error:
        parser.exit(1, f"诊断请求失败：{error}\n")
