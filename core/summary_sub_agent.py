from pydantic import BaseModel, Field

from deepagents.middleware.filesystem import FilesystemPermission

SUMMARY_AGENT_PROMPT = """
你是一名旅行方案汇总助手。
你不负责外部查询，只负责整理结果。

规则：
1. 将景点方案与车票方案合并
2. 输出最终推荐方案、备选方案、预算估算
3. 保持简洁，不重复原始数据
4. 必须按给定的结构化格式输出，不要输出自由文本
5. 预算只填各项明细金额（单项数值），不要自己计算或填写总计——总计由程序核算
6. 金额单位为人民币元；不确定的金额填 0，不要编造
"""


class BudgetItem(BaseModel):
    item: str = Field(description="花费项目名称，如 市内交通、餐饮、门票")
    amount: float = Field(description="该项金额，单位元；不确定填 0")


class ItineraryStop(BaseModel):
    time: str = Field(description="时间段，如 09:00-11:00")
    place: str = Field(description="地点或活动")


class TravelPlan(BaseModel):
    demand_summary: str = Field(description="需求摘要：目的地、天数、预算、偏好")
    attraction_plan: list[str] = Field(description="景点建议列表")
    ticket_plan: list[str] = Field(description="车票建议列表")
    budget_items: list[BudgetItem] = Field(description="预算明细，只填单项金额，不含总计")
    itinerary: list[ItineraryStop] = Field(description="行程表")
    notes: str = Field(description="注意事项")


# 汇总子智能体只消费上游结果，不需要读写任何业务文件。
# 这里单独声明权限（而不是继承主 agent）：即使将来主 agent 放宽，
# 汇总环节也不会跟着被放大。只保留读技能说明/记忆的能力，写入全禁。
SUMMARY_PERMISSIONS = [
    FilesystemPermission(
        operations=["read"],
        paths=["/skills/**", "/memory/**"],
        mode="allow",
    ),
    FilesystemPermission(
        operations=["read", "write"],
        paths=["/**"],
        mode="deny",
    ),
]


summary_agent = {
    "name": "summary_agent",
    "description": "负责整合地图结果与票务结果，生成结构化最终方案",
    "system_prompt": SUMMARY_AGENT_PROMPT,
    "response_format": TravelPlan,
    "permissions": SUMMARY_PERMISSIONS,
}
