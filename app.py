import asyncio
import sys
from uuid import uuid4

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from deepagents.middleware.filesystem import FilesystemPermission
from langgraph.checkpoint.memory import InMemorySaver
from utils.env_utils import load_env
from utils.llm_utils import get_llm_agent
from utils.mcp_utils import shutdown_mcp
from core.map_sub_agent import map_agent
from core.summary_sub_agent import summary_agent, TravelPlan
from core.ticket_agent import build_ticket_agent, build_fallback_ticket_agent

load_env()

MAIN_AGENT_PROMPT = """
你是一名旅游规划总控智能体。
你的职责是根据用户输入，先抽取关键信息，再调度合适的子智能体完成任务。

规则：
1. 先从用户输入中抽取：出发地、目的地、日期/天数、预算、偏好、出行节奏
2. 如果用户没有明确说明游玩天数，默认按 1 天规划
3. 如果用户没有明确说明预算，默认按中等预算规划
4. 如果用户没有明确说明偏好，默认按“经典景点 + 少折腾”规划
5. 如果用户没有明确说明出行节奏，默认按“舒适型节奏”规划
6. 景点、路线、地图相关问题交给 map_agent
7. 火车票、车次、票价、时间建议交给 ticket_agent
8. 最终结果交给 summary_agent 汇总
9. 输出必须使用中文
10. 不做真实购票，只做规划和建议

多轮对话规则：
11. 本轮对话可能承接上一轮，请结合历史消息理解用户的指代和补充（如“改成两天”“把预算降到2000”）
12. 向任何子智能体委派任务时，必须在 description 中写清本轮需求，并附上上一轮的关键结论（如已确定的目的地、天数、预算、偏好、已推荐的方案要点），确保子智能体在隔离环境下也能独立理解任务
13. 如果用户是在上一轮基础上修改，先说明你继承了哪些已确认信息，再说明本轮变更
"""

llm = get_llm_agent()

# checkpointer 由 lifespan（服务）或 _bootstrap（命令行）注入。
# 模块级不预建实例：服务端要用持久化 checkpointer，命令行单轮用内存即可。
checkpointer = None

# 文件系统权限：规则按声明顺序匹配，第一个命中的生效，都不命中则放行。
# 这里是「白名单」式配置——除了显式放行的资源与产物，其余读写一律拒绝，
# 避免提示注入诱导 agent 读取项目源码或后续新增的敏感文件。
FS_PERMISSIONS = [
    # 1) 密钥与凭据：读写都禁止，防止被读进上下文后随对话发给模型服务
    FilesystemPermission(
        operations=["read", "write"],
        paths=[
            "/.env",
            "/.env.*",
            "/*.env",
            "/**/*.env",
            "/**/*.key",
            "/**/*.pem",
            "/skills/**/config.json",
            "/skills/**/config.local.json",
        ],
        mode="deny",
    ),
    # 2) 前端页面禁止写入（必须先于第 3 条的 html 放行，否则会被抢先命中）
    FilesystemPermission(
        operations=["write"],
        paths=["/pages/**"],
        mode="deny",
    ),
    # 3) 只读资源：技能说明、记忆、前端页面
    FilesystemPermission(
        operations=["read"],
        paths=["/skills/**", "/memory/**", "/pages/**"],
        mode="allow",
    ),
    # 4) 唯一放行的读写范围：行程地图 html 与临时目录
    FilesystemPermission(
        operations=["read", "write"],
        paths=["/**/*.html", "/tmp/**"],
        mode="allow",
    ),
    # 5) 其余一切（源码、配置、证书、其他目录）读写全拒
    FilesystemPermission(
        operations=["read", "write"],
        paths=["/**"],
        mode="deny",
    ),
]


def set_checkpointer(instance):
    """注入 checkpointer（服务端用 SQLite 持久化，命令行用内存）。"""
    global checkpointer
    checkpointer = instance


# main_agent 由 init_main_agent 注入；此处为 None，避免导入阶段连接 MCP
main_agent = None


def init_main_agent(ticket_agent_spec):
    """用给定的 ticket_agent 规格构建主智能体（由 lifespan 调用）。"""
    global main_agent
    if checkpointer is None:
        # 理论上不会走到：两个入口都会先注入。兜底避免 create_deep_agent 报错
        print("警告：未注入 checkpointer，回退到进程内内存实现（重启即丢历史）")
        set_checkpointer(InMemorySaver())
    main_agent = create_deep_agent(
        name="旅游规划助手",
        model=llm,
        system_prompt=MAIN_AGENT_PROMPT,
        backend=FilesystemBackend(root_dir=".", virtual_mode=True),
        permissions=FS_PERMISSIONS,
        subagents=[map_agent, ticket_agent_spec, summary_agent],
        memory=["/memory/AGENTS.md"],
        checkpointer=checkpointer,
    )
    return main_agent


async def main(query: str, thread_id: str):
    result = main_agent.astream(
        input={
            "messages": [{"role": "user", "content": query}]
        },
        config={"configurable": {"thread_id": thread_id}}
    )
    # 创建一个保存工具id和名字的字典
    tool_dict = {}
    # 保存最终输出：遍历完整流后取最后一个非空文本，不在中途提前返回
    final_output = ""
    # 程序核算的预算总计（由代码求和，替代 LLM 心算）
    computed_total = None
    # 遍历
    async for chunk in result:
        # print(chunk)
        # 遍历获取每一个字典对象
        for key, value in chunk.items():
            # 判断是否是调用的模型
            if key == "model":
                # 获取AIMessage对象
                ai_message = value["messages"][-1]
                # 获取工具调用的列表
                tool_calls = ai_message.tool_calls
                # 判断是让调用工具还是最终输出结果
                if tool_calls:
                    # 遍历得到每一个工具
                    for tool_call in tool_calls:
                        # 只处理委派子智能体的 task 工具，其他工具（文件/技能等）跳过
                        if tool_call.get("name") != "task":
                            continue
                        args = tool_call.get("args", {})
                        # 用 get 兜底，防止模型漏传字段导致 KeyError
                        tool_name = args.get("subagent_type", "未知子智能体")
                        description = args.get("description", "")
                        # 获取工具的id
                        tool_id = tool_call.get("id")
                        # 保存工具id和名字
                        tool_dict[tool_id] = tool_name
                        print(f"调用 【{tool_name}】 子智能体，传入的参数是：{description}")
                else:
                    # 只记录文本，不提前返回——模型中途可能先说话再继续调工具
                    if ai_message.content:
                        final_output = ai_message.content
                        print(f"旅游规划助手本轮输出：{final_output}")
            elif key == "tools":
                # 获取工具消息对象
                tool_message = value["messages"][-1]
                # 获取工具响应的内容
                content = tool_message.content
                # 获取工具的id
                tool_id = tool_message.tool_call_id
                # 从字典中获取工具的名称，用 get 兜底（非 task 工具的 id 未登记）
                tool_name = tool_dict.get(tool_id, "其他工具")
                print(f"子智能体 【{tool_name}】 返回的结果是：{content}")
                # summary_agent 返回的是 TravelPlan 的 JSON，用代码核算预算总额
                if tool_name == "summary_agent":
                    try:
                        import json
                        plan = TravelPlan.model_validate_json(content)
                        computed_total = round(
                            sum(item.amount for item in plan.budget_items), 2
                        )
                        print(f"程序核算总预算：{computed_total} 元")
                    except Exception as exc:
                        print(f"预算核算跳过（结构化解析失败）：{exc}")
    # 用程序核算的预算修正最终答案，避免 LLM 心算出错
    if computed_total is not None:
        suffix = f"\n\n【程序核算】预算明细合计：{computed_total} 元"
        if final_output:
            final_output = final_output.rstrip() + suffix
        else:
            final_output = suffix.strip()
    # 遍历完整个流后返回最后一段非空文本
    return final_output

async def _bootstrap():
    """脚本直跑时的初始化：尝试真实 MCP，失败则降级。

    命令行是一次性进程，历史没必要落盘，用内存 checkpointer。
    """
    set_checkpointer(InMemorySaver())
    try:
        ticket_spec = await build_ticket_agent()
    except Exception as exc:
        print(f"票务工具初始化失败，使用降级模式：{exc}")
        ticket_spec = build_fallback_ticket_agent()
    init_main_agent(ticket_spec)


async def _run_once(query: str) -> str:
    """单轮命令行入口：初始化 agent 后跑一轮查询。

    初始化与查询必须在同一个事件循环内执行——MCP 的 stdio 子进程绑定在
    创建它的事件循环上，分两次 asyncio.run 会切到不同循环导致调用失败。
    查询结束后关闭常驻 MCP 会话，避免子进程随脚本退出变成孤儿进程。
    """
    await _bootstrap()
    try:
        return await main(query, uuid4().hex[-8:])
    finally:
        await shutdown_mcp()


if __name__ == "__main__":
    query_text = " ".join(sys.argv[1:]).strip()
    if not query_text:
        print('用法：uv run python app.py "<你的问题>"')
        print("启动 Web 服务：uv run python -m api.agent_service")
        raise SystemExit(0)
    print(asyncio.run(_run_once(query_text)))