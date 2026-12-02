"""UP-03 · 自动闭环已达成的待办（幂等）。

诊断发现 306 条 open / 0 done。抽样后确认这些待办内容本身是动作
（「按推荐时间发邮件；无回复后手动WhatsApp」），真正的问题是：
**日期是当初批量计划时排的，而活早干完了**，没人回来点完成，
于是 127 条一直挂着当逾期。

闭环规则（保守，宁可漏关不可错关）：
  1. 内容是无效占位（N/A、None、空）            → 关闭
  2. 所属客户已排除 / 已合并                     → 关闭
  3. 动作是关于外发触达，且该客户在该任务到期日
     **之后**确实有外发事件                      → 关闭（有实际记录佐证）

无法佐证的一律保留，交给工作台人工处理。

用法：
    ./.venv/bin/python server/close_done_tasks.py            # dry-run
    ./.venv/bin/python server/close_done_tasks.py --apply
"""
import re
import sys
from collections import Counter

from db import get_conn, now_str

JUNK = re.compile(r"^\s*(n/?a|none|null|-|—|无|待定)\s*$", re.I)
OUTREACH = re.compile(
    r"发邮件|发送|邮件|whatsapp|跟进|follow|send|contact|outreach|email|"
    r"catalogue|catalog|报价|quote|回复|reply|确认|confirm|联系", re.I)


def main():
    apply = "--apply" in sys.argv
    conn = get_conn()
    rows = conn.execute("""
      SELECT t.id, t.customer_id, t.action, t.due_date, t.kind,
             c.excluded, COALESCE(c.merged_into,'') merged_into, c.name customer_name,
             (SELECT COUNT(*) FROM events e
                WHERE e.customer_id=t.customer_id AND e.direction='out'
                  AND COALESCE(e.occurred_at_bj,'')<>''
                  AND COALESCE(t.due_date,'')<>'' AND e.occurred_at_bj > t.due_date) later_out
      FROM tasks t JOIN customers c ON c.id=t.customer_id
      WHERE t.status='open'
    """).fetchall()

    plan = []
    for r in rows:
        action, cid = r["action"] or "", r["customer_id"]
        if JUNK.match(action):
            plan.append((r["id"], cid, "内容无效（占位符）", action))
        elif r["excluded"]:
            plan.append((r["id"], cid, "客户已排除，不再推进", action))
        elif (r["merged_into"] or "").strip():
            plan.append((r["id"], cid, f"客户已合并至 {r['merged_into']}", action))
        elif r["later_out"] and OUTREACH.search(action):
            plan.append((r["id"], cid,
                         f"该客户在到期日之后已有 {r['later_out']} 条实际外发记录", action))
        # 注意：这里**不**加「只要之后有外发就关闭」的兜底规则。
        # 试过，会把「Ask about non-China origin」这类尚未完成的事项一起关掉，
        # 属于静默销毁待办，宁可留下让人工判断。

    print(f"open 待办 {len(rows)} 条 → 建议关闭 {len(plan)} 条")
    print()
    print("关闭原因分布：")
    for reason, n in Counter(reason if not reason.startswith("该客户在到期日")
                             else "已有更晚的实际外发记录" for _, _, reason, _ in plan).most_common():
        print(f"   {n:4d}  {reason}")
    print()
    print("样例（前 12）：")
    for tid, cid, reason, action in plan[:12]:
        print(f"   {tid} {cid} {action[:52]:<52} ← {reason}")

    if not apply:
        print()
        print("（dry-run，未落库。加 --apply 执行）")
        return

    ts = now_str()
    for tid, cid, reason, action in plan:
        conn.execute("UPDATE tasks SET status='done', done_at=?, updated_at=?, note=? WHERE id=?",
                     (ts, ts, reason, tid))
        conn.execute(
            """INSERT INTO change_log (entity, entity_id, field, old_value, new_value,
                                       actor, reason, changed_at)
               VALUES ('tasks', ?, 'status', 'open', 'done', 'close_done_tasks.py', ?, ?)""",
            (tid, reason, ts))
    conn.commit()
    left_action = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status='open' AND kind='action'").fetchone()[0]
    left_info = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status='open' AND kind='info'").fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM tasks WHERE status='done'").fetchone()[0]
    conn.close()
    print()
    print(f"已落库：关闭 {len(plan)} 条 · 剩余 open 待办 {left_action} · open 备注 {left_info} · 累计完成 {done}")


if __name__ == "__main__":
    main()
