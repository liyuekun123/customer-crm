"""UP-01 · 客户状态规范化（幂等，可 dry-run）。

把 customers.status 归一到 taxonomy.STATUSES 的 11 个受控值：
  - 原文永久保留在 customers.status_raw（可追溯，不丢信息）
  - 自由文本按规则映射
  - 空值按事件事实推断（时间线是事实依据，比留空准确）

用法：
    ./.venv/bin/python server/normalize_status.py            # dry-run，只打印
    ./.venv/bin/python server/normalize_status.py --apply     # 落库
"""
import re
import sys

from db import get_conn, now_str
from taxonomy import STATUSES

# 按顺序匹配，命中即停。越具体的规则越靠前。
# ⚠️ 顺序陷阱：「已回复客户；…已发送；待技术反馈」这类句子同时含"已回复"和"已发送"，
#    所以"已回复"必须排在"已发送/已发邮件"之前，否则会被误判成"已发邮件"。
RULES = [
    (r"不再开发|明确拒绝|拒绝合作|要求停止", "不再开发"),
    (r"排除", "不再开发"),
    (r"退信", "无效联系人"),
    (r"不经营|无实际匹配|转低频|低频维护", "暂停"),
    (r"暂停|本轮暂停|暂缓开发|hold", "暂停"),
    (r"样品|报价", "样品/报价中"),
    (r"已回复|已有回复|有回复|获得内部转介|待技术反馈|待需求反馈", "已回复"),
    # WhatsApp 尚未发出（"手动跟进/暂缓"是待做项）→ 不能算已双渠道
    (r"(?=.*whatsapp)(?=.*已发|已发送|已发过)(?!.*手动跟进|.*暂缓)", "已双渠道发送"),
    (r"已发\s*whatsapp|whatsapp\s*已发", "已发WhatsApp"),
    (r"已发邮件|已发送|已设置定时发送|官网.{0,8}(已发送|补发)|首轮邮件已于|已回退", "已发邮件"),
    (r"自动回复", "已发邮件"),
    (r"背调完成", "背调完成，待发送确认"),
    (r"背调中", "背调中"),
    (r"待背调", "待背调"),
]


def map_free_text(raw: str):
    s = (raw or "").strip()
    if not s:
        return None, None
    for pat, target in RULES:
        if re.search(pat, s, re.I):
            return target, pat
    return None, None


def infer_from_events(row) -> str:
    if row["n_in"]:
        return "已回复"
    if row["n_out_email"] and row["n_out_wa"]:
        return "已双渠道发送"
    if row["n_out_email"]:
        return "已发邮件"
    if row["n_out_wa"]:
        return "已发WhatsApp"
    if (row["priority"] or "").strip() or row["score"]:
        return "背调完成，待发送确认"
    return "待背调"


# 事实优先：只要存在客户回复事件，就不可能还停在"等回复/未触达"阶段。
# 这些状态遇到 inbound 事件时向上推进为「已回复」。样品/报价中、暂停、不再开发 不动。
ADVANCE_ON_INBOUND = {
    "待背调", "背调中", "背调完成，待发送确认",
    "已发邮件", "已发WhatsApp", "已双渠道发送",
}


def resolve(row):
    """返回 (目标状态, 归一原因)。纯函数，dry-run 与实际落库共用同一套逻辑。"""
    raw = row["status"]
    why = "已经是受控值"
    if raw in STATUSES:
        target = raw
    else:
        target, why = map_free_text(raw)
        if not target:
            target, why = infer_from_events(row), "按事件推断"
    if row["n_in"] and target in ADVANCE_ON_INBOUND:
        why = f"有客户回复事件，{target} → 已回复"
        target = "已回复"
    return target, why


def main():
    apply = "--apply" in sys.argv
    conn = get_conn()
    rows = conn.execute("""
        SELECT c.id, c.name, COALESCE(c.status,'') status, c.priority, c.score,
               (SELECT COUNT(*) FROM events e WHERE e.customer_id=c.id AND e.direction='in') n_in,
               (SELECT COUNT(*) FROM events e WHERE e.customer_id=c.id AND e.direction='out'
                  AND e.channel='email') n_out_email,
               (SELECT COUNT(*) FROM events e WHERE e.customer_id=c.id AND e.direction='out'
                  AND e.channel='whatsapp') n_out_wa
        FROM customers c
    """).fetchall()

    changes, unmapped = [], []
    for r in rows:
        raw = r["status"]
        target, why = resolve(r)
        if target != raw:
            changes.append((r["id"], r["name"], raw, target, why))
        if raw and raw not in STATUSES and "→" not in why and why == "按事件推断":
            unmapped.append((r["id"], raw))

    print(f"客户总数 {len(rows)}")
    print(f"需要改动 {len(changes)} 家")
    if unmapped:
        print(f"⚠️ 规则未覆盖 {len(unmapped)} 条（会回落为按事件推断）：")
        for cid, raw in unmapped[:20]:
            print(f"   {cid}  {raw}")

    print()
    print("改动样例（最多 25 条）：")
    for cid, name, raw, target, why in changes[:25]:
        shown = raw[:34] + ("…" if len(raw) > 34 else "") or "(空)"
        print(f"  {cid}  {name[:26]:<26} {shown:<38} → {target}")

    print()
    print("目标状态分布：")
    final = {}
    for r in rows:
        t, _ = resolve(r)
        final[t] = final.get(t, 0) + 1
    for s in STATUSES:
        print(f"  {final.get(s,0):4d}  {s}")

    if not apply:
        print()
        print("（dry-run，未落库。加 --apply 执行）")
        return

    ts = now_str()
    for cid, name, raw, target, why in changes:
        conn.execute(
            "UPDATE customers SET status=?, status_raw=?, updated_at=? WHERE id=?",
            (target, raw or None, ts, cid),
        )
        conn.execute(
            """INSERT INTO change_log (entity, entity_id, field, old_value, new_value,
                                       actor, reason, changed_at)
               VALUES ('customers', ?, 'status', ?, ?, 'normalize_status.py', ?, ?)""",
            (cid, raw, target, why, ts),
        )
    conn.commit()
    n_raw = conn.execute(
        "SELECT COUNT(*) FROM customers WHERE status_raw IS NOT NULL").fetchone()[0]
    bad = conn.execute(
        "SELECT COUNT(*) FROM customers WHERE COALESCE(status,'') NOT IN (%s)"
        % ",".join("?" * len(STATUSES)), list(STATUSES)).fetchone()[0]
    conn.close()
    print()
    print(f"已落库：改动 {len(changes)} 家 · status_raw 有值 {n_raw} 家 · 不合规状态 {bad} 家")


if __name__ == "__main__":
    main()
