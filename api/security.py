"""请求准入控制：身份解析、频率限制、并发上限。

三者都在进程内实现，够用于单实例部署；多实例场景应把限流与并发挪到网关层。
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager

from fastapi import HTTPException, Request

from api.config import Settings


def resolve_owner(request: Request, settings: Settings) -> str:
    """从 ``Authorization: Bearer <token>`` 解析出 owner。

    - 未配置令牌：返回 anonymous（此时配置层已保证只绑回环地址）；
    - 令牌缺失/无效：抛 401，带上 ``WWW-Authenticate`` 让客户端知道用 Bearer。
    """
    if not settings.auth_enabled:
        return "anonymous"

    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status_code=401,
            detail="缺少访问令牌",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 遍历全部令牌再返回：命中位置不同不影响耗时，避免用响应时间探测令牌
    matched: str | None = None
    for known_token, owner in settings.api_keys.items():
        if secrets.compare_digest(known_token, token):
            matched = owner
    if matched is None:
        raise HTTPException(
            status_code=401,
            detail="访问令牌无效",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return matched


class RateLimiter:
    """按 key（这里用 owner）的滑动窗口限流。"""

    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str) -> float | None:
        """放行返回 None；超限返回建议的重试等待秒数（至少 1 秒）。"""
        now = time.monotonic()
        hits = self._hits.setdefault(key, deque())
        cutoff = now - self.window
        while hits and hits[0] <= cutoff:
            hits.popleft()

        if len(hits) >= self.limit:
            return max(1.0, self.window - (now - hits[0]))

        hits.append(now)
        return None

    def purge(self) -> None:
        """清掉窗口内已无记录的 key，避免字典随用户数无限增长。"""
        cutoff = time.monotonic() - self.window
        for key in [k for k, hits in self._hits.items() if not hits or hits[-1] <= cutoff]:
            self._hits.pop(key, None)


class ConcurrencyGate:
    """全局并发上限：槽位满时立即拒绝，不排队。"""

    def __init__(self, limit: int) -> None:
        self._semaphore = asyncio.Semaphore(limit)

    @asynccontextmanager
    async def slot(self, wait: float = 0.2):
        """尝试占用一个槽位，yield 是否成功；退出时自动归还。"""
        acquired = False
        try:
            await asyncio.wait_for(self._semaphore.acquire(), timeout=wait)
            acquired = True
        except asyncio.TimeoutError:
            acquired = False
        try:
            yield acquired
        finally:
            if acquired:
                self._semaphore.release()
