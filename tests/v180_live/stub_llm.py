# -*- coding: utf-8 -*-
"""Docker 联调用的本地假 LLM 服务（OpenAI 兼容 /chat/completions）。

只用于验证 Worker 容器编排、任务持久化与重启恢复，不验证真实模型质量；
真实模型质量由 run_agent_live_smoke.py 单独验证。
"""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer

CLASSIFY = json.dumps(
    {"path": ["测试", "资料"], "tags": ["docker", "worker"]}, ensure_ascii=False
)
SUMMARIZE = json.dumps(
    {
        "title": "Docker 联调资料",
        "summary": "用于验证 Worker 容器与持久化队列的虚拟资料。",
        "tags": ["docker", "worker"],
        "keypoints": [
            {"title": "持久化队列", "content": "任务保存在 SQLite。", "source_ref": "第 1 页"}
        ],
        "note_markdown": "# Docker 联调资料\n\n用于验证 Worker 容器与持久化队列。",
    },
    ensure_ascii=False,
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            payload = {}
        system = ""
        for m in payload.get("messages") or []:
            if m.get("role") == "system":
                system = m.get("content") or ""
                break
        content = SUMMARIZE if "学习资料整理助手" in system else CLASSIFY
        resp = {
            "id": "stub",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 15, "total_tokens": 45},
        }
        data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    print("stub llm on :8001", flush=True)
    HTTPServer(("0.0.0.0", 8001), Handler).serve_forever()
