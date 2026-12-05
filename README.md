# 旅游规划助手（Travel Agent）

基于 deepagents + LangGraph 的中文旅游规划多智能体系统。一个总控智能体负责理解需求并调度三个子智能体（地图 / 票务 / 汇总），最终输出结构化的行程方案，并通过 FastAPI 提供服务与网页入口。

## 功能特性

- **多智能体协作**：总控抽取「出发地、目的地、天数、预算、偏好、节奏」，再按需委派 `map_agent`、`ticket_agent`，交 `summary_agent` 汇总。
- **多轮对话**：以 `thread_id` 保留上下文，支持「改成两天」「预算降到 2000」这类增量修改；委派子任务时会把上一轮结论一并写进任务描述。
- **真实票务查询**：通过 MCP（stdio）接入 `mcp-server-12306`，查询车次、票价与时间建议（不做真实购票）。MCP 会话常驻复用，服务启动后所有请求共用一条子进程连接。
- **结构化输出 + 程序核算**：`summary_agent` 按 Pydantic 模型 `TravelPlan` 输出 JSON，预算总额由代码 `sum()` 计算后追加「【程序核算】」行，避免模型心算出错。
- **高德地图能力**：内置 `skills/amap-lbs-skill`，支持 POI 搜索、周边搜索、路径规划、旅游规划与地图链接生成。
- **优雅降级**：MCP 初始化失败时自动切换到无工具的票务子智能体，明确告知「查询暂不可用」，不编造车次与票价。
- **会话治理**：会话默认 TTL 3600 秒，后台定期清理过期会话及其历史。

## 架构

```
        浏览器（pages/index.html）
                 │  POST /api/query_agent
                 │  { "query": "...", "thread_id": "..." }
                 │  Authorization: Bearer <token>
                 ▼
        FastAPI（api/agent_service.py）
        ├── lifespan：校验配置 → 打开 SQLite 会话库 → 初始化票务工具（失败降级）
        ├── Bearer 认证 + CORS 白名单 + 超时 / 限流 / 并发上限
        └── 会话归属校验 / TTL / 后台清理任务
                 ▼
        总控 Agent（app.py · create_deep_agent）
        ├── map_agent      景点推荐、路线分析、地图生成（skills/amap-lbs-skill）
        ├── ticket_agent   12306 车次与票价（MCP stdio → mcp-server-12306）
        └── summary_agent  结构化汇总（response_format=TravelPlan）
                 ▼
        memory/AGENTS.md  （长期规范，随 agent 加载）
```

## 目录结构

```
travel_agent/
├── app.py                   总控 agent 与权限规则
├── check_startup.py         启动自检
├── DEPLOYMENT_CHECKLIST.md  安全加固记录
├── api/
│   ├── agent_service.py     FastAPI 入口
│   ├── config.py            配置与启动校验
│   ├── security.py          认证、限流、并发闸
│   └── session_store.py     SQLite 会话存储
├── core/                    三个子智能体
├── utils/                   环境变量、LLM、MCP 会话
├── pages/index.html         前端页面
├── skills/amap-lbs-skill/   高德地图技能
├── memory/AGENTS.md         长期记忆
├── tests/                   离线用例（不调用模型）
└── pyproject.toml / uv.lock / .env.example / LICENSE
```

## 环境要求

| 依赖 | 说明 |
| --- | --- |
| Python | >= 3.12（见 `.python-version`） |
| uv | 包管理与运行入口；同时用于 `uvx` 拉起 MCP server |
| Node.js | `amap-lbs-skill` 的脚本依赖（POI / 路径规划 / 旅游规划） |
| 网络 | 首次运行需联网下载 `mcp-server-12306` |

## 快速开始

```bash
# 1. 安装依赖
uv sync

# 2. 配置环境变量（放在项目目录之外，见「环境变量」）
cd ..
cp travel_agent/.env.example travel_agent.env   # Windows: copy travel_agent\.env.example travel_agent.env
# 填入模型与高德 Key 后，重启终端或 IDE 使配置生效
cd travel_agent

# 3. 启动服务（默认 8000 端口，须在项目根目录执行）
uv run python -m api.agent_service
```

启动成功后访问 <http://127.0.0.1:8000/index>。

默认只监听 `127.0.0.1:8000` 且不校验身份。要对外提供服务必须先配访问令牌，否则服务拒绝绑定非回环地址：

```bash
TRAVEL_AGENT_API_KEYS=至少32位随机串:alice TRAVEL_AGENT_HOST=0.0.0.0 uv run python -m api.agent_service
```

之后在页面右上角「接口设置」里填入同一令牌即可。命令行单轮调试：

```bash
uv run python app.py "杭州一日游，预算500"
```

服务必须用 `python -m api.agent_service` 启动。直接 `python api/agent_service.py` 会让 `sys.path[0]` 变成 `api/`，导致 `from app import ...` 报 `ModuleNotFoundError`。

## 环境变量

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `ALIYUN_MODEL` | 是 | 模型名称（OpenAI 兼容接口） |
| `ALIYUN_API_KEY` | 是 | 阿里云百炼 API Key |
| `ALIYUN_BASE_URL` | 是 | 兼容模式接口地址，如 `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| `AMAP_WEBSERVICE_KEY` | 否 | 高德 Web 服务 Key；未配置时地图能力不可用，其余功能正常 |

服务层变量都有安全默认值，通常不用配：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TRAVEL_AGENT_API_KEYS` | 空 | 访问令牌，格式 `令牌:用户名`，逗号分隔。**为空时不校验身份，且只允许绑定回环地址** |
| `TRAVEL_AGENT_ENV_NAME` | `dev` | `dev` / `prod`；设为 `prod` 启用三道环境隔离校验 |
| `TRAVEL_AGENT_ENV` | 空 | 显式指定配置文件路径；**生产只认这一种来源** |
| `ALIYUN_API_KEY_SHA256` | 生产必填 | 当前 `ALIYUN_API_KEY` 的 SHA256，用于拦截误用开发密钥 |
| `TRAVEL_AGENT_HOST` / `_PORT` | `127.0.0.1` / `8000` | 监听地址与端口 |
| `TRAVEL_AGENT_CORS_ORIGINS` | 本机两个地址 | CORS 白名单，不允许 `*` |
| `TRAVEL_AGENT_REQUEST_TIMEOUT` | `300` | 单次请求超时（秒），超时返回 504 |
| `TRAVEL_AGENT_RATE_LIMIT` / `_RATE_WINDOW` | `10` / `60` | 每个 owner 在窗口内的请求数 / 窗口秒数 |
| `TRAVEL_AGENT_MAX_CONCURRENCY` | `4` | 全局并发上限，超出立即 429 |
| `TRAVEL_AGENT_SESSION_TTL` | `3600` | 会话空闲过期时间（秒） |
| `TRAVEL_AGENT_CHECKPOINT_DB` | `tmp/sessions.sqlite` | 会话历史与归属表的 SQLite 路径 |

配置文件位置由 `utils/env_utils.py` 按顺序查找，命中第一个即停止：

1. 环境变量 `TRAVEL_AGENT_ENV` 指向的文件（多环境切换用）
2. **项目目录的同级文件 `<项目名>.env`**，如 `PythonProject/travel_agent.env`（推荐）
3. 项目目录内的 `.env`（兼容用法，agent 无权读取）

配置放在项目之外，是因为 agent 的文件工具以项目根为根目录，放在项目内的密钥有被读进模型上下文的风险。加载用 `override=False`，系统/用户环境变量优先级始终高于配置文件。

## API

### `POST /api/query_agent`

```json
{ "query": "长沙到无锡 12月10日高铁票，一日游", "thread_id": "a1b2c3d4" }
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `query` | 是 | 用户问题，1–4000 字 |
| `thread_id` | 否 | 上一轮返回的会话 ID；不传表示新建会话 |

配置了 `TRAVEL_AGENT_API_KEYS` 时需带 `Authorization: Bearer <token>`。返回：

```json
{ "thread_id": "a1b2c3d4", "answer": "需求摘要：……\n\n【程序核算】预算明细合计：860.0 元" }
```

| 状态码 | 含义 |
| --- | --- |
| 401 | 未带令牌或令牌无效（带 `WWW-Authenticate: Bearer`） |
| 403 | 会话不属于当前令牌对应的用户 |
| 404 | `thread_id` 不存在或已超过 TTL |
| 429 | 超出频率限制或并发上限（带 `Retry-After`） |
| 504 | 超过 `TRAVEL_AGENT_REQUEST_TIMEOUT` 未完成 |

前端收到 404 会清除本地 `thread_id` 并重试一次；401 / 403 / 429 / 504 直接提示原因，不自动重试。

### `GET /index`

返回 `pages/index.html`。页面本身不需要认证，令牌在页面的「接口设置」里填写（仅存本机 localStorage）。

## 自检与测试

```bash
uv run python check_startup.py               # 快速自检（约 10 秒）
uv run python check_startup.py --e2e         # 追加真实查询（约 2 分钟，消耗模型额度）
uv run python check_startup.py --skip-serve  # 只做静态检查

uv run python tests/check_deployment.py            # 29 条：路由、401/403/404/429/504、CORS、落盘、权限
uv run python tests/check_environment_isolation.py # 7 条：环境名 / 密钥指纹 / 配置来源的拒绝与放行
```

自检覆盖项目结构、环境变量、环境与密钥指纹、语法编译、模块导入、文件权限规则、Git 忽略规则、服务启动与 `/index`；`--e2e` 还会校验接口认证并发一条真实查询。脚本会自动从 Windows 用户/系统环境变量补缺配置，结束时停掉自己启动的服务并清理日志，退出码 `0` / `1` 便于接 CI。两套 `tests/` 用例都是纯离线执行，不调用模型、不使用真实密钥。

## 设计要点

**MCP 会话常驻复用。** `stdio_client` 内部是 `anyio.create_task_group()`，退出时要求与进入在同一个 task，所以会话由一个后台 task 持有、用 `Event` 通知退出；缓存按事件循环隔离（脚本走 `asyncio.run`、uvicorn 另一个循环）。改造前「取工具」和「每次工具执行」各起一次子进程，现在整个服务固定 2 个进程、车站数据只加载一次。

**文件权限白名单。** agent 只读 `skills/**`、`memory/**`、`pages/**`，只读写 `*.html` 与 `/tmp/**`，其余路径读写一律拒绝；`.env`、`*.key`、`*.pem`、`skills/**/config.json` 另有更高优先级的显式拒绝。`summary_agent` 单独声明权限，不跟随主 agent 放宽。

**环境隔离三道闸。** 绑定非回环地址必须声明 `TRAVEL_AGENT_ENV_NAME=prod`；生产必须登记密钥指纹并在启动时比对；生产只读 `TRAVEL_AGENT_ENV` 显式指定的配置，不回退隐式文件。任一条不满足即在导入阶段拒绝启动。签发生成两套密钥、systemd / 容器注入方式见 [`DEPLOYMENT_CHECKLIST.md`](DEPLOYMENT_CHECKLIST.md)。

## 已知限制

- 会话持久化用 SQLite，适合单实例；多实例需换 `AsyncPostgresSaver`，`thread_owners` 也要一并迁移。
- 限流与并发上限是进程内计数，多副本部署时应挪到网关层。
- 认证是静态令牌表，无过期、吊销、审计，也没有用户体系；需要账号体系应接 SSO / OAuth。
- 单次规划耗时较长（实测 150–200 秒），默认 300 秒超时对复杂需求仍可能偏紧。
- 无 CI；`tests/` 下两套用例需手动执行。

## 许可

本项目采用 MIT License，全文见 [`LICENSE`](LICENSE)。

`skills/amap-lbs-skill/` 是第三方组件（来源：高德地图开放平台），遵循其自带的 MIT 许可，版权归原权利人，与本项目授权相互独立，全文见该目录下的 `LICENSE`。`mcp-server-12306` 运行时由 `uvx` 从 PyPI 拉取，不内置源码，遵循其自身许可。
