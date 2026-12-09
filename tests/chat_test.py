"""OpsAgent HTTP 客户端测试。

前提：先启动服务
    uvicorn opsagent.main:app --host 127.0.0.1 --port 8000 --reload

然后跑（opsagent 环境下）：
    python chat_test.py

默认打 http://127.0.0.1:8000，可用 --base-url 改。
"""

import argparse
import json
import sys
import time

import httpx


def test_health(base_url: str):
    """GET /health"""
    resp = httpx.get(f"{base_url}/health", timeout=10)
    resp.raise_for_status()
    data = resp.json()
    assert data["service"] == "opsagent"
    assert data["status"] == "ok"
    print(f"✅ GET /health  ->  {data}")


def test_chat(base_url: str):
    """GET /chat?message=xxx，解析 SSE 事件流。"""
    url = f"{base_url}/chat"
    params = {"message": "你是谁"}
    print(f"\n✅ GET {url}  params={params}")

    start = time.time()
    with httpx.stream("GET", url, params=params, timeout=120) as resp:
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        assert content_type.startswith("text/event-stream"), \
            f"content-type 不是 text/event-stream: {content_type}"

        events = []
        text_chunks = []
        current_event = None

        for raw_line in resp.iter_lines():
            if raw_line is None:
                continue
            if raw_line == "":
                # 空行 = 事件分隔符
                current_event = None
                continue
            if raw_line.startswith("event:"):
                current_event = raw_line.split(":", 1)[1].strip()
                events.append(current_event)
            elif raw_line.startswith("data:"):
                data_str = raw_line.split(":", 1)[1].strip()
                try:
                    payload = json.loads(data_str)
                except json.JSONDecodeError:
                    print(f"   [raw] {data_str}")
                    continue
                if "text" in payload and current_event == "delta":
                    text_chunks.append(payload["text"])
                    print(f"   delta: {payload['text']}")
                elif current_event in ("done", "chat_error"):
                    print(f"   [{current_event}] {payload}")

    elapsed = time.time() - start
    full_text = "".join(text_chunks)
    print(f"\n   事件序列: {events}")
    print(f"   LLM 完整回复: {full_text.strip()}")
    print(f"   总用时: {elapsed:.1f}s")
    assert "done" in events, f"缺少 done 事件, 实际: {events}"
    assert len(full_text.strip()) > 0, "LLM 回复为空"


def main():
    parser = argparse.ArgumentParser(description="OpsAgent HTTP 测试")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()

    print("=" * 50)
    print(f"  OpsAgent HTTP 测试  ->  {args.base_url}")
    print("=" * 50)

    try:
        test_health(args.base_url)
        test_chat(args.base_url)
    except httpx.ConnectError:
        print(f"\n❌ 连不上 {args.base_url}，请先起服务：")
        print("   uvicorn opsagent.main:app --host 127.0.0.1 --port 8000 --reload")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ 测试失败: {e}")
        import traceback; traceback.print_exc()
        sys.exit(1)

    print("\n🎉 全部通过")


if __name__ == "__main__":
    main()
