"""UP-04 / UP-07 前置 · 回填派生字段（幂等）。

1. customers.first_touch_at / last_touch_at ← 从 events 汇总
   （原库 169 家里只有 1 家有值，导致「多久没联系」完全算不出来）
2. customers.tz ← 按 country 映射 IANA 时区
   已有显式值的客户不覆盖。

用法：
    ./.venv/bin/python server/backfill_touch.py            # dry-run
    ./.venv/bin/python server/backfill_touch.py --apply
"""
import sys

from db import get_conn, now_str
from services import COUNTRY_TZ

OUT_SQL = """
  (SELECT MIN(e.occurred_at_bj) FROM events e
     WHERE e.customer_id=c.id AND e.direction='out' AND COALESCE(e.occurred_at_bj,'')<>'') out_first,
  (SELECT MIN(e.occurred_at_bj) FROM events e
     WHERE e.customer_id=c.id AND COALESCE(e.occurred_at_bj,'')<>'') any_first,
  (SELECT MAX(e.occurred_at_bj) FROM events e
     WHERE e.customer_id=c.id AND COALESCE(e.occurred_at_bj,'')<>'') any_last
"""


def main():
    apply = "--apply" in sys.argv
    conn = get_conn()
    rows = conn.execute(f"SELECT c.id, c.name, c.country, c.tz, c.first_touch_at, "
                        f"c.last_touch_at, {OUT_SQL} FROM customers c").fetchall()

    touch, tz, stats = [], [], {"first": 0, "last": 0, "tz": 0, "no_event": 0, "no_tz": 0}
    for r in rows:
        first = r["out_first"] or r["any_first"]
        last = r["any_last"]
        if not first:
            stats["no_event"] += 1
        need_first = bool(first) and r["first_touch_at"] != first
        need_last = bool(last) and r["last_touch_at"] != last
        if need_first:
            stats["first"] += 1
        if need_last:
            stats["last"] += 1
        if need_first or need_last:
            touch.append((r["id"], r["name"], r["first_touch_at"], first,
                          r["last_touch_at"], last))

        if not (r["tz"] or "").strip() and r["country"]:
            z = COUNTRY_TZ.get((r["country"] or "").strip())
            if z:
                tz.append((r["id"], r["name"], r["country"], z))
                stats["tz"] += 1
            else:
                stats["no_tz"] += 1

    print(f"客户 {len(rows)} 家")
    print(f"  需要写 first_touch_at: {stats['first']}")
    print(f"  需要写 last_touch_at : {stats['last']}")
    print(f"  可补 tz              : {stats['tz']}")
    print(f"  无任何事件（无法算）  : {stats['no_event']}")
    print(f"  国家未识别时区        : {stats['no_tz']}")
    print()
    print("触达回填样例：")
    for cid, name, of, nf, ol, nl in touch[:8]:
        print(f"  {cid} {name[:24]:<24} {str(of)[:16]:<17}→{str(nf)[:16]:<17} "
              f"| {str(ol)[:16]:<17}→{str(nl)[:16]}")
    print()
    print("时区回填样例：")
    for cid, name, ctry, z in tz[:10]:
        print(f"  {cid} {name[:26]:<26} {ctry:<8} → {z}")

    if not apply:
        print()
        print("（dry-run，未落库。加 --apply 执行）")
        return

    ts = now_str()
    for cid, name, of, nf, ol, nl in touch:
        conn.execute("UPDATE customers SET first_touch_at=?, last_touch_at=? WHERE id=?",
                     (nf or of, nl or ol, cid))
    for cid, name, ctry, z in tz:
        conn.execute("UPDATE customers SET tz=? WHERE id=?", (z, cid))
    conn.commit()

    n1 = conn.execute("SELECT COUNT(*) FROM customers WHERE COALESCE(first_touch_at,'')<>''").fetchone()[0]
    n2 = conn.execute("SELECT COUNT(*) FROM customers WHERE COALESCE(tz,'')<>''").fetchone()[0]
    conn.close()
    print()
    print(f"已落库：first_touch_at 有值 {n1} 家 · tz 有值 {n2} 家")


if __name__ == "__main__":
    main()
