"""受控词表：状态 / 事件类型 / 客户意图 / 核验结果 / 渠道。

单一真实源。后端做写入校验，前端通过 GET /api/taxonomy 拉取，
避免前后端各维护一份而漂移。
"""
from typing import Dict, List

# ---------- 客户状态（SOP §10 规定的 11 个，顺序即漏斗顺序）----------
STATUSES: List[str] = [
    "待背调",
    "背调中",
    "背调完成，待发送确认",
    "已发邮件",
    "已发WhatsApp",
    "已双渠道发送",
    "已回复",
    "样品/报价中",
    "暂停",
    "无效联系人",
    "不再开发",
]

# 人工关闭客户时必须选择的停止开发原因。
STOP_DEVELOPMENT_REASONS: List[str] = [
    "行业不匹配",
    "重复客户",
    "无业务相关性",
    "明确拒绝",
    "无采购需求",
    "联系人无效",
    "竞争对手/同行",
    "合规/风险限制",
    "其他",
]

# 状态 → 阶段（看板分组、颜色）
STAGE_OF: Dict[str, str] = {
    "待背调": "准备",
    "背调中": "准备",
    "背调完成，待发送确认": "待发送",
    "已发邮件": "待回复",
    "已发WhatsApp": "待回复",
    "已双渠道发送": "待回复",
    "已回复": "跟进中",
    "样品/报价中": "跟进中",
    "暂停": "已停止",
    "无效联系人": "已停止",
    "不再开发": "已停止",
}

# 仍在推进（未停止）的状态
ACTIVE_STATUSES = [s for s in STATUSES if STAGE_OF[s] != "已停止"]
# 已经触达过（用于判断是否需要走首轮开发）
TOUCHED_STATUSES = [
    "已发邮件", "已发WhatsApp", "已双渠道发送",
    "已回复", "样品/报价中",
]

# ---------- 事件类型（受控词表，UP-16）----------
# 括号内为历史别名，导入时会被归一到左侧标准值
EVENT_TYPES: List[str] = [
    "准备",
    "首轮开发",
    "跟进",
    "客户回复",
    "询价",
    "报价",
    "寄样",
    "资料发送",
    "退信",
    "转介",
    "自动回复",
    "状态变更",
    "其他",
]

# 历史自由文本 → 标准值
EVENT_TYPE_ALIASES: Dict[str, str] = {
    "first development email": "首轮开发",
    "first development": "首轮开发",
    "首轮": "首轮开发",
    "开发信": "首轮开发",
    "首封开发信": "首轮开发",
    "历史跟进": "跟进",
    "whatsapp 对话": "跟进",
    "whatsapp对话": "跟进",
    "wa": "跟进",
    "客户首次回复": "客户回复",
    "客户回复": "客户回复",
    "回复": "客户回复",
    "资料发送(tds/sds/coa)": "资料发送",
    "资料发送": "资料发送",
    "tds/sds/coa": "资料发送",
    "发资料": "资料发送",
    "报价单": "报价",
    "报价": "报价",
    "寄样/样品": "寄样",
    "寄样": "寄样",
    "样品": "寄样",
    "退信/退件": "退信",
    "退信": "退信",
    "转介": "转介",
    "转介绍": "转介",
    "自动回复": "自动回复",
    "状态变更": "状态变更",
    "背调": "准备",
    "背调完成": "准备",
    "草拟": "准备",
    "准备": "准备",
    "备注": "其他",
    "其他": "其他",
}
EVENT_TYPE_OTHER = "其他"

# ---------- 客户意图（仅 inbound，UP-11）----------
INTENTS: List[str] = [
    "询价",
    "索样",
    "要资料",
    "技术交流",
    "转介",
    "拒绝",
    "自动回复",
    "休假中",
    "无关推销",
    "其他",
]

# 自动回复 / 休假不算有效回复（UP-11：避免把机器回复当成客户进展）
NON_EFFECTIVE_INTENTS = {"自动回复", "休假中", "无关推销"}

# ---------- 邮箱核验结果（UP-05）----------
VERIFY_RESULTS: List[str] = [
    "待核验",
    "通过",
    "无MX",
    "语法非法",
    "退信",
    "封禁",
]

# ---------- 任务分类（UP-03）----------
TASK_KINDS: List[str] = ["action", "info"]
TASK_KIND_LABEL: Dict[str, str] = {"action": "待办", "info": "线索备注"}

# ---------- 渠道 ----------
CHANNELS: List[str] = ["email", "whatsapp", "phone", "linkedin", "web_form", "wechat", "other"]
CHANNEL_LABEL: Dict[str, str] = {
    "email": "邮件", "whatsapp": "WhatsApp", "phone": "电话",
    "linkedin": "LinkedIn", "web_form": "官网表单", "wechat": "微信", "other": "其他",
}


def taxonomy() -> Dict[str, object]:
    return {
        "statuses": STATUSES,
        "stop_development_reasons": STOP_DEVELOPMENT_REASONS,
        "stage_of": STAGE_OF,
        "active_statuses": ACTIVE_STATUSES,
        "touched_statuses": TOUCHED_STATUSES,
        "event_types": EVENT_TYPES,
        "intents": INTENTS,
        "non_effective_intents": sorted(NON_EFFECTIVE_INTENTS),
        "verify_results": VERIFY_RESULTS,
        "task_kinds": TASK_KINDS,
        "task_kind_label": TASK_KIND_LABEL,
        "channels": CHANNELS,
        "channel_label": CHANNEL_LABEL,
    }
