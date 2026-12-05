#!/usr/bin/env python3
"""travel_agent 启动自检。

用法（在项目根目录执行）：
    uv run python check_startup.py               # 快速自检：配置 / 编译 / 导入 / 权限 / 服务启动
    uv run python check_startup.py --e2e         # 追加真实端到端查询（约 3-4 分钟）
    uv run python check_startup.py --skip-serve  # 只做静态检查，不启动服务

退出码：0 = 全部通过（或仅有提示项），1 = 至少一项失败。

脚本会自己从 Windows 用户/系统环境变量补缺，因此不需要先重启终端。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8000
BASE_URL = f"http://{HOST}:{PORT}"
ENV_KEYS = ("ALIYUN_MODEL", "ALIYUN_API_KEY", "ALIYUN_BASE_URL",
            "AMAP_WEBSERVICE_KEY", "TRAVEL_AGENT_ENV_NAME")
REQUIRED_KEYS = ("ALIYUN_MODEL", "ALIYUN_API_KEY", "ALIYUN_BASE_URL")

results: list[tuple[str, str, str]] = []  # (状态, 名称, 说明)


def record(status: str, name: str, detail: str = "") -> None:
    results.append((status, name, detail))
    print(f"[{status}] {name}" + (f" - {detail}" if detail else ""), flush=True)


def check(name: str, fn):
    """执行一项检查；fn 返回 (是否通过, 说明)、None 表示跳过，或直接抛异常。"""
    started = time.monotonic()
    try:
        outcome = fn()
        suffix = f" [{time.monotonic() - started:.1f}s]"
        if outcome is None:
            record("SKIP", name, "条件不满足，已跳过" + suffix)
            return
        passed, detail = outcome
        record("PASS" if passed else "FAIL", name, str(detail) + suffix)
    except Exception as exc:  # noqa: BLE001 - 自检脚本需要捕获一切并继续
        record("FAIL", name, f"{type(exc).__name__}: {exc} [{time.monotonic() - started:.1f}s]")


# ---------------------------------------------------------------- 环境变量

def inject_windows_env() -> None:
    """从注册表补缺环境变量：进程已有值 > HKCU > HKLM > 配置文件。"""
    if sys.platform != "win32":
        return
    import winreg

    hives = (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    )
    for hive, subkey in hives:
        try:
            key = winreg.OpenKey(hive, subkey)
        except OSError:
            continue
        with key:
            for name in ENV_KEYS:
                if os.environ.get(name):
                    continue
                try:
                    value, _ = winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                if value and isinstance(value, str):
                    os.environ[name] = value


def load_project_env():
    """先注册表、后配置文件，保证真实值不会被占位符覆盖。"""
    inject_windows_env()
    from utils.env_utils import load_env

    return load_env()


# ---------------------------------------------------------------- 静态检查

def check_layout():
    required = [
        ROOT / "app.py",
        ROOT / "api/agent_service.py",
        ROOT / "pages/index.html",
        ROOT / "memory/AGENTS.md",
        ROOT / "skills/amap-lbs-skill/SKILL.md",
        ROOT / "utils/env_utils.py",
        ROOT / "pyproject.toml",
    ]
    missing = [str(p.relative_to(ROOT)) for p in required if not p.is_file()]
    return not missing, "缺少 " + ", ".join(missing) if missing else f"{len(required)} 个关键文件齐全"


def check_config(env_file, env_error=None):
    missing, placeholders, bad_url = [], [], []
    for key in REQUIRED_KEYS:
        value = os.environ.get(key)
        if not value:
            missing.append(key)
        elif value.startswith("your_"):
            placeholders.append(key)
    base = os.environ.get("ALIYUN_BASE_URL", "")
    if base and not base.startswith(("http://", "https://")):
        bad_url.append("ALIYUN_BASE_URL 缺少 http(s):// 前缀")
    detail = []
    if env_error is not None:
        detail.append("配置加载被拒绝：" + str(env_error).splitlines()[0])
    if env_file:
        detail.append(f"配置文件 {env_file.name}")
    elif env_error is None:
        detail.append("未找到配置文件（可只靠环境变量）")
    if missing:
        detail.append("缺失 " + ", ".join(missing))
    if placeholders:
        detail.append("仍为占位符 " + ", ".join(placeholders))
    if bad_url:
        detail.extend(bad_url)
    ok = not (missing or placeholders or bad_url) and env_error is None
    # 只报状态，不打印任何密钥值
    if ok and os.environ.get("ALIYUN_API_KEY"):
        detail.append("API Key 已设置")
    return ok, "; ".join(detail)


def check_compile():
    proc = subprocess.run(
        [sys.executable, "-m", "compileall", "-q", "app.py", "api", "core", "utils"],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    ok = proc.returncode == 0
    return ok, proc.stderr.strip()[-300:] if not ok else "语法检查通过"


def check_import():
    import app  # noqa: F401 - 导入本身即检查依赖与初始化

    return app.main_agent is None, "模块导入正常，main_agent 等待 lifespan 注入"


def check_environment():
    """三道闸的静态预演：环境名、配置来源、密钥指纹。

    与 ``api.config.Settings.assert_environment`` 走同一套判定，因此这里通过
    就等于服务能通过启动校验（反之亦然）。
    """
    from api.config import load_settings
    from utils.env_utils import env_file_status, get_env_name

    name = get_env_name()
    status = env_file_status()
    source = status.get("path")
    if source is None:
        origin = "系统环境变量"
    elif status.get("implicit"):
        origin = f"隐式文件 {Path(source).name}"
    else:
        origin = f"显式文件 {Path(source).name}"

    try:
        settings = load_settings()
    except Exception as exc:  # noqa: BLE001 - 需要把拒绝启动的原因原样报出来
        first_line = str(exc).splitlines()[0].rstrip("：:")
        return False, f"环境={name} 来源={origin}；{first_line}"

    fingerprint = settings.actual_key_fingerprint[:8] or "未设置"
    if settings.key_fingerprint:
        fp_note = f"指纹 {fingerprint}（与登记值一致）"
    else:
        fp_note = f"指纹 {fingerprint}（dev 无需登记）"
    return True, f"环境={name} 来源={origin} {fp_note}"


def check_permissions():
    from deepagents.backends import FilesystemBackend
    from deepagents.middleware.filesystem import _permission_error

    from app import FS_PERMISSIONS

    backend = FilesystemBackend(root_dir=str(ROOT), virtual_mode=True)
    cases = [
        # 密钥：读写都拒
        ("read", "/.env", True),
        ("read", "/skills/amap-lbs-skill/config.json", True),
        ("read", "/deploy/new.key", True),
        # 源码与配置：读也拒绝（白名单之外）
        ("read", "/app.py", True),
        ("read", "/pyproject.toml", True),
        ("write", "/app.py", True),
        ("write", "/pages/index.html", True),
        # 显式放行：技能说明、记忆、产物
        ("read", "/skills/amap-lbs-skill/SKILL.md", False),
        ("read", "/memory/AGENTS.md", False),
        ("write", "/api/test_map.html", False),
        ("write", "/tmp/note.md", False),
    ]
    failed = []
    for operation, path, should_deny in cases:
        denied = _permission_error(FS_PERMISSIONS, operation, backend, path) is not None
        if denied != should_deny:
            failed.append(f"{operation} {path} 期望{'拒绝' if should_deny else '放行'}")
    return not failed, "; ".join(failed) if failed else f"{len(cases)} 条权限规则符合预期"


def check_ignored():
    proc = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], cwd=ROOT,
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return True, "尚非 git 仓库，跳过"
    targets = [".env", ".venv/", ".idea/", "large_tool_results/", "tmp/",
               "skills/amap-lbs-skill/config.json"]
    leaked = [t for t in targets if subprocess.run(
        ["git", "check-ignore", "-q", t], cwd=ROOT, capture_output=True
    ).returncode != 0]
    return not leaked, "未被忽略: " + ", ".join(leaked) if leaked else "关键敏感路径均已忽略"


# ---------------------------------------------------------------- 服务检查

def port_open() -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((HOST, PORT)) == 0


def http_get(path: str, timeout: int = 10):
    with urllib.request.urlopen(BASE_URL + path, timeout=timeout) as resp:
        return resp.status, resp.read()


def auth_token() -> str | None:
    """取环境里配置的第一个访问令牌（与服务进程共用同一份配置）。"""
    raw = os.environ.get("TRAVEL_AGENT_API_KEYS", "").strip()
    if not raw:
        return None
    first = raw.split(",")[0].strip()
    token = first.partition(":")[0].strip()
    return token or None


def http_post_json(path: str, payload: dict, *, token: str | None = None,
                   timeout: int = 10):
    """POST JSON，返回 (状态码, 响应体)；4xx/5xx 也返回状态码而不抛异常。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        BASE_URL + path, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def wait_for_service(proc, log_path: Path, timeout: int = 180) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        if port_open():
            try:
                status, _ = http_get("/index")
                if status == 200:
                    return True
            except (urllib.error.URLError, OSError):
                pass
        time.sleep(0.5)
    return False


def stop_service(proc) -> None:
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # 走进程组，让 lifespan 优雅退出
        else:
            proc.terminate()
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        proc.kill()
        proc.wait(timeout=10)


def check_service():
    if port_open():
        return False, f"端口 {PORT} 已被占用，请先停掉现有服务"

    log = tempfile.NamedTemporaryFile(mode="w+", prefix="travel_agent_startup_",
                                      suffix=".log", delete=False, encoding="utf-8")
    log_path = Path(log.name)
    log.close()
    env = os.environ.copy()
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = None
    try:
        with log_path.open("a", encoding="utf-8") as stream:
            proc = subprocess.Popen(
                [sys.executable, "-m", "api.agent_service"],
                cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
        if not wait_for_service(proc, log_path):
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-600:]
            return False, "服务未在 180 秒内就绪；日志末尾：" + tail.replace("\n", " | ")

        text = log_path.read_text(encoding="utf-8", errors="replace")
        if "票务工具初始化成功" in text:
            note = "MCP 12306 初始化成功"
        elif "票务工具初始化失败" in text:
            note = "MCP 不可用，已降级（服务仍可启动，但无法查实时车次）"
        else:
            note = "启动日志未包含票务初始化信息"
        return True, f"/index 200，{note}"
    finally:
        if proc is not None:
            stop_service(proc)
        for _ in range(20):
            if not port_open():
                break
            time.sleep(0.25)
        log_path.unlink(missing_ok=True)


def check_e2e():
    if not port_open():
        return False, "服务未运行，无法执行端到端查询"

    query = "南京一日游，预算700"
    status, body = http_post_json(
        "/api/query_agent", {"query": query}, token=auth_token(), timeout=300
    )
    if status != 200:
        return False, f"HTTP {status}"
    data = json.loads(body)
    answer = data.get("answer") or ""
    thread_id = data.get("thread_id")
    if not thread_id or not answer:
        return False, "响应缺少 thread_id 或 answer"
    return True, (f"HTTP 200，{len(answer)} 字，thread_id={thread_id}；"
                  + ("含程序核算" if "【程序核算】" in answer else "未含程序核算"))


def check_api_security():
    """认证生效性：仅在配置了访问令牌时才有意义。"""
    token = auth_token()
    if token is None:
        return None  # 未配置令牌 → 服务不校验身份，本项跳过

    status, _ = http_post_json("/api/query_agent", {"query": "x"}, timeout=10)
    if status != 401:
        return False, f"无令牌请求未返回 401（实际 {status}）"

    status, _ = http_post_json(
        "/api/query_agent", {"query": "x"}, token="invalid-token-xxxxxxxx", timeout=10
    )
    if status != 401:
        return False, f"错误令牌未返回 401（实际 {status}）"

    return True, "无令牌与错误令牌均被拒绝（401）"


# ---------------------------------------------------------------- 主流程

def main() -> int:
    parser = argparse.ArgumentParser(description="travel_agent 启动自检")
    parser.add_argument("--e2e", action="store_true", help="追加真实端到端查询（约 3-4 分钟）")
    parser.add_argument("--skip-serve", action="store_true", help="只做静态检查，不启动服务")
    args = parser.parse_args()

    started = time.monotonic()
    print(f"travel_agent 启动自检 | 目录 {ROOT}\n")

    env_file, env_error = None, None
    try:
        env_file = load_project_env()
    except Exception as exc:  # noqa: BLE001 - 生产配置不全时也要把结论报出来
        env_error = exc

    check("1. 项目结构", check_layout)
    check("2. 环境变量", lambda: check_config(env_file, env_error))
    check("3. 环境与密钥指纹", check_environment)
    check("4. 语法编译", check_compile)
    check("5. 模块导入", check_import)
    check("6. 文件权限", check_permissions)
    check("7. Git 忽略规则", check_ignored)

    if not args.skip_serve:
        check("8. 服务启动与首页", check_service)
        if args.e2e:
            # e2e 需要服务在线：单独再起一个进程，避免与检查 7 的生命周期纠缠
            log = tempfile.NamedTemporaryFile(mode="w+", prefix="travel_agent_e2e_",
                                              suffix=".log", delete=False, encoding="utf-8")
            log_path = Path(log.name)
            log.close()
            proc = subprocess.Popen(
                [sys.executable, "-m", "api.agent_service"], cwd=ROOT,
                env=os.environ.copy(), stdout=log_path.open("a", encoding="utf-8"),
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            try:
                if wait_for_service(proc, log_path):
                    check("9. 接口安全", check_api_security)
                    check("10. 真实查询", check_e2e)
                else:
                    record("FAIL", "10. 真实查询", "e2e 服务未就绪")
            finally:
                stop_service(proc)
                for _ in range(20):
                    if not port_open():
                        break
                    time.sleep(0.25)
                log_path.unlink(missing_ok=True)

    failed = [r for r in results if r[0] == "FAIL"]
    passed = len([r for r in results if r[0] == "PASS"])
    total = len([r for r in results if r[0] != "SKIP"])
    skipped = len(results) - total
    elapsed = time.monotonic() - started
    skip_note = f"，跳过 {skipped} 项" if skipped else ""
    print(f"\n==== {passed}/{total} 项通过{skip_note} | 耗时 {elapsed:.1f}s ====")
    if failed:
        print("失败项：" + ", ".join(r[1] for r in failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
