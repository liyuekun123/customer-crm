"""导入统一台账《客户开发优先级与跟进记录.xlsx》(开发优先级 + 开发记录两个 sheet)。"""
import os
import sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_conn, init_db, IdGen          # noqa: E402
from importers import common as C                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CRM = os.path.dirname(os.path.dirname(HERE))
PROJECT = os.path.dirname(CRM)
SRC_NAME = "客户开发优先级与跟进记录.xlsx"
SRC_PATH = os.path.join(PROJECT, "outputs", "01a07fef-9ff3-75a2-87f0-8060bdefa535", SRC_NAME)


def _s(v):
    return None if v is None else str(v).strip() or None


def import_priority(conn, gens, wb):
    ws = wb["开发优先级"]
    read = created = merged = skipped = 0
    for r in range(5, ws.max_row + 1):
        name = _s(ws.cell(r, 4).value)
        if not name:
            continue
        read += 1
        no = _s(ws.cell(r, 1).value)
        priority = _s(ws.cell(r, 2).value)
        try:
            score = int(ws.cell(r, 3).value)
        except (TypeError, ValueError):
            score = None
        status = _s(ws.cell(r, 17).value)
        notes_parts = [x for x in [_s(ws.cell(r, 14).value), _s(ws.cell(r, 16).value)] if x]
        excl_reason = status if status and "排除" in status else None
        cid, action = C.upsert_customer(
            conn, gens["cus"], name=name, source_file=SRC_NAME, source_ref=no,
            country=_s(ws.cell(r, 5).value), customer_type=_s(ws.cell(r, 6).value),
            size_match=_s(ws.cell(r, 7).value), priority=priority, score=score,
            status=status, source_primary=_s(ws.cell(r, 20).value),
            notes="\n".join(notes_parts) or None, email=_s(ws.cell(r, 10).value),
            phone=_s(ws.cell(r, 11).value), exclude_reason=excl_reason,
        )
        created += action == "created"
        merged += action == "merged"
        C.add_contact(conn, gens["con"], cid, name=_s(ws.cell(r, 8).value),
                      role=_s(ws.cell(r, 9).value),
                      role_class=C.role_class_of(ws.cell(r, 9).value),
                      email=_s(ws.cell(r, 10).value), phone=_s(ws.cell(r, 11).value),
                      email_status=_s(ws.cell(r, 12).value), source=SRC_NAME)
        C.add_task(conn, gens["tsk"], cid, action=_s(ws.cell(r, 18).value),
                   due_date=C.parse_dt(ws.cell(r, 19).value))
    return read, created, merged, skipped


def import_log(conn, gens, wb):
    ws = wb["开发记录"]
    read = created = merged = skipped = 0
    for r in range(2, ws.max_row + 1):
        name = _s(ws.cell(r, 4).value)
        if not name:
            continue
        read += 1
        rnd = _s(ws.cell(r, 5).value) or ""
        channel_raw = _s(ws.cell(r, 6).value) or ""
        result = _s(ws.cell(r, 10).value) or ""
        to = _s(ws.cell(r, 7).value)
        failed = _s(ws.cell(r, 11).value)

        cid, action = C.upsert_customer(conn, gens["cus"], name=name,
                                        source_file=SRC_NAME, source_ref=_s(ws.cell(r, 3).value))
        created += action == "created"
        merged += action == "merged"

        contact_id = None
        if to:
            is_email = C.looks_like_email(to)
            contact_id = C.add_contact(
                conn, gens["con"], cid,
                email=to if is_email else None,
                whatsapp=None if is_email else C.norm_phone(to),
                phone=None if is_email else C.norm_phone(to), source=SRC_NAME)
        if failed:
            C.add_contact(conn, gens["con"], cid, email=C.norm_email(failed) or None,
                          is_do_not_send=1, email_status="undeliverable", source=SRC_NAME)

        direction = "out"
        if ("客户" in rnd and "回复" in rnd) or "自动回复" in result:
            direction = "in"
        body = " | ".join(x for x in [result, _s(ws.cell(r, 14).value)] if x) or result
        eid = C.add_event(
            conn, gens["evt"], cid, contact_id=contact_id,
            channel=C.infer_channel(channel_raw), direction=direction,
            event_type=rnd or None, occurred_at_bj=C.parse_dt(ws.cell(r, 1).value),
            occurred_at_local=C.parse_dt(ws.cell(r, 2).value), tz=_s(ws.cell(r, 15).value),
            subject=_s(ws.cell(r, 9).value), body=body, summary=result[:160] or None,
            outcome=result or None, source=f"{SRC_NAME}/开发记录#{r}")
        if not eid:
            skipped += 1
        C.add_task(conn, gens["tsk"], cid, action=_s(ws.cell(r, 13).value),
                   due_date=C.parse_dt(ws.cell(r, 12).value), event_id=eid)
    return read, created, merged, skipped


def run(conn):
    wb = openpyxl.load_workbook(SRC_PATH, data_only=True)
    ic = IdGen(conn, "imports", "IMP")
    gens = {k: IdGen(conn, t, p) for k, t, p in [
        ("cus", "customers", "CUS"), ("con", "contacts", "CON"),
        ("evt", "events", "EVT"), ("tsk", "tasks", "TSK")]}
    r1 = import_priority(conn, gens, wb)
    r2 = import_log(conn, gens, wb)
    C.record_import(conn, ic, source_file=SRC_NAME, sha=C.file_sha256(SRC_PATH),
                    read=r1[0] + r2[0], created=r1[1] + r2[1], merged=r1[2] + r2[2],
                    skipped=r1[3] + r2[3],
                    notes=f"开发优先级 {r1[0]} 行；开发记录 {r2[0]} 行")
    conn.commit()
    return dict(read=r1[0] + r2[0], created=r1[1] + r2[1],
                merged=r1[2] + r2[2], skipped=r1[3] + r2[3])


if __name__ == "__main__":
    c = get_conn()
    init_db(c)
    print(SRC_NAME, run(c))
