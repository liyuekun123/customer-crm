"""导入《客户信息表 2025.xlsx》(2025 Chinaplas 展会总表, 84 行)。"""
import os
import sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_conn, init_db, IdGen          # noqa: E402
from importers import common as C                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CRM = os.path.dirname(os.path.dirname(HERE))
PROJECT = os.path.dirname(CRM)
SRC_NAME = "客户信息表 2025.xlsx"
SRC_PATH = os.path.join(PROJECT, SRC_NAME)


def clean_email(v):
    if not v:
        return None
    return str(v).replace("＠", "@").replace("．", ".").replace(" ", "").strip() or None


def run(conn):
    ws = openpyxl.load_workbook(SRC_PATH, data_only=True)["Sheet1"]
    ic = IdGen(conn, "imports", "IMP")
    cus_gen = IdGen(conn, "customers", "CUS")
    con_gen = IdGen(conn, "contacts", "CON")
    evt_gen = IdGen(conn, "events", "EVT")
    read = created = merged = skipped = 0
    for r in range(3, ws.max_row + 1):
        name = ws.cell(r, 2).value
        if not name:
            continue
        read += 1
        no = ws.cell(r, 1).value
        contact = ws.cell(r, 3).value
        role = ws.cell(r, 4).value
        phone = ws.cell(r, 5).value
        email = clean_email(ws.cell(r, 6).value)
        website = ws.cell(r, 7).value
        product = ws.cell(r, 8).value
        followup = ws.cell(r, 9).value
        source = ws.cell(r, 10).value
        yellow = C.row_is_yellow(ws, r, 1, 10)
        excl_reason = "整行黄色标记（源表《客户信息表 2025》）" if yellow else None
        notes = f"感兴趣产品：{product}" if product else None

        cid, action = C.upsert_customer(
            conn, cus_gen,
            name=str(name).strip(), source_file=SRC_NAME, source_ref=str(no),
            domain=website, country=C.infer_country_phone(phone),
            source_primary=str(source or "2025 Chinaplas"),
            notes=notes, email=email, phone=phone, exclude_reason=excl_reason,
        )
        created += action == "created"
        merged += action == "merged"

        C.add_contact(conn, con_gen, cid,
                      name=str(contact).strip() if contact else None,
                      role=str(role).strip() if role else None,
                      role_class=C.role_class_of(role),
                      email=email, phone=phone, email_type=("公司域名" if email else None),
                      source=SRC_NAME)

        if not yellow and followup:
            C.add_event(conn, evt_gen, cid,
                        channel="other", direction="out", event_type="历史跟进",
                        body=str(followup), summary=str(followup)[:120],
                        source=f"{SRC_NAME}#{r}")
        else:
            skipped += 1

    C.record_import(conn, ic, source_file=SRC_NAME,
                    sha=C.file_sha256(SRC_PATH), read=read,
                    created=created, merged=merged, skipped=skipped,
                    notes="2025 Chinaplas 展会总表；黄标自动置 excluded")
    conn.commit()
    return dict(read=read, created=created, merged=merged, skipped=skipped)


if __name__ == "__main__":
    c = get_conn()
    init_db(c)
    print(SRC_NAME, run(c))
