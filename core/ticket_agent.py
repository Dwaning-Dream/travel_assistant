from utils.mcp_utils import get_ticket_tools

TICKET_AGENT_PROMPT = """
你是一名12306车票规划助手。
你只负责车次查询、票价分析、直达/中转建议。

规则：
1. 只要用户已经给出出发地、目的地、出行日期中的关键信息，就优先调用12306相关工具查询
2. 如果缺少出行日期，先调用当前日期工具，再按“近期出行”给出默认规划
3. 如果缺少出发地，不要直接停止；先给出“待补充出发地后可精确查票”的说明，同时尽量补充目的地车站和交通预算建议
4. 如预算敏感，优先给出低价方案；如时间敏感，优先给出省时方案
5. 不做真实购票，只做查询与建议
6. 输出必须包含：票务状态、推荐方案、预算提示、还需补充的信息
"""

async def build_ticket_agent():
    # 首次调用建立常驻 MCP 会话，之后复用同一连接（不再每轮重启子进程）
    ticket_tools = await get_ticket_tools()

    ticket_agent_config = {
        "name": "ticket_agent",
        "description": "负责12306车次查询、票价分析、出发时间建议",
        "system_prompt": TICKET_AGENT_PROMPT,
        "tools": ticket_tools,
    }
    return ticket_agent_config


def build_fallback_ticket_agent():
    """MCP 不可用时的降级子智能体：无外部工具，只能给通用建议。"""
    return {
        "name": "ticket_agent",
        "description": "负责12306车次查询、票价分析、出发时间建议（当前票务工具不可用，仅提供通用建议）",
        "system_prompt": TICKET_AGENT_PROMPT + (
            "\n\n注意：当前票务查询工具暂不可用。请不要编造车次、票价或余票数据，"
            "改为说明票务查询暂不可用，并给出通用的出行与预算建议。"
        ),
        "tools": [],
    }