"""服务层配置：全部来自环境变量，带安全默认值。

设计原则：
1. 默认只监听回环地址，且不预设任何访问令牌；
2. 一旦配置了令牌（``TRAVEL_AGENT_API_KEYS``），接口强制认证；
3. 未配置令牌却把服务绑到非回环地址时，启动直接失败——避免"忘了配就裸奔"；
4. 生产环境（``TRAVEL_AGENT_ENV_NAME=prod``）另有三道闸，见 ``assert_environment``。
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sys
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from utils.env_utils import (
    ENV_FILE_VAR,
    ENV_NAME_VAR,
    env_file_status,
    get_env_name,
    load_env,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 回环地址：未启用认证时只允许绑这些
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# 指纹生成命令（写进报错信息，避免用户再去翻文档）
FINGERPRINT_HINT = (
    "python -c \"import hashlib,os;"
    "print(hashlib.sha256(os.environ['ALIYUN_API_KEY'].encode()).hexdigest())\""
)


def _env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是整数，当前为 {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"环境变量 {name} 不能小于 {minimum}，当前为 {value}")
    return value


def _env_float(name: str, default: float, *, minimum: float = 1.0) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是数字，当前为 {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"环境变量 {name} 不能小于 {minimum}，当前为 {value}")
    return value


def parse_api_keys(raw: str) -> dict[str, str]:
    """解析 ``token:owner,token:owner`` 形式的令牌表。

    返回 ``{token: owner}``；同一个 owner 可以对应多个 token（多设备）。
    """
    keys: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair:
            continue
        token, sep, owner = pair.partition(":")
        token, owner = token.strip(), owner.strip()
        if not sep or not token or not owner:
            raise ValueError(
                f"TRAVEL_AGENT_API_KEYS 格式应为 token:owner,token:owner，当前片段为 {pair!r}"
            )
        existing = keys.get(token)
        if existing is not None and existing != owner:
            raise ValueError(f"同一个令牌被映射到多个 owner：{existing} / {owner}")
        keys[token] = owner
    return keys


class Settings(BaseModel):
    """一次启动内不可变的运行配置。"""

    model_config = ConfigDict(frozen=True)

    env_name: str = "dev"
    key_fingerprint: str = ""
    api_keys: dict[str, str] = Field(default_factory=dict)
    cors_origins: list[str] = Field(default_factory=list)
    request_timeout: float = 300.0
    rate_limit: int = 10
    rate_window: float = 60.0
    max_concurrency: int = 4
    session_ttl: float = 3600.0
    checkpoint_db: Path = PROJECT_ROOT / "tmp" / "sessions.sqlite"
    host: str = "127.0.0.1"
    port: int = 8000

    @field_validator("cors_origins")
    @classmethod
    def _no_wildcard(cls, value: list[str]) -> list[str]:
        if any(origin == "*" for origin in value):
            raise ValueError("CORS 白名单不允许使用 *，请写明具体域名")
        return value

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_keys)

    @property
    def is_prod(self) -> bool:
        return self.env_name == "prod"

    @property
    def binds_loopback(self) -> bool:
        return self.host in LOOPBACK_HOSTS

    @property
    def actual_key_fingerprint(self) -> str:
        """当前 ``ALIYUN_API_KEY`` 的 SHA256，未设置时为空串。

        指纹本身不是秘密，可以写进配置与日志；只暴露前 8 位即可。
        """
        key = os.environ.get("ALIYUN_API_KEY", "")
        return hashlib.sha256(key.encode()).hexdigest() if key else ""

    def describe(self) -> str:
        """启动横幅：只报告环境、指纹前 8 位、认证状态，绝不打印密钥。"""
        fingerprint = self.actual_key_fingerprint[:8] or "未设置"
        auth = "已启用" if self.auth_enabled else "未启用"
        return (
            f"环境={self.env_name} 密钥指纹={fingerprint} "
            f"认证={auth} 监听={self.host}:{self.port}"
        )

    def assert_environment(self) -> None:
        """环境隔离的三道闸，任一不满足即拒绝启动。

        1. 环境名与监听地址一致：对外监听必须是 ``prod``；
        2. 密钥指纹匹配：生产登记的 SHA256 与当前 Key 不符时拒绝（防误用开发密钥）；
        3. 生产禁止隐式回退：配置不能来自项目同级/项目内的回退文件。
        """
        problems: list[str] = []

        # 闸一：对外监听必须显式声明为生产
        if not self.binds_loopback and not self.is_prod:
            problems.append(
                f"服务将绑定到 {self.host}（非回环地址），但 {ENV_NAME_VAR}={self.env_name}。"
                f"对外提供服务必须显式设置 {ENV_NAME_VAR}=prod"
            )

        # 闸三：生产环境的配置来源必须显式
        status = env_file_status()
        source = status.get("path")
        if self.is_prod and status.get("implicit"):
            problems.append(
                f"生产环境加载了隐式配置文件 {source}（未经 {ENV_FILE_VAR} 显式指定），"
                f"可能误用了开发配置。请设置 {ENV_FILE_VAR}=<生产配置文件绝对路径>，"
                "或改用 systemd EnvironmentFile / 容器 secret 直接注入环境变量"
            )

        # 闸二：密钥指纹
        expected = self.key_fingerprint
        actual = self.actual_key_fingerprint
        if expected and not actual:
            problems.append("已登记 ALIYUN_API_KEY_SHA256，但未读到 ALIYUN_API_KEY")
        if self.is_prod and not expected:
            problems.append(
                "生产环境必须登记 ALIYUN_API_KEY_SHA256（当前 API Key 的 SHA256），"
                f"用于拦截误用开发密钥。生成方式：\n    {FINGERPRINT_HINT}"
            )
        if expected and actual and not secrets.compare_digest(expected, actual):
            problems.append(
                f"ALIYUN_API_KEY 指纹不匹配：当前 {actual[:8]}…，登记 {expected[:8]}…。"
                "多半是把开发密钥贴到了生产配置里"
            )

        # 生产环境不允许无认证对外服务
        if self.is_prod and not self.auth_enabled:
            problems.append("生产环境必须配置 TRAVEL_AGENT_API_KEYS，否则接口无认证")

        if problems:
            detail = "\n".join(f"  - {item}" for item in problems)
            raise RuntimeError(f"启动校验未通过，已拒绝启动：\n{detail}")

    def assert_safe_binding(self) -> None:
        """未启用认证时禁止对外监听。"""
        if not self.auth_enabled and not self.binds_loopback:
            raise RuntimeError(
                f"服务将绑定到 {self.host}（非回环地址），但未配置 TRAVEL_AGENT_API_KEYS。\n"
                "这会让任何人都能调用接口并消耗模型额度。请二选一：\n"
                "  1) 配置 TRAVEL_AGENT_API_KEYS=令牌:用户名（可多个，逗号分隔）\n"
                "  2) 保持 TRAVEL_AGENT_HOST=127.0.0.1，仅本机访问"
            )


def load_settings() -> Settings:
    """从环境变量构造配置。启动时调用一次，不满足环境约束直接抛错。"""
    # 幂等：配置已加载时只是重复确认一遍，保证单独 import 本模块也能拿到变量
    load_env()

    raw_keys = _env_str("TRAVEL_AGENT_API_KEYS")
    raw_origins = _env_str(
        "TRAVEL_AGENT_CORS_ORIGINS",
        "http://127.0.0.1:8000,http://localhost:8000",
    )
    origins = [item.strip().rstrip("/") for item in raw_origins.split(",") if item.strip()]

    settings = Settings(
        env_name=get_env_name(),
        key_fingerprint=_env_str("ALIYUN_API_KEY_SHA256").lower(),
        api_keys=parse_api_keys(raw_keys),
        cors_origins=origins,
        request_timeout=_env_float("TRAVEL_AGENT_REQUEST_TIMEOUT", 300.0),
        rate_limit=_env_int("TRAVEL_AGENT_RATE_LIMIT", 10),
        rate_window=_env_float("TRAVEL_AGENT_RATE_WINDOW", 60.0),
        max_concurrency=_env_int("TRAVEL_AGENT_MAX_CONCURRENCY", 4),
        session_ttl=_env_float("TRAVEL_AGENT_SESSION_TTL", 3600.0),
        checkpoint_db=Path(
            _env_str("TRAVEL_AGENT_CHECKPOINT_DB", str(PROJECT_ROOT / "tmp" / "sessions.sqlite"))
        ),
        host=_env_str("TRAVEL_AGENT_HOST", "127.0.0.1"),
        port=_env_int("TRAVEL_AGENT_PORT", 8000, minimum=1),
    )

    # 环境隔离的三道闸：环境名 / 配置来源 / 密钥指纹
    settings.assert_environment()

    if not settings.auth_enabled:
        print(
            "⚠ 未配置 TRAVEL_AGENT_API_KEYS：接口不校验身份，仅允许绑定回环地址。",
            file=sys.stderr,
        )
    return settings
