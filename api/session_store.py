"""会话存储：LangGraph checkpointer + 会话归属表，统一落 SQLite。

为什么要持久化：
- ``InMemorySaver`` 在进程重启后丢失全部历史，用户带着旧 thread_id 回来会
  被判定成"会话不存在"，多轮对话直接断掉；
- ``thread_owners`` 同样需要落盘，否则重启后归属校验无从判断。

实现要点：
- 两个连接共用同一个 db 文件。checkpointer 内部用锁包住自己的事务，
  如果和归属表共用连接，我们的 INSERT 可能插进它的事务中间，
  所以拆成两个连接，各自独立事务（WAL 模式下可并发）。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


class SessionStore:
    """管理 SQLite 连接、checkpointer 与 thread_id -> (owner, 最后访问时间)。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._checkpoint_conn: aiosqlite.Connection | None = None
        self._owner_conn: aiosqlite.Connection | None = None
        self._saver: AsyncSqliteSaver | None = None
        self._owners: dict[str, tuple[str, float]] = {}

    async def open(self) -> None:
        # 幂等：重复 open（例如测试里多次进入 lifespan）先释放旧连接
        if self._checkpoint_conn is not None or self._owner_conn is not None:
            await self.close()

        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # 先建 checkpointer 连接并让它建表（内部会启用 WAL）
        checkpoint_conn = await aiosqlite.connect(self.db_path)
        self._saver = AsyncSqliteSaver(checkpoint_conn)
        await self._saver.setup()
        self._checkpoint_conn = checkpoint_conn

        # 再建归属表连接，避免与 setup 的 PRAGMA 抢锁
        owner_conn = await aiosqlite.connect(self.db_path)
        owner_conn.row_factory = sqlite3.Row
        await owner_conn.execute(
            """
            CREATE TABLE IF NOT EXISTS thread_owners (
                thread_id     TEXT PRIMARY KEY,
                owner         TEXT NOT NULL,
                last_accessed REAL NOT NULL
            )
            """
        )
        await owner_conn.commit()
        self._owner_conn = owner_conn

        self._owners = await self._load_owners()

    def _require_saver(self) -> AsyncSqliteSaver:
        if self._saver is None:
            raise RuntimeError(" SessionStore 尚未 open()")
        return self._saver

    def _require_conn(self) -> aiosqlite.Connection:
        if self._owner_conn is None:
            raise RuntimeError("SessionStore 尚未 open()")
        return self._owner_conn

    @property
    def checkpointer(self) -> AsyncSqliteSaver:
        return self._require_saver()

    async def _load_owners(self) -> dict[str, tuple[str, float]]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT thread_id, owner, last_accessed FROM thread_owners"
        ) as cursor:
            rows = await cursor.fetchall()
        return {row["thread_id"]: (row["owner"], row["last_accessed"]) for row in rows}

    def get(self, thread_id: str) -> tuple[str, float] | None:
        return self._owners.get(thread_id)

    async def upsert(self, thread_id: str, owner: str, last_accessed: float) -> None:
        self._owners[thread_id] = (owner, last_accessed)
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO thread_owners (thread_id, owner, last_accessed)
            VALUES (?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                owner = excluded.owner,
                last_accessed = excluded.last_accessed
            """,
            (thread_id, owner, last_accessed),
        )
        await conn.commit()

    async def delete(self, thread_id: str) -> None:
        """删除归属记录与对话历史。"""
        self._owners.pop(thread_id, None)
        conn = self._require_conn()
        await conn.execute("DELETE FROM thread_owners WHERE thread_id = ?", (thread_id,))
        await conn.commit()
        try:
            await self._require_saver().adelete_thread(thread_id)
        except Exception as exc:  # noqa: BLE001 - 历史已不存在等情况不应阻断清理
            print(f"删除会话 {thread_id} 的历史失败：{exc}")

    async def purge_expired(self, ttl: float) -> list[str]:
        """清理超过 ttl 未访问的会话，返回被清理的 thread_id。"""
        now = time.time()
        expired = [tid for tid, (_, last) in self._owners.items() if now - last > ttl]
        for tid in expired:
            await self.delete(tid)
        return expired

    async def close(self) -> None:
        for conn in (self._owner_conn, self._checkpoint_conn):
            if conn is not None:
                try:
                    await conn.close()
                except Exception:  # noqa: BLE001 - 关闭阶段的异常不影响进程退出
                    pass
        self._owner_conn = None
        self._checkpoint_conn = None
        self._saver = None
