"""导入根目录《*客户调研报告.md》：原文存 profile_md，并萃取出结构化的 notes。"""
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_conn, init_db, IdGen          # noqa: E402
from importers import common as C                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CRM = os.path.dirname(os.path.dirname(HERE))
PROJECT = os.path.dirname(CRM)
SRC_NAME = "*客户调研报告.md"


def sections(md):
    out, cur = {}, "_top"
    for line in md.splitlines():
        m = re.match(r"^##+\s+(.*)$", line)
        if m:
            cur = m.group(1).strip()
            out[cur] = []
        else:
            out.setdefault(cur, []).append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def pick_note(secs):
    for key in ("公司判断", "公司背景", "背调结论"):
        for k, v in secs.items():
            if key in k and v:
                return v
    for k, v in secs.items():
        if k != "_top" and v:
            return v
    return None


def run(conn):
    ic = IdGen(conn, "imports", "IMP")
    cus_gen = IdGen(conn, "customers", "CUS")
    read = created = merged = skipped = 0
    for path in sorted(glob.glob(os.path.join(PROJECT, SRC_NAME))):
        base = os.path.basename(path)
        read += 1
        with open(path, encoding="utf-8") as f:
            md = f.read()
        first = next((l for l in md.splitlines() if l.strip()), "")
        m = re.match(r"#\s*(.+?)\s*客户调研报告", first)
        name = m.group(1).strip() if m else base.replace("客户调研报告.md", "").replace("_", " ")
        secs = sections(md)
        note = pick_note(secs)

        cid, action = C.upsert_customer(
            conn, cus_gen, name=name, source_file=SRC_NAME, source_ref=base,
            source_primary="客户调研报告", notes=note, profile_md=md,
        )
        created += action == "created"
        merged += action == "merged"
        # 报告只补充画像，不生成事件，避免与台账/CSV 重复
        row = conn.execute("SELECT profile_md FROM customers WHERE id=?", (cid,)).fetchone()
        if not row["profile_md"]:
            conn.execute("UPDATE customers SET profile_md=? WHERE id=?", (md, cid))
        skipped += 0

    C.record_import(conn, ic, source_file=SRC_NAME, sha="", read=read,
                    created=created, merged=merged, skipped=skipped,
                    notes="客户调研报告：整篇入 profile_md，公司判断入 notes")
    conn.commit()
    return dict(read=read, created=created, merged=merged, skipped=skipped)


if __name__ == "__main__":
    c = get_conn()
    init_db(c)
    print(SRC_NAME, run(c))
