# 安全加固记录

本项目是本地运行 / 内网演示级别的应用，未经加固不适合直接暴露到公网。下面记录已完成的服务层加固项、验证方式，以及对外部署时的额外前提。

## 已完成

| # | 项目 | 做法 | 验证 |
| --- | --- | --- | --- |
| 1 | 认证与会话归属 | `Authorization: Bearer` 令牌表（`令牌:用户名`），`owner` 由令牌解析而非调用方自报；逐个 `compare_digest` 比对不提前返回 | 无令牌 / 错令牌 → 401；跨 owner 访问 → 403 |
| 2 | CORS 白名单 | `TRAVEL_AGENT_CORS_ORIGINS` 控制，配置层拒绝 `*`；`allow_credentials=False`，只放 GET/POST 与 `Authorization`、`Content-Type` | 非白名单来源无 `access-control-allow-origin` |
| 3 | POST 传参 | `POST /api/query_agent` + Pydantic 请求体（`query` 1–4000 字），问题不进 URL | 旧 GET 路径已下线 |
| 4 | 超时与限流 | `asyncio.wait_for` 默认 300s → 504；按 owner 滑动窗口 10 次/60s → 429 + `Retry-After`；全局并发 4，饱和即拒 | 慢实现 → 504；超阈值 → 429 |
| 5 | 会话持久化 | `AsyncSqliteSaver` + `thread_owners` 表落同一 SQLite，两连接各自事务；启动时恢复归属表 | 重启后用旧 `thread_id` 可续接多轮 |
| 6 | 文件权限白名单 | 只读 `skills/**`、`memory/**`、`pages/**`，只读写 `*.html`、`/tmp/**`，其余全拒；`summary_agent` 单独声明 | 读源码 / 密钥拒绝，写 pages 拒绝 |
| 7 | 环境隔离三道闸 | 非回环监听必须 `ENV_NAME=prod`；生产必须登记并匹配 `ALIYUN_API_KEY_SHA256`；生产只读 `TRAVEL_AGENT_ENV` 显式来源 | 5 种错配全部拒绝启动 |

对应自动化用例（纯离线，不使用真实密钥、不调用模型）：

```bash
uv run python tests/check_deployment.py            # 1—6 项，29 条
uv run python tests/check_environment_isolation.py # 第 7 项，7 条
```

## 对外部署时的额外前提

**密钥**：开发与生产各签发一套（阿里云 API Key 可建多支，高德建独立应用），互不复用。生产配置里登记 `ALIYUN_API_KEY_SHA256`：

```bash
python -c "import hashlib,os;print(hashlib.sha256(os.environ['ALIYUN_API_KEY'].encode()).hexdigest())"
```

**配置注入**：优先用 systemd / 容器 secret 直接注入进程环境；用文件时须显式指定路径，权限 640。

```ini
# /etc/systemd/system/travel_agent.service
[Service]
EnvironmentFile=/etc/travel_agent/travel_agent.env
```

```ini
# /etc/travel_agent/travel_agent.env
TRAVEL_AGENT_ENV_NAME=prod
TRAVEL_AGENT_ENV=/etc/travel_agent/travel_agent.env
ALIYUN_API_KEY_SHA256=<当前生产 Key 的 SHA256>
TRAVEL_AGENT_API_KEYS=<至少 32 位随机串>:alice
TRAVEL_AGENT_HOST=0.0.0.0
TRAVEL_AGENT_CORS_ORIGINS=https://your-domain.example.com
```

由于加载用 `override=False`，systemd 注入的变量优先级高于任何 env 文件——服务器上误放了开发配置也覆盖不掉生产值。启动横幅会打印 `配置就绪 | 环境=prod 密钥指纹=a1b2c3d4 认证=已启用 监听=...`，可现场核对。

**轮换**：`TRAVEL_AGENT_API_KEYS` 支持多枚令牌并存，先加新的、部署、前端切换，再删旧的，无需中断。

## 尚未覆盖

- 令牌静态配置，改令牌需重启；无过期、吊销与审计。
- 限流与并发是进程内计数，多副本需挪到网关层；SQLite 也不支持多实例共享。
- 无 CI，上述用例需手动执行。
