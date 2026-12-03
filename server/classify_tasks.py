"""UP-03 · 待办分类（幂等）。

库里 306 条 open 待办里，很多其实是「这家客户关注什么产品」的描述，
不是可执行动作，混在一起导致待办列表完全没法用。按开头动词 / 内容特征分成：

    action = 可执行动作（Ask to connect with…）
    info   = 线索备注（Engineering-plastics additives: flame retardants, UV…）

只有 action 会进「今日工作台」的待办桶，info 单独一栏可随时提升回来。

用法：
    ./.venv/bin/python server/classify_tasks.py            # dry-run
    ./.venv/bin/python server/classify_tasks.py --apply
"""
import re
import sys
from collections import Counter

from db import get_conn, now_str

# 开头是祈使动词 → 大概率是可执行动作
ACTION_START = re.compile(
    r"^\s*(ask|route|send|re-?send|follow|confirm|request|schedule|prepare|provide|"
    r"quote|verify|connect|call|introduc|share|offer|propos|arrang|check|update|draft|"
    r"escalat|obtain|collect|chase|monitor|reply|get|find|identif|review|clarify|"
    r"添加|发送|跟进|确认|联系|询问|索取|提供|准备|核验|报价|寄样|补发|转介|催|补发|问|查|更新|撰写)",
    re.I)

# 产品 / 应用描述特征词
INFO_HINT = re.compile(
    r"additives?\b|flame\s*retardant|stabiliz|antioxidant|masterbatch|compound|"
    r"uv\s*absorber|\bhals\b|portfolio|formulation|applications?\b|options\b|"
    r"助剂|母粒|阻燃|抗氧|光稳|配方|应用",
    re.I)


def classify(action: str) -> str:
    s = (action or "").strip()
    if not s:
        return "info"
    if ACTION_START.search(s):
        return "action"
    if INFO_HINT.search(s):
        return "info"
    if len(s) > 90:
        return "info"
    return "action"


def main():
    apply = "--apply" in sys.argv
    conn = get_conn()
    rows = conn.execute("SELECT id, action, COALESCE(kind,'') kind FROM tasks").fetchall()

    changes = [(r["id"], r["kind"], classify(r["action"]), r["action"] or "")
               for r in rows]
    changes = [c for c in changes if c[1] != c[2]]

    print(f"待办总数 {len(rows)}")
    print(f"需要改分类 {len(changes)} 条")
    print()
    print("目标分布（全部）：")
    dist = Counter(classify(r["action"]) for r in rows)
    for k, v in dist.most_common():
        print(f"   {v:4d}  {k}")
    print()
    print("判为 action 的样例：")
    for c in [x for x in changes if x[2] == "action"][:6]:
        print(f"   {c[0]}  {c[3][:78]}")
    print()
    print("判为 info 的样例：")
    for c in [x for x in changes if x[2] == "info"][:6]:
        print(f"   {c[0]}  {c[3][:78]}")

    if not apply:
        print()
        print("（dry-run，未落库。加 --apply 执行）")
        return

    ts = now_str()
    for tid, old, new, _ in changes:
        conn.execute("UPDATE tasks SET kind=?, updated_at=? WHERE id=?", (new, ts, tid))
    conn.commit()
    open_action = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status='open' AND kind='action'").fetchone()[0]
    open_info = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status='open' AND kind='info'").fetchone()[0]
    conn.close()
    print()
    print(f"已落库：open 待办(action) {open_action} 条 · open 线索备注(info) {open_info} 条")


if __name__ == "__main__":
    main()
