"""Safely correct WPS reply-all CC for an existing unsent Lanjing approval draft.

Source is the original IMAP parsed header; not the body or inferred contact.
Dry-run default. The fixed QA copy is copied from a prechange production snapshot.
"""
from __future__ import annotations
import argparse,json,sqlite3,sys
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import email_reply_all_recipients as R
import email_outbox_service as EOS
import company_runtime_scope as CRS
import luoke_business_context as LBC
import services as SV
from db import now_str

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
QA=(ROOT/"backups/wps_reply_all_20261023_214442/lanjing_qa.db").resolve()
EMAIL="EML-0095"
INBOUND="INB-1d92b6a99c9a679ab332"
CUS="CUS-0185"
FROM="massimiliano.brusa@wps-italy.com"
CC="acquisti@wps-italy.com"


def repair(path,apply=False):
    target=Path(path).resolve()
    if target not in (LIVE,QA) or CRS.active_company()!="LANJING" or LBC.PUBLIC_BRAND!="lanjing":
        raise ValueError("not an authorized Lanjing CRM database")
    c=sqlite3.connect(str(target),timeout=25)
    c.row_factory=sqlite3.Row
    try:
        c.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        message=c.execute("SELECT * FROM email_outbox WHERE id=?",(EMAIL,)).fetchone()
        original=c.execute("SELECT * FROM email_inbound WHERE id=?",(INBOUND,)).fetchone()
        if not message or not original:
            raise ValueError("reply draft or original inbound is missing")
        msg=dict(message);src=dict(original)
        if (msg["customer_id"]!=CUS or msg["reply_to_inbound_id"]!=INBOUND
            or msg["to_addr"].strip().lower()!=FROM
            or src["customer_id"]!=CUS or src["from_addr"].strip().lower()!=FROM
            or src["message_id"]!=msg["in_reply_to"]
            or msg["contact_id"]!="CON-0055"):
            raise ValueError("draft/inbound identity and threading mismatch")
        if msg["status"] not in ("draft","awaiting_approval","approved"):
            raise ValueError("draft already progressed to transport")
        if any(msg.get(field) for field in ("sent_at","scheduled_at","email_mcp_msgid","smtp_message_id","crm_event_id","send_at_utc")):
            raise ValueError("durable send evidence exists, refuse to modify")
        if EOS.compute_content_hash(msg)!=msg["content_hash"]:
            raise ValueError("original approval bytes/hash mismatch")
        expected=R.reply_all_cc(c,src,msg["to_addr"])
        if expected!=CC:
            raise ValueError("parsed trusted original headers do not match fixed recipient")
        old=msg["cc"] or ""
        if old and old.lower()!=CC:
            raise ValueError("another manually configured CC exists; no silent overwrite")
        before={tab:c.execute("SELECT count(*) FROM "+tab).fetchone()[0]
                for tab in ("customers","contacts","email_inbound","email_outbox","tasks","events")}
        if old.lower()==CC:
            result={"changed":False,"already_correct":True}
        else:
            corrected=dict(msg,cc=CC)
            new_hash=EOS.compute_content_hash(corrected)
            result={"changed":apply,"already_correct":False,"new_content_hash":new_hash,
                    "old_approval_invalidated":msg["approval_status"]=="approved"}
            if apply:
                cur=c.execute(
                    """UPDATE email_outbox SET cc=?,content_hash=?,status='awaiting_approval',
                        approval_status='awaiting_approval',approved_content_hash=NULL,
                        approved_at=NULL,approved_by=NULL,updated_at=?
                      WHERE id=? AND status=? AND content_hash=? AND IFNULL(cc,'')=?""",
                    (CC,new_hash,now_str(),EMAIL,msg["status"],msg["content_hash"],old))
                if cur.rowcount!=1:
                    raise ValueError("concurrent change; abort")
                SV.log_change(c,"email_outbox",EMAIL,"cc",old,CC,actor="agent",
                    reason="用户指出 AI 原线程回复遗漏CC；原始IMAP邮件头明确 CC acquisti@wps-italy.com；"
                    "保留To、正文和原线程，仅更新待审批版本，不授权外发")
                if msg["approval_status"]=="approved":
                    SV.log_change(c,"email_outbox",EMAIL,"approval_status","approved","awaiting_approval",
                        actor="system",reason="修改抄送收件人导致审批内容哈希改变，旧批准作废")
                fixed=dict(c.execute("SELECT * FROM email_outbox WHERE id=?",(EMAIL,)).fetchone())
                if fixed["cc"]!=CC or fixed["status"]!="awaiting_approval" or EOS.compute_content_hash(fixed)!=fixed["content_hash"]:
                    raise ValueError("postchange integrity mismatch")
        after={tab:c.execute("SELECT count(*) FROM "+tab).fetchone()[0] for tab in before}
        if before!=after:
            raise ValueError("unexpected record count mutation")
        if c.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
            raise ValueError("SQLite integrity failed")
        if apply:c.commit()
        else:c.rollback()
        return {"mode":"applied" if apply else "dry_run","draft_id":EMAIL,"inbound":INBOUND,
                "to":FROM,"cc":CC,"created_email":False,"scheduled":False,"sent":False,
                "counts_unchanged":True,**result}
    except Exception:
        c.rollback()
        raise
    finally:c.close()


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--database",default=str(LIVE))
    p.add_argument("--apply",action="store_true")
    args=p.parse_args()
    print(json.dumps(repair(args.database,args.apply),ensure_ascii=False,indent=2))
