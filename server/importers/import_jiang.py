"""导入《客户分配蒋.xlsx》(前公司展会名片线索, 47 条)。"""
import os
import sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_conn, init_db, IdGen          # noqa: E402
from importers import common as C                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CRM = os.path.dirname(os.path.dirname(HERE))
PROJECT = os.path.dirname(CRM)
SRC_NAME = "客户分配蒋.xlsx"
SRC_PATH = os.path.join(PROJECT, SRC_NAME)


def run(conn):
    ws = openpyxl.load_workbook(SRC_PATH, data_only=True)["Sheet1"]
    ic = IdGen(conn, "imports", "IMP")
    cus_gen = IdGen(conn, "customers", "CUS")
    con_gen = IdGen(conn, "contacts", "CON")
    read = created = merged = skipped = 0
    for r in range(2, ws.max_row + 1):
        name = ws.cell(r, 2).value
        if not name:
            continue
        read += 1
        no = ws.cell(r, 1).value
        person = ws.cell(r, 3).value
        email = ws.cell(r, 4).value
        website = ws.cell(r, 5).value
        product = ws.cell(r, 6).value
        owner = ws.cell(r, 7).value
        notes = f"感兴趣的产品：{product}" if product else None

        cid, action = C.upsert_customer(
            conn, cus_gen,
            name=str(name).strip(), source_file=SRC_NAME, source_ref=str(no),
            domain=website, source_primary=f"前公司展会名片（{owner or '蒋'}）", notes=notes,
        )
        created += action == "created"
        merged += action == "merged"
        C.add_contact(conn, con_gen, cid,
                      name=str(person).strip() if person else None,
                      email=email, source=SRC_NAME)
        skipped += 0

    C.record_import(conn, ic, source_file=SRC_NAME, sha=C.file_sha256(SRC_PATH),
                    read=read, created=created, merged=merged, skipped=skipped,
                    notes="前公司展会名片线索；无跟进时间，仅作历史线索")
    conn.commit()
    return dict(read=read, created=created, merged=merged, skipped=skipped)


if __name__ == "__main__":
    c = get_conn()
    init_db(c)
    print(SRC_NAME, run(c))
