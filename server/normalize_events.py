"""UP-11 / UP-12 / UP-16 · 事件字段规范化（幂等）。

- UP-16：event_type 归入受控词表；「第N批」从类型里拆出来放进 events.batch
- UP-11：inbound 事件推断客户意图 events.intent（可被手工覆盖）
- UP-12：退信事件补 bounce_reason，并把该客户禁发地址写入 bounce_addr

用法：
    ./.venv/bin/python server/normalize_events.py           # dry-run
    ./.venv/bin/python server/normalize_events.py --apply
"""
import re
import sys
from collections import Counter

from db import get_conn
from taxonomy import EVENT_TYPES, EVENT_TYPE_ALIASES, EVENT_TYPE_OTHER, INTENTS

BATCH_RE = re.compile(r"第\s*([一二三四五六七八九十百\d]+)\s*批")

# event_type 规则：顺序敏感。把「跟进」放在「报价」之前，
# 否则「报价后跟进准备」会被误判成报价事件。
TYPE_RULES = [
    (r"退信|bounce|undeliver", "退信"),
    (r"自动回复|auto[\s\-]?reply|out of office", "自动回复"),
    # ⚠️ 必须是 \brefer\b，写成裸 refer 会命中 reference / reference consign
    (r"转介|referral|referred|\brefer\b", "转介"),
    (r"客户回复|回复|reply", "客户回复"),
    (r"寄样|样品|sample", "寄样"),
    (r"询价|inquir|enquir", "询价"),
    (r"跟进|follow|对话|conversation|联络", "跟进"),
    (r"报价|quotat|\bquote\b", "报价"),
    (r"资料|tds|msds|\bcoa\b|catalog|数据表|datasheet", "资料发送"),
    # 背调 / 草拟 / 话术准备 → 准备（对应客户的「背调完成，待发送确认」阶段）
    (r"背调|草拟|话术|准备|审计|纠错|去重|重建|待发送", "准备"),
    (r"首轮|开发|development|outreach|first contact", "首轮开发"),
    (r"审计|排除|mismatch|excluded", EVENT_TYPE_OTHER),
]

# 客户意图规则（仅 inbound）。顺序敏感：先判休假/自动回复，避免机器回复被当成有效进展。
# ⚠️ 询价排在要资料之前：「核对CAS索取TDS并索价」这类既要素又问价的消息，业务信号是询价。
INTENT_RULES = [
    (r"休假|vacation|annual leave|返岗|out of office|\booo\b", "休假中"),
    (r"auto[\s\-]?reply|自动回复|系统自动", "自动回复"),
    (r"不经营|不处理|无需求|不需要|not interested|no requirement|not deal", "拒绝"),
    (r"转介|转交|referral|referred|\brefer\b|请发送至|加入.{0,8}同事|introduce", "转介"),
    (r"索样|样品|sample", "索样"),
    (r"询价|报价|价|price|quot|discount|\busd\b|\bcif\b|\bfob\b|port|港口|用量|\bmoq\b|交期|lead time", "询价"),
    (r"\btds\b|\bmsds\b|\bcoa\b|catalog|目录|资料|datasheet", "要资料"),
    (r"\bcas\b|规格|参数|评估|evaluation|technical|技术|测试|\btest\b", "技术交流"),
    (r"unsubscribe|推销|推广", "无关推销"),
]


def norm_type(raw: str):
    """返回 (标准类型, 批次 或 None)。"""
    s = (raw or "").strip()
    if not s:
        return None, None
    low = s.lower()
    if low in EVENT_TYPE_ALIASES:
        return EVENT_TYPE_ALIASES[low], None
    m = BATCH_RE.search(s)
    batch = f"第{m.group(1)}批" if m else None
    body = BATCH_RE.sub(" ", s).strip()
    # 类型里只剩批次名（如「第六批」）→ 这类都是台账里的「背调完成待发送」记录
    if batch and not body:
        return "准备", batch
    for pat, t in TYPE_RULES:
        if re.search(pat, body, re.I):
            return t, batch
    return EVENT_TYPE_OTHER, batch


def norm_intent(text: str) -> str:
    low = (text or "").lower()
    for pat, t in INTENT_RULES:
        if re.search(pat, low):
            return t
    return "其他"


def bounce_reason(row) -> str:
    for k in ("outcome", "body", "subject"):
        v = (row[k] or "").strip()
        if v and re.search(r"退信|拒绝|不存在|不可用|未送达|bounce", v, re.I):
            return v.replace("\n", " ")[:160]
    v = (row["outcome"] or row["body"] or row["subject"] or "").strip()
    return v.replace("\n", " ")[:160] if v else "退信（原因未记录）"


def main():
    apply = "--apply" in sys.argv
    conn = get_conn()
    evs = conn.execute(
        "SELECT id, customer_id, direction, channel, event_type, subject, body, outcome, "
        "COALESCE(intent,'') intent, COALESCE(batch,'') batch, COALESCE(bounce_reason,'') br, "
        "COALESCE(bounce_addr,'') ba FROM events").fetchall()

    dns = {}
    for r in conn.execute(
            "SELECT customer_id, email FROM contacts WHERE is_do_not_send=1 "
            "AND COALESCE(email,'')<>'' ORDER BY customer_id"):
        dns.setdefault(r["customer_id"], r["email"])

    type_changes, intent_changes, bounce_changes = [], [], []
    for e in evs:
        t, batch = norm_type(e["event_type"])
        if t and t != (e["event_type"] or ""):
            type_changes.append((e["id"], e["event_type"], t, batch))
        if batch and batch != e["batch"]:
            pass  # 已并入 type_changes

        if e["direction"] == "in":
            txt = " ".join([e["subject"] or "", e["body"] or "", e["outcome"] or ""])
            it = norm_intent(txt)
            if it != e["intent"]:
                intent_changes.append((e["id"], e["customer_id"], e["intent"], it, txt[:60]))

        if t == "退信":
            reason = bounce_reason(e)
            addr = e["ba"] or dns.get(e["customer_id"], "")
            if reason != e["br"] or addr != e["ba"]:
                bounce_changes.append((e["id"], e["customer_id"], addr, reason[:70]))

    print(f"事件总数 {len(evs)}")
    print()
    print(f"① event_type 归一：{len(type_changes)} 条")
    for c in Counter((a, b) for _, a, b, _ in type_changes).most_common(18):
        (a, b), n = c
        print(f"   {n:4d}  {(a or '(空)')[:34]:<34} → {b}")
    print()
    print(f"② 批次拆出：{sum(1 for _,_,_,bt in type_changes if bt)} 条，"
          f"分布 {dict(Counter(bt for _,_,_,bt in type_changes if bt))}")
    print()
    print(f"③ 客户意图（inbound）：{len(intent_changes)} 条")
    for c in Counter(b for _, _, _, b, _ in intent_changes).most_common():
        print(f"   {c[1]:4d}  {c[0]}")
    print("   样例：")
    for eid, cid, old, new, txt in intent_changes[:8]:
        print(f"     {eid} {old or '(空)':<8}→ {new:<6} {txt}")
    print()
    print(f"④ 退信结构化：{len(bounce_changes)} 条")
    for eid, cid, addr, reason in bounce_changes[:8]:
        print(f"   {eid} {cid} addr={addr or '(无禁发地址)'} reason={reason}")

    if not apply:
        print()
        print("（dry-run，未落库。加 --apply 执行）")
        return

    for eid, old, t, batch in type_changes:
        conn.execute("UPDATE events SET event_type=?, batch=COALESCE(?, batch) WHERE id=?",
                     (t, batch, eid))
    for eid, cid, old, new, _ in intent_changes:
        conn.execute("UPDATE events SET intent=? WHERE id=?", (new, eid))
    for eid, cid, addr, reason in bounce_changes:
        conn.execute("UPDATE events SET bounce_addr=?, bounce_reason=? WHERE id=?",
                     (addr or None, reason, eid))
    conn.commit()

    bad = conn.execute("SELECT COUNT(*) FROM events WHERE COALESCE(event_type,'')<>'' "
                       "AND event_type NOT IN (%s)" % ",".join("?" * len(EVENT_TYPES)),
                       EVENT_TYPES).fetchone()[0]
    bi = conn.execute("SELECT COUNT(*) FROM events WHERE direction='in' AND COALESCE(intent,'')=''").fetchone()[0]
    conn.close()
    print()
    print(f"已落库：类型不合规 {bad} 条 · inbound 无意图 {bi} 条")


if __name__ == "__main__":
    main()
