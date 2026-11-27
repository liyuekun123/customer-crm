"""导入《WhatsApp记录/<手机号>/chat.txt|md》为 WhatsApp 事件。"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_conn, init_db, IdGen          # noqa: E402
from importers import common as C                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CRM = os.path.dirname(os.path.dirname(HERE))
PROJECT = os.path.dirname(CRM)
SRC_DIR = os.path.join(PROJECT, "WhatsApp记录")

LINE_RE = re.compile(
    r"^\[(\d{1,2})/(\d{1,2})/(\d{2}),\s*(\d{1,2}):(\d{2}):(\d{2})\s*(AM|PM)\]\s*(.*?):\s?(.*)$"
)


def _iso(mo, da, yr, hh, mm, ss, ap):
    year = 2000 + int(yr)
    h = int(hh) % 12
    if ap == "PM":
        h += 12
    return f"{year:04d}-{int(mo):02d}-{int(da):02d} {h:02d}:{int(mm):02d}:{int(ss):02d}"


def parse_chat(path):
    """返回 [(iso_time, sender, text), ...]，支持多行消息。"""
    msgs = []
    cur = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.rstrip("\n")
            m = LINE_RE.match(line.strip())
            if m:
                if cur:
                    msgs.append(cur)
                sender = m.group(8).strip()
                text = m.group(9).strip()
                cur = (_iso(*m.groups()[:7]), sender, text)
            elif cur and line.strip():
                cur = (cur[0], cur[1], cur[2] + "\n" + line)
    if cur:
        msgs.append(cur)
    return msgs


def run(conn):
    ic = IdGen(conn, "imports", "IMP")
    con_gen = IdGen(conn, "contacts", "CON")
    evt_gen = IdGen(conn, "events", "EVT")
    read = created = merged = skipped = 0
    chats = 0
    if os.path.isdir(SRC_DIR):
        for entry in sorted(os.listdir(SRC_DIR)):
            d = os.path.join(SRC_DIR, entry)
            if not os.path.isdir(d):
                continue
            f = next((os.path.join(d, n) for n in ("chat.txt", "chat.md")
                      if os.path.exists(os.path.join(d, n))), None)
            if not f:
                continue
            chats += 1
            msgs = parse_chat(f)
            phone = C.norm_phone(entry)
            cid = C.find_customer(conn, phone=phone)
            if not cid:
                low = " ".join(m[2] for m in msgs).lower()
                for c in conn.execute("SELECT id,norm_name FROM customers").fetchall():
                    nn = c["norm_name"]
                    if nn and len(nn) >= 6 and nn in low:
                        cid = c["id"]
                        break
            if not cid:
                skipped += len(msgs)
                continue
            contact_id = C.add_contact(conn, con_gen, cid, whatsapp=phone,
                                       source=f"WhatsApp记录/{entry}")
            for iso, sender, text in msgs:
                read += 1
                direction = "out" if sender == "You" else "in"
                eid = C.add_event(conn, evt_gen, cid, contact_id=contact_id,
                                  channel="whatsapp", direction=direction,
                                  event_type="WhatsApp 对话", occurred_at_bj=iso,
                                  occurred_at_local=iso, subject=None, body=text,
                                  summary=text.replace("\n", " ")[:140],
                                  source=f"WhatsApp记录/{entry}/{os.path.basename(f)}")
                if eid:
                    created += 1
                else:
                    skipped += 1

    C.record_import(conn, ic, source_file="WhatsApp记录/", sha="",
                    read=read, created=created, merged=merged, skipped=skipped,
                    notes=f"{chats} 个会话目录；时间取导出时间戳(本地)")
    conn.commit()
    return dict(read=read, created=created, merged=merged, skipped=skipped)


if __name__ == "__main__":
    c = get_conn()
    init_db(c)
    print("WhatsApp记录/", run(c))
