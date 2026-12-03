#!/usr/bin/env python3
"""客户跟进系统 · 数据缺口诊断（只读，不改任何数据）。

用法：
    cd customer-crm && ./.venv/bin/python server/diagnose.py

对应文档：docs/客户跟进系统-升级优化点-V1.md §1
"""
import datetime
import sqlite3

DB = "server/data/luoke_crm.db"
SOP_STATUS = ["待背调", "背调中", "背调完成，待发送确认", "已发邮件", "已发WhatsApp",
              "已双渠道发送", "已回复", "样品/报价中", "暂停", "无效联系人", "不再开发"]

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
q = lambda s, a=(): conn.execute(s, a).fetchall()
one = lambda s, a=(): conn.execute(s, a).fetchone()[0]
TOT = one("SELECT COUNT(*) FROM customers WHERE excluded=0")
CN = one("SELECT COUNT(*) FROM contacts")
TE = one("SELECT COUNT(*) FROM events")
TT = one("SELECT COUNT(*) FROM tasks")


def hdr(t):
    print()
    print("=" * 62)
    print(t)
    print("=" * 62)


hdr("0. 总量")
print("  customers %d（未排除 %d）· contacts %d · events %d · tasks %d"
      % (one("SELECT COUNT(*) FROM customers"), TOT, CN, TE, TT))

hdr("1. 客户表字段填充率（分母 %d）" % TOT)
for f in ("norm_name", "domain", "aliases", "country", "region", "customer_type",
          "size_match", "priority", "score", "status", "source_primary", "sources",
          "notes", "profile_md", "first_touch_at", "last_touch_at"):
    n = one("SELECT COUNT(*) FROM customers WHERE excluded=0 AND COALESCE(%s,'')<>''" % f)
    print("  %-16s %4d/%d   缺 %d" % (f, n, TOT, TOT - n))

hdr("2. status 是否符合 SOP §10 受控词表")
st = q("SELECT COALESCE(status,'') s, COUNT(*) n FROM customers WHERE excluded=0 GROUP BY s")
ok = sum(r["n"] for r in st if r["s"] in SOP_STATUS)
emp = sum(r["n"] for r in st if r["s"] == "")
bad = sum(r["n"] for r in st if r["s"] and r["s"] not in SOP_STATUS)
print("  合规 %d · 空 %d · 自由文本 %d" % (ok, emp, bad))
print("  自由文本样例：")
for r in [r for r in st if r["s"] and r["s"] not in SOP_STATUS][:6]:
    print("    -", r["s"])

hdr("3. 联系人可发送性（分母 %d）" % CN)
for f in ("email", "whatsapp", "phone", "email_status", "verified_at", "role_class", "level"):
    n = one("SELECT COUNT(*) FROM contacts WHERE COALESCE(%s,'')<>''" % f)
    print("  %-16s %4d/%d" % (f, n, CN))
print("  is_primary=1        ", one("SELECT COUNT(*) FROM contacts WHERE is_primary=1"))
print("  is_do_not_send=1    ", one("SELECT COUNT(*) FROM contacts WHERE is_do_not_send=1"))
print("  客户无任何联系人    ", one("SELECT COUNT(*) FROM customers c WHERE c.excluded=0 AND NOT EXISTS (SELECT 1 FROM contacts k WHERE k.customer_id=c.id)"))
print("  客户无任何邮箱      ", one("SELECT COUNT(*) FROM customers c WHERE c.excluded=0 AND NOT EXISTS (SELECT 1 FROM contacts k WHERE k.customer_id=c.id AND COALESCE(k.email,'')<>'')"))

hdr("4. 事件质量（分母 %d）" % TE)
for label, cond in [("contact_id 为空", "contact_id IS NULL"),
                    ("occurred_at_local 空", "COALESCE(occurred_at_local,'')=''"),
                    ("tz 空", "COALESCE(tz,'')=''"),
                    ("attachments 有值", "COALESCE(attachments,'')<>''"),
                    ("related_products 有值", "COALESCE(related_products,'')<>''")]:
    print("  %-24s %4d" % (label, one("SELECT COUNT(*) FROM events WHERE " + cond)))
print("  渠道/方向分布：")
for r in q("SELECT channel, direction, COUNT(*) n FROM events GROUP BY channel, direction ORDER BY n DESC"):
    print("    %4d  %s / %s" % (r["n"], r["channel"], r["direction"]))

hdr("5. 待办闭环")
d = datetime.date.today().isoformat()
print("  open %d · done %d" % (one("SELECT COUNT(*) FROM tasks WHERE status='open'"),
                               one("SELECT COUNT(*) FROM tasks WHERE status='done'")))
print("  open 无 due_date:", one("SELECT COUNT(*) FROM tasks WHERE status='open' AND COALESCE(due_date,'')=''"))
print("  open 已逾期(<=%s): %d" % (d, one("SELECT COUNT(*) FROM tasks WHERE status='open' AND COALESCE(due_date,'')<>'' AND due_date<=?", (d + " 23:59",))))
print("  action 长度>60（更像描述而非动作）:", one("SELECT COUNT(*) FROM tasks WHERE status='open' AND LENGTH(COALESCE(action,''))>60"))

hdr("6. 结构化表是否在用")
for t in ("quotes", "products", "imports"):
    print("  %-10s %d 行" % (t, one("SELECT COUNT(*) FROM %s" % t)))
for t in ("报价", "询价", "寄样", "退信"):
    print("  event_type 含「%s」: %d" % (t, one("SELECT COUNT(*) FROM events WHERE event_type LIKE ?", ("%" + t + "%",))))

hdr("7. 有回复的客户（时间线价值样本）")
for r in q("""SELECT c.id, c.name, COUNT(e.id) n_in, MAX(e.occurred_at_bj) last
              FROM customers c JOIN events e ON e.customer_id=c.id AND e.direction='in'
              WHERE c.excluded=0 GROUP BY c.id ORDER BY n_in DESC LIMIT 12"""):
    print("  %s  %-38s 回复%d  %s" % (r["id"], r["name"][:38], r["n_in"], r["last"]))
