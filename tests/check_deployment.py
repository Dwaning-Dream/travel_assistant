"""部署加固项的自动化验证（不调用真实模型）。

覆盖：POST 方法、401、403、404、429、504、CORS 白名单、会话落盘、权限规则。
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 必须在 import 服务模块之前设置：settings 在模块导入时构造
DB = Path(tempfile.gettempdir()) / "travel_agent_verify.sqlite"
DB.unlink(missing_ok=True)
os.environ["TRAVEL_AGENT_API_KEYS"] = "tok-alice-123456:alice,tok-bob-1234567:bob"
os.environ["TRAVEL_AGENT_RATE_LIMIT"] = "3"
os.environ["TRAVEL_AGENT_RATE_WINDOW"] = "60"
os.environ["TRAVEL_AGENT_REQUEST_TIMEOUT"] = "2"
os.environ["TRAVEL_AGENT_MAX_CONCURRENCY"] = "1"
os.environ["TRAVEL_AGENT_CHECKPOINT_DB"] = str(DB)
os.environ["TRAVEL_AGENT_CORS_ORIGINS"] = "http://127.0.0.1:8000"

from fastapi.testclient import TestClient  # noqa: E402

import api.agent_service as svc  # noqa: E402
from core.ticket_agent import build_fallback_ticket_agent  # noqa: E402

results: list[tuple[bool, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


ALICE = {"Authorization": "Bearer tok-alice-123456"}
BOB = {"Authorization": "Bearer tok-bob-1234567"}
JSON = {"Content-Type": "application/json"}

# 用假实现替换真模型调用，避免测试消耗额度
async def fake_main(query: str, thread_id: str) -> str:
    return f"echo:{query}"


svc.main = fake_main
svc.build_ticket_agent = lambda: asyncio.sleep(0, result=build_fallback_ticket_agent())


def run_api_checks() -> str:
    """返回 alice 的 thread_id，供重启后复用。"""
    with TestClient(svc.app) as client:
        # 1) 旧 GET 接口应已下线（路径不匹配返回 404，方法不匹配返回 405，都算下线）
        r = client.get("/api/query_agent/hello")
        check("GET 旧接口已下线", r.status_code in (404, 405), f"HTTP {r.status_code}")

        # 2) 无令牌 401
        r = client.post("/api/query_agent", json={"query": "hi"})
        check("无令牌返回 401", r.status_code == 401, f"HTTP {r.status_code}")
        check("401 带 WWW-Authenticate", "bearer" in r.headers.get("www-authenticate", "").lower())

        # 3) 错误令牌 401
        r = client.post(
            "/api/query_agent", json={"query": "hi"},
            headers={"Authorization": "Bearer wrong-token-xxxx"},
        )
        check("错误令牌返回 401", r.status_code == 401, f"HTTP {r.status_code}")

        # 4) 正常请求（alice 第 1 次，计入限流）
        r = client.post("/api/query_agent", json={"query": "长沙一日游"}, headers={**ALICE, **JSON})
        ok = r.status_code == 200 and r.json().get("answer") == "echo:长沙一日游"
        tid = r.json().get("thread_id") if r.status_code == 200 else None
        check("alice 正常请求 200", ok, f"HTTP {r.status_code}, thread_id={tid}")

        # 5) 问题不出现在 URL：路径里不应再接受 query
        check("请求体承接 query", tid is not None, "响应含 thread_id")

        # 6) bob 用 alice 的 thread_id → 403（bob 第 1 次）
        r = client.post(
            "/api/query_agent", json={"query": "x", "thread_id": tid}, headers={**BOB, **JSON}
        )
        check("跨用户访问会话 403", r.status_code == 403, f"HTTP {r.status_code}")

        # 7) 不存在的 thread_id → 404（alice 第 2 次）
        r = client.post(
            "/api/query_agent", json={"query": "x", "thread_id": "deadbeef"}, headers={**ALICE, **JSON}
        )
        check("未知会话 404", r.status_code == 404, f"HTTP {r.status_code}")

        # 8) CORS：白名单外来源不应拿到 allow-origin
        r = client.post(
            "/api/query_agent", json={"query": "x"},
            headers={**ALICE, **JSON, "Origin": "http://evil.example.com"},
        )
        allow = r.headers.get("access-control-allow-origin")
        check("CORS 拒绝非白名单来源", allow is None, f"allow-origin={allow}")

        # 9) CORS：白名单内来源应放行（alice 第 3 次）
        r = client.options(
            "/api/query_agent",
            headers={
                "Origin": "http://127.0.0.1:8000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        allow = r.headers.get("access-control-allow-origin")
        check("CORS 放行白名单来源", allow == "http://127.0.0.1:8000", f"allow-origin={allow}")

        # 10) 限流：alice 已用 3 次（4/7/9 中的 4 和 7 共 2 次），继续请求应 429
        statuses = []
        for _ in range(3):
            rr = client.post("/api/query_agent", json={"query": "x"}, headers={**ALICE, **JSON})
            statuses.append(rr.status_code)
        check("超限返回 429", 429 in statuses, f"states={statuses}")
        r429 = client.post("/api/query_agent", json={"query": "x"}, headers={**ALICE, **JSON})
        check("429 带 Retry-After", r429.status_code == 429 and r429.headers.get("retry-after") is not None,
              f"HTTP {r429.status_code}, Retry-After={r429.headers.get('retry-after')}")

        # bob 刚好第 2、3 次
        for _ in range(2):
            client.post("/api/query_agent", json={"query": "x"}, headers={**BOB, **JSON})
        r = client.post("/api/query_agent", json={"query": "x"}, headers={**BOB, **JSON})
        check("bob 独立计数（第 4 次 429）", r.status_code == 429, f"HTTP {r.status_code}")

    # 11) 超时：换成长耗时实现，限流已满则用新 owner 避免误判
    async def slow_main(query: str, thread_id: str) -> str:
        await asyncio.sleep(5)
        return "never"

    svc.main = slow_main
    os.environ["TRAVEL_AGENT_API_KEYS"] += ",tok-carol-123456:carol"
    # settings 已固化，直接改内存里的令牌表
    svc.settings = svc.settings.model_copy(
        update={"api_keys": {**svc.settings.api_keys, "tok-carol-123456": "carol"},
                "rate_limit": 99}
    )
    svc.limiter.limit = 99
    with TestClient(svc.app) as client:
        r = client.post(
            "/api/query_agent", json={"query": "慢请求"},
            headers={"Authorization": "Bearer tok-carol-123456", **JSON},
        )
        check("超时返回 504", r.status_code == 504, f"HTTP {r.status_code}")

    return tid


def run_persistence_check(tid: str) -> None:
    """重新打开存储，验证归属表与 checkpointer 都从磁盘恢复。"""
    from api.session_store import SessionStore

    async def inner():
        store = SessionStore(DB)
        await store.open()
        entry = store.get(tid)
        await store.close()
        return entry

    entry = asyncio.run(inner())
    check("重启后归属记录仍在", entry is not None and entry[0] == "alice", f"entry={entry}")


def run_gate_check() -> None:
    from api.security import ConcurrencyGate

    async def inner():
        gate = ConcurrencyGate(1)
        async with gate.slot() as first:
            async with gate.slot(wait=0.01) as second:
                return first, second

    first, second = asyncio.run(inner())
    check("并发上限生效", first is True and second is False, f"first={first}, second={second}")


def run_permission_checks() -> None:
    from deepagents.middleware.filesystem import _permission_error
    from deepagents.backends import FilesystemBackend

    import app as agent_app

    backend = FilesystemBackend(root_dir=str(ROOT), virtual_mode=True)

    def denied(operation: str, path: str) -> bool:
        return _permission_error(agent_app.FS_PERMISSIONS, operation, backend, path) is not None

    cases = [
        ("读源码", "read", "/app.py", True),
        ("读 .env", "read", "/.env", True),
        ("读任意 key 文件", "read", "/new/secret.key", True),
        ("读 skills", "read", "/skills/amap-lbs-skill/SKILL.md", False),
        ("读 memory", "read", "/memory/AGENTS.md", False),
        ("写 .env", "write", "/.env", True),
        ("写源码", "write", "/core/x.py", True),
        ("写 html", "write", "/itinerary.html", False),
        ("写 tmp", "write", "/tmp/note.md", False),
        ("写 pages", "write", "/pages/index.html", True),
    ]
    for name, op, path, expect_denied in cases:
        actual = denied(op, path)
        check(f"权限：{name}", actual == expect_denied, f"{op} {path} -> {'deny' if actual else 'allow'}")

    # summary 子智能体：写入全禁、读 skills 允许
    from core.summary_sub_agent import SUMMARY_PERMISSIONS

    def s_denied(operation: str, path: str) -> bool:
        return _permission_error(SUMMARY_PERMISSIONS, operation, backend, path) is not None

    check("权限：summary 写文件被拒", s_denied("write", "/out.txt"))
    check("权限：summary 读源码被拒", s_denied("read", "/app.py"))
    check("权限：summary 读 skills 允许", not s_denied("read", "/skills/amap-lbs-skill/SKILL.md"))


if __name__ == "__main__":
    tid = run_api_checks()
    run_persistence_check(tid)
    run_gate_check()
    run_permission_checks()

    passed = sum(1 for ok, _, _ in results if ok)
    print(f"\n==== {passed}/{len(results)} 项通过 ====")
    if passed != len(results):
        print("失败项：")
        for ok, name, detail in results:
            if not ok:
                print(f"  - {name} {detail}")
        sys.exit(1)
