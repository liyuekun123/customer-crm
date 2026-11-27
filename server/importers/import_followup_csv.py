"""导入《客户开发跟进.csv》(老客户多路线跟进台账)。"""
import csv
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_conn, init_db, IdGen          # noqa: E402
from importers import common as C                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CRM = os.path.dirname(os.path.dirname(HERE))
PROJECT = os.path.dirname(CRM)
SRC_NAME = "客户开发跟进.csv"
SRC_PATH = os.path.join(PROJECT, SRC_NAME)


def run(conn):
    ic = IdGen(conn, "imports", "IMP")
    cus_gen = IdGen(conn, "customers", "CUS")
    con_gen = IdGen(conn, "contacts", "CON")
    evt_gen = IdGen(conn, "events", "EVT")
    tsk_gen = IdGen(conn, "tasks", "TSK")
    read = created = merged = skipped = 0
    with open(SRC_PATH, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for i, row in enumerate(rows):
        company = (row.get("company") or "").strip()
        if not company:
            continue
        read += 1
        # The archived EVERKEM row attributes Iris's 2026-09-04 HALS quote to
        # "Massimiliano" without an address.  The original email supplied by
        # the user identifies massimiliano.brusa@wps-italy.com, a different
        # company.  Quarantine this entire legacy row on future reimports;
        # EVERKEM's verified card and WPS's quote are maintained separately.
        if company.casefold() == "everkem s.r.l." and "massimiliano" in str(row).casefold():
            skipped += 1
            continue
        country = C.normalize_country(row.get("country"))
        priority = (row.get("priority") or "").strip() or None
        contact = (row.get("contact") or "").strip() or None
        role = (row.get("role") or "").strip() or None
        level = (row.get("contact_level") or "").strip() or None
        to = (row.get("to") or "").strip()
        validation = (row.get("email_validation") or "").strip() or None
        rnd = (row.get("round") or "").strip()
        status = (row.get("status") or "").strip()
        send_time = (row.get("send_time") or "").strip()
        next_date = (row.get("next_action_date") or "").strip()
        angle = (row.get("first_email_angle") or "").strip()
        dns = (row.get("do_not_send") or "").strip().lower() in ("yes", "y", "true", "1")
        notes = (row.get("notes") or "").strip() or None

        is_email = C.looks_like_email(to)
        is_phone = (not is_email) and C.looks_like_phone(to)
        excl = None
        if (priority or "").lower().startswith("excluded") or "排除" in status \
                or "excluded" in status.lower() or "do not develop" in status.lower():
            excl = f"CSV 状态：{priority or status}"

        cid, action = C.upsert_customer(
            conn, cus_gen, name=company, country=country, priority=priority,
            source_file=SRC_NAME, source_ref=f"row{i + 2}", notes=notes,
            email=to if is_email else None, phone=to if is_phone else None,
            exclude_reason=excl,
        )
        created += action == "created"
        merged += action == "merged"

        cid_contact = C.add_contact(
            conn, con_gen, cid, name=contact, role=role, role_class=C.role_class_of(role),
            level=level, email=to if is_email else None,
            whatsapp=to if is_phone else None, phone=to if is_phone else None,
            email_status=validation, is_do_not_send=1 if dns else 0,
            source=SRC_NAME, notes=notes,
        )

        channel = C.infer_channel(f"{rnd} {status}")
        direction = "in" if ("replied" in status.lower() or "回复" in status) else "out"
        body = notes or status or angle
        low = status.lower()
        non_action = low.startswith(("not contacted", "hold", "ready to", "paused",
                                     "channel unavailable", "do not send", "identity recheck"))
        eid = None
        if not non_action:
            eid = C.add_event(
                conn, evt_gen, cid, contact_id=cid_contact, channel=channel, direction=direction,
                event_type=(rnd or status)[:40] or None,
                occurred_at_bj=C.parse_dt(send_time), subject=angle or None,
                body=body, summary=status or None, outcome=status or None,
                source=f"{SRC_NAME}#row{i + 2}",
            )
            if not eid:
                skipped += 1
        C.add_task(conn, tsk_gen, cid, action=angle or "跟进", due_date=C.parse_dt(next_date),
                   event_id=eid)

    C.record_import(conn, ic, source_file=SRC_NAME, sha=C.file_sha256(SRC_PATH),
                    read=read, created=created, merged=merged, skipped=skipped,
                    notes="老客户多路线跟进台账")
    conn.commit()
    return dict(read=read, created=created, merged=merged, skipped=skipped)


if __name__ == "__main__":
    c = get_conn()
    init_db(c)
    print(SRC_NAME, run(c))
