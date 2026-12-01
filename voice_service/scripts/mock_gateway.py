"""模拟智能体网关：输出与真实网关相同格式的 SSE 事件，用于语音链路联调。

用法：python scripts/mock_gateway.py  （监听 2499 端口）
然后以 VOICE_GATEWAY_BASE_URL=http://127.0.0.1:2499/agent/api/v1 启动语音服务。
"""

from __future__ import annotations

import asyncio
import json
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()
PREFIX = "/agent/api/v1"
_aborts: dict[str, asyncio.Event] = {}
# 调用记录，供联调脚本断言
CALLS: list[dict] = []

_LONG_ANSWER = (
    "三号线今天的产量是一千二百五十件，比昨天多了百分之八。"
    "其中早班完成六百件，中班完成四百五十件，夜班目前完成两百件。"
    "良品率是百分之九十八点五，主要的不良是尺寸超差，集中在二号工位。"
    "建议今天下午安排一次二号工位的夹具点检。"
)


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.post(PREFIX + "/sessions", status_code=201)
async def create_session(request: Request):
    body = await request.json()
    CALLS.append({"t": time.time(), "kind": "create_session", "body": body})
    return {"id": "mock-session", "title": body.get("title", ""), "created_at": time.time(), "updated_at": time.time()}


@app.post(PREFIX + "/sessions/{session_id}/messages")
async def send_message(session_id: str, request: Request):
    body = await request.json()
    run_id = body.get("run_id") or ""
    abort = asyncio.Event()
    _aborts[run_id] = abort
    CALLS.append({"t": time.time(), "kind": "message", "content": body.get("content"), "run_id": run_id,
                  "voice_mode": body.get("voice_mode")})
    print(f"[mock] 收到消息 run_id={run_id[:8]} voice_mode={body.get('voice_mode')} 内容={body.get('content')!r}", flush=True)

    async def stream():
        # 模拟：先调用知识库工具，再逐字流式输出长回答（约每秒 25 字）
        # 与真实网关一致：决定调用工具的那次模型调用结束时也会先发一个 done
        yield _sse({"event": "done", "usage": None})
        yield _sse({"event": "tool_call", "tool_name": "kb_search", "tool_input": {"query": body.get("content")}})
        await asyncio.sleep(0.8)
        yield _sse({"event": "tool_result", "tool_name": "kb_search", "output": "...", "is_error": False})
        for i in range(0, len(_LONG_ANSWER), 2):
            if abort.is_set():
                print(f"[mock] run_id={run_id[:8]} 已被中断，停止输出", flush=True)
                yield _sse({"event": "error", "message": "Generation aborted", "recoverable": True})
                return
            yield _sse({"event": "text_delta", "text": _LONG_ANSWER[i:i + 2]})
            await asyncio.sleep(0.08)
        yield _sse({"event": "done", "usage": None})

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post(PREFIX + "/sessions/{session_id}/messages/abort", status_code=204)
async def abort_message(session_id: str, run_id: str | None = None):
    CALLS.append({"t": time.time(), "kind": "abort", "run_id": run_id})
    print(f"[mock] 收到中断 run_id={(run_id or '')[:8]}", flush=True)
    if run_id in _aborts:
        _aborts[run_id].set()


@app.get("/calls")
async def calls():
    return CALLS


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=2499, log_level="warning")
