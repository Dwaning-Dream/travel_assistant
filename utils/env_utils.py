"""统一的环境变量加载入口。

配置文件默认放在**项目目录之外**：agent 的 FilesystemBackend 以项目根作为
root_dir，放在项目内的 `.env` 会被 agent 的 read_file / grep 读到，进而进入
模型上下文。加载顺序如下，找到第一个存在的文件就停止：

1. 环境变量 `TRAVEL_AGENT_ENV` 指向的文件（便于多环境/多实例切换）
2. 项目目录的同级文件 `<项目名>.env`，例如 `PythonProject/travel_agent.env`（推荐）
3. 项目目录内的 `.env`（兼容 clone 后直接复制模板的用法）

`override=False` 保证系统/用户级环境变量的优先级始终最高，配置文件只补缺。

多环境隔离（`TRAVEL_AGENT_ENV_NAME=prod` 时生效）：

- **禁用隐式回退**：只读 `TRAVEL_AGENT_ENV` 显式指定的文件，不再尝试 2、3 两个
  候选。否则把项目拷到服务器、旁边恰好放着一份同名 env，就会静默加载开发配置。
- **缺配置直接报错**：文件不加载、系统环境变量也没提供必需项时抛
  ``EnvironmentConfigError``，不允许带着半套配置启动。
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# utils/env_utils.py -> utils/ -> 项目根
PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 环境名：dev（默认）/ staging / prod
ENV_NAME_VAR = "TRAVEL_AGENT_ENV_NAME"
# 显式指定的配置文件路径，优先级最高
ENV_FILE_VAR = "TRAVEL_AGENT_ENV"
# 生产环境视为必需的安全相关变量（缺任一项即拒绝启动）
REQUIRED_SECRETS = ("ALIYUN_MODEL", "ALIYUN_API_KEY", "ALIYUN_BASE_URL")

_PROD_ALIASES = {"prod", "production", "prd"}

# 最近一次加载的结果，供启动校验判断「配置到底从哪来」
_last_source: dict[str, object] = {"path": None, "implicit": False}


class EnvironmentConfigError(RuntimeError):
    """配置不满足当前环境要求，进程应拒绝启动。"""


def get_env_name() -> str:
    """当前环境名，统一小写；``production`` / ``prd`` 归一为 ``prod``。"""
    raw = (os.environ.get(ENV_NAME_VAR) or "dev").strip().lower()
    if not raw:
        return "dev"
    return "prod" if raw in _PROD_ALIASES else raw


def is_prod() -> bool:
    return get_env_name() == "prod"


def candidate_env_files() -> list[Path]:
    """按优先级返回候选配置文件路径。

    生产环境只返回显式指定的文件——隐式回退在服务器上极易误加载开发配置。
    """
    candidates: list[Path] = []
    explicit = os.environ.get(ENV_FILE_VAR)
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if is_prod():
        # 生产：只认显式路径；没有就是没有，交给系统环境变量
        return candidates
    # 开发/测试：保留原有回退，保证 clone 后能直接用
    candidates.append(PROJECT_ROOT.parent / f"{PROJECT_ROOT.name}.env")
    candidates.append(PROJECT_ROOT / ".env")
    return candidates


def _explicit_path() -> Path | None:
    raw = os.environ.get(ENV_FILE_VAR)
    if not raw:
        return None
    try:
        return Path(raw).expanduser().resolve()
    except OSError:
        return Path(raw).expanduser()


def load_env() -> Path | None:
    """加载配置文件，返回其路径；未加载任何文件时返回 None。

    生产环境下若既没有配置文件、系统环境变量也没提供必需项，抛
    ``EnvironmentConfigError``——这种情况通常意味着密钥没配好，不能继续启动。
    """
    explicit = _explicit_path()
    loaded: Path | None = None
    for path in candidate_env_files():
        try:
            if path.is_file():
                load_dotenv(path, override=False)
                loaded = path
                break
        except OSError:
            # 路径不可读时继续尝试下一个候选，不阻断启动
            continue

    resolved = loaded.resolve() if loaded is not None else None
    _last_source["path"] = loaded
    _last_source["implicit"] = loaded is not None and resolved != explicit

    if is_prod():
        missing = [key for key in REQUIRED_SECRETS if not os.environ.get(key)]
        if missing:
            origin = f"配置文件 {loaded}" if loaded else "未加载任何配置文件"
            raise EnvironmentConfigError(
                f"生产环境（{ENV_NAME_VAR}=prod）缺少必需配置：{', '.join(missing)}。\n"
                f"当前来源：{origin}。\n"
                f"请通过 {ENV_FILE_VAR} 显式指定配置文件，或直接使用系统环境变量 / systemd "
                "EnvironmentFile 提供。生产环境不允许回退到项目同级或项目内的隐式 .env。"
            )
    return loaded


def env_file_status() -> dict[str, object]:
    """返回最近一次加载的来源信息：``{"path": Path|None, "implicit": bool}``。

    ``implicit`` 为 True 表示文件不是通过 ``TRAVEL_AGENT_ENV`` 显式指定的，
    而是走了项目同级/项目内的回退候选。
    """
    return dict(_last_source)
