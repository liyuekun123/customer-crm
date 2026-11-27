"""Owner-approved, one-time correction of machine-staged contact DND flags.

No outbound work, DNS, AI or customer-development tasks. This script operates
only on the exact 2026-11-09 pre-migration snapshot cohort after validating a
consistent backup. It does NOT mark recipients as verified or contactable.
"""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

import customer_knowledge_service as KNOW
import services as SV

VERSION = "lanjing-machine-pending-dnd-reclassification-20261109-v1"
ACTOR = "lanjing_contact_dnd_reclass_v1"
SOURCE_NOTES = {
    "legacy": ("LUOKE_SAVED_CONTACT:", "洛可历史联系人档案；澜晶需重新核实目前任职、邮箱与联系资格"),
    "official": ("Agent官网研究:", "Agent官网研究候选；自动核验通过前禁止外发"),
    "external": ("External Agent API:", "external_agent_unverified_needs_research"),
}
INTAKE_PENDING_HOLD = "新接入客户待核验，禁止自动发信；人工确认准入后方可解除"
VALID_EMAIL = re.compile(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+\Z", re.I)
HARD_EMAIL_STATUS = {"退信", "无mx", "封禁", "语法非法", "bounce", "unsubscribed", "invalid", "blocked"}
NEGATIVE_WORDS = re.compile(r"(?:do not contact|don't contact|unsubscribe|opt[ -]?out|退订|拒绝联系|禁止联系|不要再联系|停止联系)", re.I)
KNOWN_MACHINE_ACTORS = {
    "lanjing_legacy_card_sync",
    "lanjing_research_verifier",
    "lanjing_parallel_person_verifier",
    "lanjing_legacy_referral_worker",
    "system", "agent", ACTOR,
}


def _rows(conn, sql, params=()):
    return [dict(x) for x in conn.execute(sql, params)]


def _closed(conn):
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory=sqlite3.Row
    return conn


def _load(conn, historical):
    # Bound all evidence checks to a single, consistent CRM transaction.
    links={r["lanjing_customer_id"]:r["legacy_customer_id"]
           for r in conn.execute("SELECT lanjing_customer_id,legacy_customer_id FROM lanjing_history_links")}
    identities={r["legacy_customer_id"]:dict(r)
                for r in historical.execute("SELECT * FROM customer_identity")}
    restrictions=defaultdict(list)
    for r in historical.execute("SELECT * FROM contact_restrictions"):
        restrictions[r["customer_identity_id"]].append(dict(r))
    old_by_id={}
    old_by_customer=defaultdict(list)
    for r in historical.execute("SELECT * FROM contact_identity"):
        old_by_id[r["legacy_contact_id"]]=dict(r)
        old_by_customer[r["customer_identity_id"]].append(dict(r))
    duplicate_emails=defaultdict(list)
    for r in conn.execute("SELECT id,lower(trim(email)) normalized,customer_id FROM contacts WHERE email IS NOT NULL AND trim(email)<>''"):
        duplicate_emails[r["normalized"]].append(r["id"])
    changes=defaultdict(list)
    for r in conn.execute("SELECT entity_id,field,actor,new_value,reason FROM change_log WHERE entity='contacts' AND field IN ('is_do_not_send','verify_result','email','email_status')"):
        changes[r["entity_id"]].append(dict(r))
    bounced=set()
    for r in conn.execute("SELECT lower(trim(recipient)) address FROM email_bounces WHERE recipient IS NOT NULL AND trim(recipient)<>''"):
        bounced.add(r["address"])
    event_bounce=set()
    rejection_contacts=set()
    for r in conn.execute("SELECT contact_id,lower(trim(coalesce(bounce_addr,''))) bounced,event_type,direction,outcome,summary FROM events"):
        if r["bounced"]:event_bounce.add(r["bounced"])
        if r["contact_id"] and r["direction"] in ("in","inbound") and (
            NEGATIVE_WORDS.search(str(r["outcome"] or "")) or
            NEGATIVE_WORDS.search(str(r["summary"] or "")) or
            NEGATIVE_WORDS.search(str(r["event_type"] or ""))):
            rejection_contacts.add(r["contact_id"])
    email_history={r["contact_id"] for r in conn.execute(
        "SELECT DISTINCT contact_id FROM email_outbox WHERE contact_id IS NOT NULL AND status IN ('approved','scheduled','sending','sent','sent_archive_failed')")}
    for r in conn.execute("SELECT contact_id,lower(trim(coalesce(from_addr,''))) sender,body_text FROM email_inbound WHERE kind='reply'"):
        if NEGATIVE_WORDS.search(str(r["body_text"] or "")):
            if r["contact_id"]:rejection_contacts.add(r["contact_id"])
            if r["sender"]:event_bounce.add(r["sender"])
    return dict(links=links,identities=identities,restrictions=restrictions,
        old_by_id=old_by_id,old_by_customer=old_by_customer,
        duplicates=duplicate_emails,changes=changes,
        bounced=bounced,event_bounce=event_bounce,
        rejection_contacts=rejection_contacts,email_history=email_history)


def _cohort(contact):
    source=str(contact.get("source") or "")
    note=str(contact.get("verify_note") or "")
    for key,(prefix,hold) in SOURCE_NOTES.items():
        if source.startswith(prefix) and note==hold:
            return key
    return None


def _flags(row, sources):
    email=str(row.get("email") or "").strip().lower()
    flags=[]
    if not VALID_EMAIL.fullmatch(email): flags.append("missing_or_invalid_email")
    if str(row.get("email_status") or "").strip().lower() in HARD_EMAIL_STATUS:
        flags.append("negative_email_status")
    if email in sources["bounced"] or email in sources["event_bounce"] or row["id"] in sources["rejection_contacts"]:
        flags.append("bounce_or_refusal_event")
    if row["id"] in sources["email_history"]:
        flags.append("existing_approved_or_sent_email")
    if any(other!=row["id"] for other in sources["duplicates"].get(email,())):
        flags.append("duplicate_address_identity")
    for change in sources["changes"].get(row["id"],()):
        actor=str(change["actor"] or "")
        if actor not in KNOWN_MACHINE_ACTORS:
            flags.append("independent_contact_change")
            break
        if actor=="system" and change["field"]=="is_do_not_send" and str(change.get("new_value") or "")=="1":
            if NEGATIVE_WORDS.search(str(change.get("reason") or "")) or "退信" in str(change.get("reason") or ""):
                flags.append("system_recorded_refusal_or_bounce")
                break
    if row.get("cust_merged") or row.get("cust_stop_reason") or row.get("cust_status") in {"暂停","不再开发","无效联系人"}:
        flags.append("customer_stopped_or_merged")
    if (NEGATIVE_WORDS.search(str(row.get("cust_stop_note") or ""))
            or NEGATIVE_WORDS.search(str(row.get("cust_notes") or ""))):
        flags.append("customer_recorded_refusal")
    if row.get("cust_excluded") and str(row.get("cust_exclude_reason") or "")!=INTAKE_PENDING_HOLD:
        flags.append("customer_excluded_other_reason")
    legacy_id=sources["links"].get(row["customer_id"])
    if _cohort(row)=="legacy" and not legacy_id:
        flags.append("missing_historical_identity")
    if legacy_id:
        identity=sources["identities"].get(legacy_id)
        if not identity: flags.append("missing_historical_knowledge")
        else:
            if identity.get("legacy_excluded"): flags.append("legacy_customer_excluded")
            uid=identity["identity_id"]
            for restriction in sources["restrictions"].get(uid,()):
                if restriction.get("severity") not in {"hard_block","manual_review_hold"}:continue
                target=str(restriction.get("address") or "").strip().lower()
                if restriction.get("channel")=="all" or (
                    restriction.get("channel")=="email" and (not target or target==email)):
                    flags.append("historical_restriction")
                    break
            for old in sources["old_by_customer"].get(uid,()):
                old_emails={value.lower() for value in re.findall(
                    r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}",str(old.get("business_email") or ""))}
                if email not in old_emails: continue
                if old.get("legacy_is_do_not_send") or str(old.get("legacy_email_status") or "").lower() in HARD_EMAIL_STATUS or str(old.get("legacy_verify_result") or "").lower() in HARD_EMAIL_STATUS:
                    flags.append("old_recipient_hard_stop")
                    break
    if _cohort(row)=="legacy" and row["source"].partition(":")[2] not in sources["old_by_id"]:
        flags.append("missing_legacy_contact_source")
    return tuple(sorted(set(flags)))


def classify(conn, historical, *, baseline=None):
    sources=_load(conn,historical)
    rows=_rows(conn,"""SELECT ct.*,cu.excluded cust_excluded,cu.exclude_reason cust_exclude_reason,
                  cu.merged_into cust_merged,cu.status cust_status,cu.stop_reason cust_stop_reason,
                  cu.stop_note cust_stop_note,cu.notes cust_notes
                 FROM contacts ct JOIN customers cu ON cu.id=ct.customer_id
                 WHERE ct.is_do_not_send=1 AND ct.verify_result='待核验'
                 ORDER BY ct.id""")
    candidate=[];held=[];totals=Counter();reasons=Counter()
    for row in rows:
        cohort=_cohort(row)
        if cohort is None: continue
        totals[cohort]+=1
        flags=list(_flags(row,sources))
        if baseline is not None:
            previous=baseline.get(row["id"])
            fields=("id","customer_id","email","source","verify_note","verify_result","is_do_not_send")
            if not previous or any(row.get(k)!=previous.get(k) for k in fields):
                flags.append("changed_since_verified_backup")
        if flags:
            for flag in set(flags):reasons[(cohort,flag)]+=1
            held.append(dict(id=row["id"],cohort=cohort,flags=sorted(set(flags))))
        else:
            candidate.append(dict(id=row["id"],cohort=cohort,customer_id=row["customer_id"],
                email=row["email"],source=row["source"],verify_note=row["verify_note"]))
    return dict(candidates=candidate,held=held,totals=totals,reasons=reasons)


def _backup_reference(path, sha256):
    file=Path(path).resolve()
    if not file.is_file() or file.stat().st_size<10000:
        raise RuntimeError("owner-approved backup is missing or too small")
    h=hashlib.sha256()
    with file.open("rb") as f:
        for block in iter(lambda:f.read(4*1024*1024),b""):h.update(block)
    actual=h.hexdigest()
    if actual!=sha256:raise RuntimeError("backup SHA-256 mismatch; stop")
    with closing(sqlite3.connect(file.as_uri()+"?mode=ro",uri=True,timeout=15)) as backup:
        _closed(backup)
        if backup.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("backup quick_check failed")
        return {r["id"]:dict(r) for r in backup.execute(
            "SELECT id,customer_id,email,source,verify_note,verify_result,is_do_not_send FROM contacts")}


def run(dbpath: str, *, knowledge=None, backup_path: str, backup_sha256: str, apply=False,
        expect_pending=340):
    database=Path(dbpath).resolve()
    if database.name!="lanjing_crm.db":raise RuntimeError("production database must be explicitly Lanjing")
    baseline=_backup_reference(backup_path,backup_sha256)
    with closing(sqlite3.connect(str(database),timeout=30,isolation_level=None)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        with closing(knowledge or KNOW._connect()) as k:
            if apply:conn.execute("BEGIN IMMEDIATE")
            else:conn.execute("PRAGMA query_only=ON")
            try:
                plan=classify(conn,k,baseline=baseline)
                total=sum(plan["totals"].values())
                if total>expect_pending or total<0:
                    raise RuntimeError(f"cohort exceeds expected backup bounds ({total}>{expect_pending})")
                before=conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
                changed=0
                if apply:
                    for item in plan["candidates"]:
                        result=conn.execute("""UPDATE contacts SET is_do_not_send=0
                            WHERE id=? AND customer_id=? AND email=?
                              AND source=? AND verify_note=?
                              AND verify_result='待核验' AND is_do_not_send=1""",
                            (item["id"],item["customer_id"],item["email"],item["source"],item["verify_note"]))
                        if result.rowcount!=1:
                            raise RuntimeError("concurrent contact conflict; all updates rolled back")
                        SV.log_change(conn,"contacts",item["id"],"is_do_not_send",1,0,
                            reason="按用户批准纠正机器暂挂误标禁发；独立排查历史禁联、退信和人工限制；邮箱仍待核验，禁止自动发送",
                            actor=ACTOR,evidence={
                                "policy":VERSION,"cohort":item["cohort"],
                                "backup_sha256":backup_sha256,
                                "verification":"pending_not_authorized",
                                "message_sent":False})
                        changed+=1
                    if conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]!=before:
                        raise RuntimeError("outbox mutated unexpectedly")
                    conn.commit()
                report=dict(policy=VERSION,mode="applied" if apply else "preview",
                    baseline_contacts=len(baseline),in_scope=total,
                    eligible=len(plan["candidates"]),changed=changed,
                    retained=len(plan["held"]),by_cohort=dict(plan["totals"]),
                    retained_reasons={f"{cohort}:{reason}":n
                                      for (cohort,reason),n in sorted(plan["reasons"].items())},
                    external_checks="none",smtp_sent=0,
                    verification_unchanged=True,backup_sha256=backup_sha256)
                return report
            except BaseException:
                if apply:conn.rollback()
                raise


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--db",required=True)
    parser.add_argument("--backup",required=True)
    parser.add_argument("--sha256",required=True)
    parser.add_argument("--expect-pending",type=int,default=340)
    parser.add_argument("--apply-owner-approved",action="store_true")
    args=parser.parse_args()
    result=run(args.db,backup_path=args.backup,backup_sha256=args.sha256,
        expect_pending=args.expect_pending,apply=args.apply_owner_approved)
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))
