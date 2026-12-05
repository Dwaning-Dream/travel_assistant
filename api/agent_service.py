"""FastAPI 服务入口。

与早期版本相比的加固点：
1. ``POST /api/query_agent``：问题放请求体，不再出现在 URL 与访问日志里；
2. Bearer 令牌认证：owner 由令牌解析，不再由调用方自报；
3. CORS 收窄为白名单，不再 ``*``；
4. 单次请求有超时，且按 owner 限流、全局并发设上限；
5. 会话历史与归属表落 SQLite，重启后仍能续上多轮对话。
"""

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from langchain_core.utils.uuid import uuid7
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import FileResponse

from api.config import load_settings
from api.security import ConcurrencyGate, RateLimiter, resolve_owner
from api.session_store import SessionStore
from app import init_main_agent, main, set_checkpointer
from core.ticket_agent import build_fallback_ticket_agent, build_ticket_agent
from utils.mcp_utils import shutdown_mcp

settings = load_settings()

# 会话存储：checkpointer 与归属表都落在这里
store = SessionStore(settings.checkpoint_db)
# 准入控制
limiter = RateLimiter(settings.rate_limit, settings.rate_window)
gate = ConcurrencyGate(settings.max_concurrency)

# 后台清理间隔：不超过 TTL 的一半，也不超过 300 秒
CLEANUP_INTERVAL = max(10.0, min(300.0, settings.session_ttl / 2))

_cleanup_task: asyncio.Task | None = None


class QueryRequest(BaseModel):
    """查询请求体。问题不再走 URL，避免进入浏览器历史与访问日志。"""

    query: str = Field(min_length=1, max_length=4000, description="用户问题")
    thread_id: str | None = Field(
        default=None, max_length=64, description="上一轮响应返回的会话 ID"
    )


async def cleanup_expired_sessions() -> None:
    """定期删除过期会话及其历史，并回收限流器的空记录。"""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL)
        limiter.purge()
        try:
            expired = await store.purge_expired(settings.session_ttl)
        except Exception as exc:  # noqa: BLE001 - 清理失败不应终止后台任务
            print(f"清理过期会话失败：{exc}")
            continue
        if expired:
            print(f"已清理 {len(expired)} 个过期会话")


@asynccontextmanager
async def lifespan(application: FastAPI):
    """启动：校验绑定安全 → 打开会话库 → 初始化票务工具 → 起清理任务。"""
    global _cleanup_task
    # 环境名与密钥指纹入日志，便于确认「这台机器跑的是哪套配置」，不含密钥本身
    print(f"配置就绪 | {settings.describe()}", flush=True)
    settings.assert_safe_binding()

    await store.open()
    # 让 agent 用持久化 checkpointer，重启后仍能接上历史
    set_checkpointer(store.checkpointer)

    try:
        ticket_spec = await build_ticket_agent()
        print("票务工具初始化成功")
    except Exception as exc:
        print(f"票务工具初始化失败，使用降级模式：{exc}")
        ticket_spec = build_fallback_ticket_agent()
    init_main_agent(ticket_spec)

    _cleanup_task = asyncio.create_task(cleanup_expired_sessions())
    try:
        yield
    finally:
        if _cleanup_task is not None:
            _cleanup_task.cancel()
            try:
                await _cleanup_task
            except asyncio.CancelledError:
                pass
        _cleanup_task = None
        # 关闭常驻 MCP 会话。必须在同一事件循环内关闭，否则子进程收不到退出信号
        try:
            await shutdown_mcp()
        except Exception as exc:
            print(f"关闭 MCP 会话失败：{exc}")
        await store.close()


app = FastAPI(lifespan=lifespan)

# CORS 白名单：只允许配置里列出的前端来源
if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        # 认证走 Authorization 头而不是 Cookie，不需要放开 credentials
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )


def new_thread_id() -> str:
    """生成一个 8 位十六进制的 thread_id。

    uuid7 的前半部分是时间戳，同一毫秒内会重复；取后 8 位随机部分保证唯一。
    """
    return uuid7().hex[-8:]


@app.post("/api/query_agent")
async def query_agent(payload: QueryRequest, request: Request):
    owner = resolve_owner(request, settings)

    # 限流放在归属校验之前：避免用试探 thread_id 的方式绕过频率限制
    retry_after = limiter.check(owner)
    if retry_after is not None:
        seconds = int(retry_after) + 1
        raise HTTPException(
            status_code=429,
            detail=f"请求过于频繁，请 {seconds} 秒后重试",
            headers={"Retry-After": str(seconds)},
        )

    # 会话归属校验：存在、未过期、属于当前 owner
    thread_id = payload.thread_id
    if thread_id is not None:
        entry = store.get(thread_id)
        if entry is None or time.time() - entry[1] > settings.session_ttl:
            if entry is not None:  # 已过期：顺手清掉
                await store.delete(thread_id)
            raise HTTPException(status_code=404, detail="会话不存在或已过期")
        if entry[0] != owner:
            raise HTTPException(status_code=403, detail="无权访问该会话")
        # 刷新最后访问时间，活跃会话不因 TTL 失效
        await store.upsert(thread_id, owner, time.time())
    else:
        thread_id = new_thread_id()
        while store.get(thread_id) is not None:  # 极小概率碰撞，重新生成
            thread_id = new_thread_id()
        await store.upsert(thread_id, owner, time.time())

    async with gate.slot() as acquired:
        if not acquired:
            raise HTTPException(
                status_code=429,
                detail="服务繁忙（并发已达上限），请稍后重试",
                headers={"Retry-After": "5"},
            )
        try:
            answer = await asyncio.wait_for(
                main(payload.query, thread_id),
                timeout=settings.request_timeout,
            )
        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=504,
                detail=f"生成超时（超过 {int(settings.request_timeout)} 秒），请缩短需求或稍后重试",
            ) from None

    return {"thread_id": thread_id, "answer": answer}


@app.get("/index")
async def get_index():
    """前端页面。页面本身不需要认证，令牌在页面里填写。"""
    travel_agent_path = Path(__file__).parents[1]
    index_path = travel_agent_path / "pages/index.html"
    return FileResponse(
        path=index_path,
        status_code=200,
        media_type="text/html"
    )


if __name__ == "__main__":
    uvicorn.run(app, host=settings.host, port=settings.port)
