"""MCP 会话管理：进程内复用一条常驻连接。

背景
----
langchain_mcp_adapters 的 ``MultiServerMCPClient.get_tools()`` 每次调用都会
新起一个 stdio 子进程去做 ``tools/list``，而工具真正执行时（session 传 None +
connection）还会再起一个。mcp-server-12306 启动要加载 3000+ 车站数据，
一次请求能拉起 3 轮、每轮 2~3 个进程，白白多花好几秒。

做法
----
应用启动时建立一条 stdio 会话并一直持有，之后所有工具调用复用同一条连接，
应用退出时统一关闭。

会话由后台 task（``MCPSession._hold``）持有，而不是在主 task 里 ``async with``：
stdio 传输内部用 anyio TaskGroup，其进入和退出必须在同一个 task 内完成，
否则关闭时会报 "Attempted to exit cancel scope in a different task"。

按事件循环隔离
--------------
stdio 子进程绑定在创建它的事件循环上。本项目有两个入口——``app.py`` 用
``asyncio.run`` 起一个循环，FastAPI 由 uvicorn 起另一个——所以会话按事件循环
分别缓存，避免跨循环使用导致调用失败。
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from functools import lru_cache
from pathlib import Path

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools

# 12306 MCP 服务在 MultiServerMCPClient 里的注册名
SERVER_NAME = "12306-mcp"

# 项目根目录（不依赖进程 cwd，避免从别的目录启动时找错位置）
PROJECT_ROOT = Path(__file__).resolve().parents[1]

# MCP 子进程的专用工作目录。
#
# mcp-server-12306 的 utils/config.py 用相对路径 ``Path(".env")`` 判断配置是否存在，
# 不存在就打一条 warning。这条日志出现在它自己的 ``logging.basicConfig`` 之前，
# 走的是 logging 的 lastResort 处理器，用 LOG_LEVEL 之类的环境变量压不掉。
# 给它一个固定工作目录、里面放一个空 .env，既消掉噪音，也避免它真的去读项目配置。
MCP_ENV_DIR = PROJECT_ROOT / "tmp" / "mcp-env"

# 空 .env 的占位内容：文件存在即可，解析结果为默认配置
_ENV_PLACEHOLDER = (
    "# 供 mcp-server-12306 读取的空配置，"
    "仅用于避免它在工作目录下反复提示 .env 不存在\n"
)

# 事件循环 -> 常驻会话
_sessions: dict[asyncio.AbstractEventLoop, "MCPSession"] = {}
# 事件循环 -> 建立会话用的锁，避免同一循环内并发请求重复建连
_locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}


def _prepare_env_dir() -> Path:
    """准备好子进程工作目录并返回路径。

    优先用项目内 ``tmp/mcp-env``；项目目录只读时退回系统临时目录，
    避免因为建不了目录让票务工具整体降级。幂等，可重复调用。
    """
    candidates = (
        MCP_ENV_DIR,
        Path(tempfile.gettempdir()) / "travel_agent-mcp-env",
    )
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            env_file = candidate / ".env"
            if not env_file.exists():
                # 文件存在时 mcp-server-12306 走 "加载配置" 分支，而这行 info
                # 又因为它的 logging 尚未配置而被丢弃，等于完全静默。
                env_file.write_text(_ENV_PLACEHOLDER, encoding="utf-8")
            return candidate
        except OSError:
            continue
    raise RuntimeError("无法创建 MCP 子进程的工作目录（项目目录与临时目录均不可写）")


@lru_cache(maxsize=1)
def get_mcp_client() -> MultiServerMCPClient:
    """构造 MCP 客户端配置。

    这里只创建配置容器，不会启动任何进程；真正的连接由 ``MCPSession`` 建立。
    """
    # 用 shutil.which 动态解析 uvx：优先用 PATH 里找到的绝对路径，
    # 避免 Windows 下子进程 CreateProcess 找不到可执行文件（npx 曾踩过这个坑）。
    uvx = shutil.which("uvx") or shutil.which("uvx.exe") or "uvx"
    return MultiServerMCPClient(
        {
            SERVER_NAME: {
                "transport": "stdio",
                "command": uvx,
                "args": ["mcp-server-12306"],
                # 隔离工作目录：见 _prepare_env_dir 的说明
                "cwd": str(_prepare_env_dir()),
                # Windows 上子进程默认按 GBK 写 stderr，父进程按 UTF-8 读，
                # 中文日志会变成乱码。强制子进程用 UTF-8 输出。
                # stdio 传输会把这里的值合并进默认白名单环境（不替换），
                # 所以不会把 API Key 之类的变量带给第三方进程。
                "env": {"PYTHONIOENCODING": "utf-8"},
            }
        }
    )


class MCPSession:
    """一条常驻 MCP 会话，生命周期跨越多次工具调用。"""

    def __init__(self, client: MultiServerMCPClient, server_name: str) -> None:
        self._client = client
        self._server_name = server_name
        self._task: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None
        self._ready: asyncio.Event | None = None
        self._error: BaseException | None = None
        self.tools: list[BaseTool] = []

    @property
    def alive(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """启动后台 task 并等待握手 + 工具列表就绪。"""
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._task = asyncio.create_task(
            self._hold(), name=f"mcp-session:{self._server_name}"
        )
        await self._ready.wait()
        if self._error is not None:
            await self.close()
            error = self._error
            # 取消不是"可降级"的普通错误，转成 RuntimeError 交给上层捕获
            if isinstance(error, asyncio.CancelledError):
                raise RuntimeError(f"MCP 会话在初始化阶段被取消：{error}") from error
            raise error

    async def _hold(self) -> None:
        """持有会话直到 close() 被调用。

        进入和退出都在这个 task 内完成，满足 anyio TaskGroup 的同 task 要求。
        """
        try:
            async with self._client.session(self._server_name) as session:
                self.tools = await load_mcp_tools(session)
                if not self.tools:
                    raise RuntimeError("MCP 会话已建立，但服务未返回任何工具")
                self._ready.set()
                stop = self._stop
                if stop is None:  # 理论上不会发生：start() 先建好 Event 再起 task
                    raise RuntimeError("MCP 会话缺少退出信号，拒绝进入常驻状态")
                await stop.wait()
        except asyncio.CancelledError:
            self._error = asyncio.CancelledError("MCP 会话在初始化阶段被取消")
            self._ready.set()
            raise
        except BaseException as exc:  # noqa: BLE001 - 需要把启动失败回传给调用方
            self._error = exc
            self._ready.set()

    async def close(self) -> None:
        """通知后台 task 退出，等它关掉子进程。

        重复调用安全；启动失败后再调用也安全。
        """
        if self._stop is not None:
            self._stop.set()
        task, self._task = self._task, None
        if task is None:
            return
        try:
            await asyncio.wait_for(task, timeout=10)
        except asyncio.TimeoutError:
            # 子进程卡在退出流程：强制取消，避免拖住应用关机
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        except Exception:  # noqa: BLE001 - 关闭阶段的异常不该影响主流程
            pass


async def get_ticket_tools() -> list[BaseTool]:
    """返回 12306 工具列表。

    首次调用时建立长连接（约数秒，加载车站数据），之后直接复用已加载好的
    工具对象，不再启动新进程。连接意外断开时会重建一次。
    """
    loop = asyncio.get_running_loop()
    lock = _locks.setdefault(loop, asyncio.Lock())
    async with lock:
        session = _sessions.get(loop)
        if session is not None and session.alive:
            return session.tools
        if session is not None:
            await session.close()
            _sessions.pop(loop, None)
        # 每次建连前确保工作目录存在：tmp/ 可能被清理过
        _prepare_env_dir()
        session = MCPSession(get_mcp_client(), SERVER_NAME)
        await session.start()
        _sessions[loop] = session
        return session.tools


async def shutdown_mcp() -> None:
    """关闭当前事件循环上的常驻会话（应用退出时调用）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    session = _sessions.pop(loop, None)
    _locks.pop(loop, None)
    if session is not None:
        await session.close()


def is_session_active() -> bool:
    """当前事件循环上是否已有活的常驻会话（供自检脚本使用）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    session = _sessions.get(loop)
    return session is not None and session.alive
