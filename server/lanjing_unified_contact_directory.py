"""One persisted contact/relationship directory for Luoke + Lanjing.

Identity is shared; legal-entity outbound status and contact authorization are
NOT merged. Original Luoke projection and Lanjing contacts remain immutable
sources of provenance, never duplicated as separately sendable identities.
The CRM worker incrementally reconciles this materialized view.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime,timedelta

import customer_knowledge_service as KNOWLEDGE
from db import now_str

VERSION="shared-contact-directory-v1"
EMAIL=re.compile(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}",re.I)
BUYER=re.compile(r"purchas|procur|sourc|buyer|采购|供应商",re.I)
GENERIC=re.compile(r"^(?:info|mail|contact|sales|office|support|hello|marketing)@",re.I)


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS unified_customer_relationships(
        customer_id TEXT PRIMARY KEY,
        shared_identity_id TEXT,
        legacy_customer_id TEXT,
        luoke_status TEXT,
        luoke_last_touch_at TEXT,
        lanjing_status TEXT,
        lanjing_last_sent_at TEXT,
        lanjing_last_reply_at TEXT,
        local_contact_count INTEGER NOT NULL DEFAULT 0,
        snapshot_revision TEXT NOT NULL,
        contact_digest TEXT NOT NULL,
        synced_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS unified_contact_records(
        customer_id TEXT NOT NULL,
        email TEXT NOT NULL,
        person_identity_id TEXT NOT NULL,
        email_aliases_json TEXT NOT NULL,
        name TEXT,
        role TEXT,
        role_score INTEGER NOT NULL DEFAULT 0,
        contact_kind TEXT NOT NULL,
        provenance_json TEXT NOT NULL,
        current_contact_id TEXT,
        luoke_contact_ids_json TEXT NOT NULL,
        explicit_referral_refs_json TEXT NOT NULL,
        historical_blocked INTEGER NOT NULL DEFAULT 0,
        current_do_not_send INTEGER NOT NULL DEFAULT 0,
        effective_do_not_send INTEGER NOT NULL DEFAULT 1,
        current_verified INTEGER NOT NULL DEFAULT 0,
        current_mx_verified INTEGER NOT NULL DEFAULT 0,
        eligible_for_lanjing INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(customer_id,email)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS ix_unified_contact_rank
       ON unified_contact_records(customer_id,role_score DESC,
                                  eligible_for_lanjing DESC)""")


def _contacts(conn,customer_id):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? ORDER BY id",(customer_id,))]


def _digest(items):
    compact=[{k:i.get(k) for k in ("id","email","name","role","role_class",
        "source","verify_result","verified_at","email_mx","is_do_not_send",
        "is_primary","email_status")} for i in items]
    return hashlib.sha256(json.dumps(compact,sort_keys=True,ensure_ascii=False,
                                     default=str).encode()).hexdigest()


def _history_restriction(restrictions,email):
    email=email.lower()
    return bool(any(
        r.get("severity") in ("hard_block","manual_review_hold")
        and (r.get("channel")=="all"
             or str(r.get("address") or "").strip().lower()==email)
        for r in restrictions))


def reconcile_customer(conn,customer,history,*,revision="legacy",commit=True):
    """Idempotent source-preserving union: one customer+email, all provenance."""
    ensure_schema(conn)
    cid=customer["id"]
    from lanjing_historical_referral_intelligence import explicit_referral
    refs=explicit_referral(history,company_domain=customer.get("domain") or "")
    referrals={x["email"]:x for x in refs["targets"]}
    source={}
    def slot(email):
        email=email.strip().lower()
        if not EMAIL.fullmatch(email):return None
        if email not in source:
            source[email]=dict(email=email,name=None,role=None,
                role_score=0,provenance=[],current_contact_id=None,
                legacy_contact_ids=[],referral_refs=[],historical_blocked=False,
                current_do_not_send=False,current_verified=False,
                current_mx_verified=False)
        return source[email]

    for old in history.get("contacts") or []:
        role=str(old.get("role") or "")
        for addr in old.get("email_addresses") or []:
            x=slot(addr)
            if x is None:continue
            buyer=bool(BUYER.search(role)) and not GENERIC.match(x["email"])
            x["role_score"]=max(x["role_score"],65 if buyer else 5)
            if buyer or not x["name"]:
                x["name"]=old.get("name") or x["name"]
                x["role"]=role or x["role"]
            old_id=str(old.get("legacy_contact_id") or "")
            if old_id and old_id not in x["legacy_contact_ids"]:
                x["legacy_contact_ids"].append(old_id)
            x["provenance"].append("LUOKE:"+old_id)
            x["historical_blocked"] |= bool(
                old.get("legacy_is_do_not_send")
                or str(old.get("legacy_verify_result") or "") in
                   ("退信","无MX","封禁","语法非法")
                or _history_restriction(history.get("restrictions") or [],x["email"]))

    for addr,ref in referrals.items():
        x=slot(addr)
        if x is None:continue
        x["role_score"]=max(x["role_score"],95 if ref["buyer_route"] else 80)
        x["referral_refs"]=ref["evidence_refs"]
        x["provenance"].append("LUOKE:customer_inbound_referral")
        x["historical_blocked"] |= bool(
            ref["historically_restricted"] or
            _history_restriction(history.get("restrictions") or [],x["email"]))
        if ref.get("name"):
            x["name"]=ref["name"]
        if ref.get("historical_role"):
            x["role"]=ref["historical_role"]

    local=_contacts(conn,cid)
    for ct in local:
        x=slot(str(ct.get("email") or ""))
        if x is None:continue
        role=str(ct.get("role") or "")+" "+str(ct.get("role_class") or "")
        buying=bool(BUYER.search(role)) and not GENERIC.match(x["email"])
        verified=bool(ct.get("verify_result")=="通过"
                      and ct.get("email_mx")==1 and ct.get("verified_at")
                      and not ct.get("is_do_not_send"))
        score=(115 if buying and verified else
               70 if buying else 15 if verified else 5)
        x["role_score"]=max(x["role_score"],score)
        if buying or not x["name"]:
            x["name"]=ct.get("name") or x["name"]
            x["role"]=role.strip() or x["role"]
        x["current_contact_id"]=ct["id"]
        x["current_do_not_send"] |= bool(ct.get("is_do_not_send"))
        x["current_verified"] |= verified
        x["current_mx_verified"] |= bool(ct.get("email_mx")==1)
        x["provenance"].append("LANJING:"+ct["id"]+":"+str(ct.get("source") or ""))
        x["historical_blocked"] |= _history_restriction(
            history.get("restrictions") or [],x["email"])

    # One natural person may have several proven addresses. Combine them by
    # actual archived contact ID, never by same name or guessed department.
    # Restriction/MX/ready remain per-address, not magically copied between
    # aliases.
    person_parent={addr:addr for addr in source}
    def root(addr):
        while person_parent[addr]!=addr:
            person_parent[addr]=person_parent[person_parent[addr]]
            addr=person_parent[addr]
        return addr
    for old in history.get("contacts") or []:
        addresses=[str(a).lower().strip() for a in
                   old.get("email_addresses") or []]
        addresses=[a for a in addresses if a in person_parent]
        for a in addresses[1:]:
            person_parent[root(a)]=root(addresses[0])
    groups={}
    for addr in source:
        groups.setdefault(root(addr),[]).append(addr)
    identity={}
    aliases={}
    for mails in groups.values():
        legacy_ids=sorted({lid for addr in mails
                           for lid in source[addr]["legacy_contact_ids"]})
        local_ids=sorted({source[addr]["current_contact_id"] for addr in mails
                          if source[addr]["current_contact_id"]})
        anchor=(legacy_ids[0] if legacy_ids else
                local_ids[0] if local_ids else mails[0])
        person_id="UCONTACT:"+cid+":"+anchor
        for addr in mails:
            identity[addr]=person_id
            aliases[addr]=sorted(mails)

    # A company-wide Luoke hard opt-out is inherited conservatively, but
    # historical ordinary "not contacted" is not inherited as a Lanjing status.
    restrictions=history.get("restrictions") or []
    company_block=any(r.get("severity") in ("hard_block","manual_review_hold")
        and r.get("channel")=="all" for r in restrictions)
    timestamp=now_str()
    for addr,x in source.items():
        hard=bool(company_block or x["historical_blocked"])
        blocked=bool(hard or x["current_do_not_send"])
        eligible=bool(x["current_verified"] and not blocked)
        kind=("named_or_department_buyer" if x["role_score"]>=65
              else "public_gateway" if GENERIC.match(addr) else "other_contact")
        conn.execute("""INSERT INTO unified_contact_records(
            customer_id,email,person_identity_id,email_aliases_json,
            name,role,role_score,contact_kind,
            provenance_json,current_contact_id,luoke_contact_ids_json,
            explicit_referral_refs_json,historical_blocked,current_do_not_send,
            effective_do_not_send,current_verified,current_mx_verified,
            eligible_for_lanjing,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(customer_id,email) DO UPDATE SET
            person_identity_id=excluded.person_identity_id,
            email_aliases_json=excluded.email_aliases_json,
            name=excluded.name,role=excluded.role,role_score=excluded.role_score,
            contact_kind=excluded.contact_kind,
            provenance_json=excluded.provenance_json,
            current_contact_id=excluded.current_contact_id,
            luoke_contact_ids_json=excluded.luoke_contact_ids_json,
            explicit_referral_refs_json=excluded.explicit_referral_refs_json,
            historical_blocked=excluded.historical_blocked,
            current_do_not_send=excluded.current_do_not_send,
            effective_do_not_send=excluded.effective_do_not_send,
            current_verified=excluded.current_verified,
            current_mx_verified=excluded.current_mx_verified,
            eligible_for_lanjing=excluded.eligible_for_lanjing,
            updated_at=excluded.updated_at""",
            (cid,addr,identity[addr],json.dumps(aliases[addr]),
             x["name"],x["role"],x["role_score"],kind,
             json.dumps(sorted(set(x["provenance"])),ensure_ascii=False),
             x["current_contact_id"],
             json.dumps(x["legacy_contact_ids"],ensure_ascii=False),
             json.dumps(x["referral_refs"],ensure_ascii=False),
             int(hard),int(x["current_do_not_send"]),int(blocked),
             int(x["current_verified"]),int(x["current_mx_verified"]),
             int(eligible),timestamp))
    if source:
        placeholders=",".join("?" for _ in source)
        conn.execute("DELETE FROM unified_contact_records WHERE customer_id=? "
                     "AND email NOT IN ("+placeholders+")",(cid,*source.keys()))
    else:
        conn.execute("DELETE FROM unified_contact_records WHERE customer_id=?",(cid,))
    last_sent=conn.execute(
        "SELECT MAX(sent_at) FROM email_outbox WHERE customer_id=? "
        "AND status IN ('sent','sent_archive_failed')",(cid,)).fetchone()[0]
    last_reply=conn.execute(
        "SELECT MAX(received_at_bj) FROM email_inbound WHERE customer_id=?",
        (cid,)).fetchone()[0]
    prior=history.get("historical_only") or {}
    company_info=history.get("company") or {}
    conn.execute("""INSERT INTO unified_customer_relationships(
        customer_id,shared_identity_id,legacy_customer_id,luoke_status,
        luoke_last_touch_at,lanjing_status,lanjing_last_sent_at,
        lanjing_last_reply_at,local_contact_count,snapshot_revision,
        contact_digest,synced_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(customer_id) DO UPDATE SET
        shared_identity_id=excluded.shared_identity_id,
        legacy_customer_id=excluded.legacy_customer_id,
        luoke_status=excluded.luoke_status,
        luoke_last_touch_at=excluded.luoke_last_touch_at,
        lanjing_status=excluded.lanjing_status,
        lanjing_last_sent_at=excluded.lanjing_last_sent_at,
        lanjing_last_reply_at=excluded.lanjing_last_reply_at,
        local_contact_count=excluded.local_contact_count,
        snapshot_revision=excluded.snapshot_revision,
        contact_digest=excluded.contact_digest,synced_at=excluded.synced_at""",
        (cid,history.get("identity_id"),company_info.get("legacy_customer_id"),
         prior.get("status"),prior.get("last_contact_at"),customer.get("status"),
         last_sent,last_reply,len(local),revision,_digest(local),timestamp))
    if commit:conn.commit()
    return {"customer_id":cid,"distinct_contacts":len(source),
            "buyer_routes":sum(x["role_score"]>=65 for x in source.values()),
            "ready":sum(bool(x["current_verified"] and not (
                company_block or x["historical_blocked"]
                or x["current_do_not_send"])) for x in source.values())}


def load(conn,customer_id,*,repository=None):
    """No per-call Luoke archive fetch. Missing sync returns None (fail closed)."""
    if repository is not None:
        if repository.conn is not conn:raise ValueError("Directory connection mismatch")
        relation=repository.directory_relation(customer_id)
    else:
        exists=conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='unified_customer_relationships'").fetchone()
        if not exists:return None
        relation=conn.execute(
            "SELECT * FROM unified_customer_relationships WHERE customer_id=?",
            (customer_id,)).fetchone()
    if not relation:return None
    # Current validation / DNC must never be read from a stale cached
    # projection. The original source rows remain authoritative.
    current=repository.directory_contacts(customer_id) if repository is not None else _contacts(conn,customer_id)
    if _digest(current)!=relation["contact_digest"]:
        return None
    contacts=(repository.directory_records(customer_id) if repository is not None else
        [dict(r) for r in conn.execute(
        "SELECT * FROM unified_contact_records WHERE customer_id=? "
        "ORDER BY role_score DESC,eligible_for_lanjing DESC,email",(customer_id,))])
    return {"relation":dict(relation),"contacts":contacts}


def sync_batch(conn,*,limit=60,history_lookup=None,revision=None):
    """Autonomous incremental backfill, no live research or Provider call."""
    ensure_schema(conn)
    stamp=now_str()
    cutoff=(datetime.strptime(stamp,"%Y-%m-%d %H:%M:%S")
            -timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    if revision is None:
        revision=KNOWLEDGE.status().get("source_sha256") or "unknown"
    rows=conn.execute("""SELECT c.*,l.legacy_customer_id
        FROM customers c LEFT JOIN lanjing_history_links l
        ON l.lanjing_customer_id=c.id
        LEFT JOIN unified_customer_relationships u ON u.customer_id=c.id
        WHERE IFNULL(c.merged_into,'')=''
          AND (u.customer_id IS NULL OR u.snapshot_revision<>?
             OR c.updated_at>u.synced_at OR u.synced_at<?
             OR u.local_contact_count<>(
                SELECT COUNT(*) FROM contacts ct WHERE ct.customer_id=c.id)
             OR EXISTS(SELECT 1 FROM contacts ct WHERE ct.customer_id=c.id
                       AND ct.verified_at>u.synced_at)
             OR EXISTS(SELECT 1 FROM email_outbox e
                       WHERE e.customer_id=c.id AND e.updated_at>u.synced_at)
             OR EXISTS(SELECT 1 FROM email_inbound i
                       WHERE i.customer_id=c.id AND i.updated_at>u.synced_at))
        ORDER BY CASE WHEN u.customer_id IS NULL THEN 0 ELSE 1 END,
                 COALESCE(u.synced_at,''),c.id LIMIT ?""",
        (revision,cutoff,max(1,min(int(limit),285)))).fetchall()
    finished=[];failures=[]
    for row in rows:
        customer=dict(row)
        try:
            legacy=customer.get("legacy_customer_id")
            history=((history_lookup(legacy) if history_lookup
                      else KNOWLEDGE.history(legacy,max_evidence=120))
                     if legacy else {"company":{},"contacts":[],
                                     "restrictions":[],"evidence":[],
                                     "historical_only":{}})
            finished.append(reconcile_customer(
                conn,customer,history,revision=revision))
        except Exception as ex:
            conn.rollback()
            failures.append({"customer_id":customer["id"],
                             "error":type(ex).__name__})
    return {"version":VERSION,"synced":len(finished),
            "contact_records":sum(x["distinct_contacts"] for x in finished),
            "failures":failures[:10],"sent":False,"approved":False}
