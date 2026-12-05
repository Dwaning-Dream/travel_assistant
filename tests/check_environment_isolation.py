"""环境隔离三道闸的自动化验证（全部使用假密钥，不读取真实配置）。

覆盖：
1. 环境名与监听地址不一致 → 拒绝启动
2. 生产未登记密钥指纹 → 拒绝启动
3. 指纹与当前密钥不匹配 → 拒绝启动
4. 生产无显式配置来源且无环境变量 → 拒绝启动
5. 生产加载隐式配置文件 → 拒绝启动
6. 生产配置完整 → 放行
7. 开发默认配置 → 放行

用法：uv run python tests/check_environment_isolation.py
退出码：0 = 全部符合预期，1 = 有失败项。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAKE_KEY = "sk-fake-dev-0000000000000000"
FAKE_MODEL = "fake-model"
FAKE_BASE_URL = "https://example.invalid/v1"

BASE = {
    "ALIYUN_MODEL": FAKE_MODEL,
    "ALIYUN_API_KEY": FAKE_KEY,
    "ALIYUN_BASE_URL": FAKE_BASE_URL,
    "TRAVEL_AGENT_API_KEYS": "tok-test-1234567890:alice",
    "TRAVEL_AGENT_HOST": "127.0.0.1",
}
# 子进程启动前清掉，避免父进程的真实配置干扰判定
CLEAR = (
    "TRAVEL_AGENT_ENV_NAME", "TRAVEL_AGENT_ENV", "ALIYUN_API_KEY_SHA256",
    "ALIYUN_MODEL", "ALIYUN_API_KEY", "ALIYUN_BASE_URL",
)
RUNNER = (
    "from api.config import load_settings\n"
    "s = load_settings()\n"
    "print('RESULT', s.describe())\n"
)

results: list[bool] = []


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def run_with_env(extra: dict[str, str]) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k not in CLEAR}
    env.update(extra)
    proc = subprocess.run(
        [sys.executable, "-c", RUNNER], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def report(ok: bool, name: str, detail: str) -> None:
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    print(f"        {detail}")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="travel_agent_gates_"))
    prod_env = workdir / "prod.env"
    prod_env.write_text(
        f"ALIYUN_MODEL={FAKE_MODEL}\nALIYUN_API_KEY={FAKE_KEY}\nALIYUN_BASE_URL={FAKE_BASE_URL}\n",
        encoding="utf-8",
    )

    cases = [
        ("闸一 · 对外监听但环境名是 dev", {"TRAVEL_AGENT_HOST": "0.0.0.0"}, False, "必须显式设置"),
        ("闸二 · 生产未登记指纹",
         {"TRAVEL_AGENT_ENV_NAME": "prod", "TRAVEL_AGENT_ENV": str(prod_env)}, False, "必须登记"),
        ("闸二 · 指纹与当前密钥不匹配",
         {"TRAVEL_AGENT_ENV_NAME": "prod", "TRAVEL_AGENT_ENV": str(prod_env),
          "ALIYUN_API_KEY_SHA256": fingerprint("sk-some-other-key")}, False, "指纹不匹配"),
        ("闸三 · 生产无显式来源且无环境变量",
         {"TRAVEL_AGENT_ENV_NAME": "prod", "ALIYUN_MODEL": "", "ALIYUN_API_KEY": "",
          "ALIYUN_BASE_URL": ""}, False, "缺少必需配置"),
        ("正向 · 生产配置完整应放行",
         {"TRAVEL_AGENT_ENV_NAME": "prod", "TRAVEL_AGENT_ENV": str(prod_env),
          "ALIYUN_API_KEY_SHA256": fingerprint(FAKE_KEY)}, True, "环境=prod"),
        ("正向 · 开发默认配置应放行", {}, True, "环境=dev"),
    ]

    try:
        for name, extra, should_pass, keyword in cases:
            code, output = run_with_env({**BASE, **extra})
            passed = (code == 0) == should_pass
            hit = keyword in output
            detail = next(
                (ln.strip() for ln in output.splitlines() if keyword in ln),
                output.splitlines()[-1] if output else "(无输出)",
            )
            report(passed and hit, name,
                   f"退出码={code} 期望={'放行' if should_pass else '拒绝'} | {detail[:150]}")
    finally:
        prod_env.unlink(missing_ok=True)
        workdir.rmdir()

    # 闸三的另一半：隐式来源检测（进程内单测，避免真的往项目旁写文件）
    import api.config as config

    original = config.env_file_status
    try:
        config.env_file_status = lambda: {"path": Path("/tmp/travel_agent.env"), "implicit": True}
        try:
            config.Settings(
                env_name="prod",
                api_keys={"token-placeholder": "alice"},
                key_fingerprint=fingerprint(FAKE_KEY),
            ).assert_environment()
            report(False, "闸三 · 生产加载隐式来源被拦截", "未拦截，配置被放行")
        except RuntimeError as exc:
            text = str(exc)
            ok = "隐式配置文件" in text
            first = next((ln.strip() for ln in text.splitlines() if "隐式" in ln), text[:150])
            report(ok, "闸三 · 生产加载隐式来源被拦截", first[:150])
    finally:
        config.env_file_status = original

    print(f"\n==== {sum(results)}/{len(results)} 项通过 ====")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
