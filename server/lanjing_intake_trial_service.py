"""Time-boxed *CRM-owned* first-contact preparation for fresh intake customers.

This lane's only permitted outbound artifact is a draft awaiting human approval.
Named buyer, exact SKU and proven current purchases are soft evidence gaps.
Real opt-outs, hard bounces, exact duplicate firms, country exclusions, false
sender identity, unverified MX and old referral restrictions remain hard stops.

No deadline converts a hard stop into a send authorization.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from zoneinfo import ZoneInfo

import agent_work_service as AWS
import customer_intake as INTAKE
import crm_contact_research_service as CONTACT
import emailcheck as EC
import email_ai_provider as AIP
import email_outbox_service as EOS
import lanjing_country_only_policy as COUNTRY
import lanjing_initial_outreach_service as FIRST
import lanjing_intake_progress_service as PROGRESS
import lanjing_verified_research_outreach_service as COPY
import lanjing_historical_referral_intelligence as REFERRAL
import luoke_business_context as LBC
import services as SV
from db import IdGen,get_conn,now_str
import database_access as DB_ACCESS

VERSION = "lanjing-intake-timeboxed-first-touch-v1"
COPY_RECOVERY_VERSION = "official_gateway_inquiry_v2"
CURRENT_EVIDENCE_RECOVERY_VERSION="official_gateway_inquiry_v3_current_state"
DECISION_DEADLINE_MINUTES = 30
RETRY_MINUTES = 7
MAX_ATTEMPTS = 3
CONTACT_REFRESH_HOURS = 24
HARD_STOP = re.compile(
    r"do not contact|don't contact|unsubscribe|opt.?out|not interested|"
    r"拒绝联系|禁止联系|不再开发|请勿联系|退订|不需要联系", re.I)
RELEVANT = re.compile(
    r"masterbatch|母粒|polymer|塑料|compound|配混|film|薄膜|"
    r"coating|涂料|rubber|橡胶|resin|树脂|plastic",re.I)


def _time():
    return dt.datetime.now(ZoneInfo("Asia/Shanghai"))


def _parse(value):
    try:
        return dt.datetime.fromisoformat(str(value or "")[:19])
    except (TypeError, ValueError):
        return None


def _entry(conn, cid, *, manually_authorized=False,repository=None):
    if repository is not None:
        if repository.conn is not conn:raise ValueError("Intake dependency entry mismatch")
        return repository.entry(cid,manually_authorized=True) if manually_authorized else repository.entry(cid)
    # An owner-approved intake has already left the technical hold. It must
    # remain in the autonomous REVIEW-DRAFT lane; never require the owner to
    # hand-write the mail after explicitly approving first-touch preparation.
    status_sql = ("c.excluded=0 AND c.status='待开发' "
                  "AND COALESCE(c.exclude_reason,'')=''"
                  if manually_authorized else
                  "c.excluded=1 AND c.status='待背调' AND c.exclude_reason=?")
    values = (cid,) if manually_authorized else (cid,INTAKE.HOLD)
    r=conn.execute(
        f"""SELECT c.*,i.created_at AS intake_created_at
           FROM customers c JOIN crm_customer_intake i
             ON i.customer_id=c.id AND i.status='created_hold'
           WHERE c.id=? AND {status_sql}
             AND c.source_primary='Customer Intake'
             AND COALESCE(c.merged_into,'')=''
           ORDER BY i.created_at LIMIT 1""",values
    ).fetchone()
    return dict(r) if r else None


CARD_SOURCE_PREFIX="Customer Intake business card:"
CARD_PENDING_NOTE="intake_business_card_mx_unverified_owner_identity"
CARD_IMPORT_AUDIT="历史展会名片联系人逐条导入，待公司/邮箱及岗位独立核验"
CARD_IMPORT_HOLD_AUDIT="名片未经独立核验，导入后禁发状态回读修正"
# A newer importer writes this separate technical hold after contact creation.
# It records UNVERIFIED, not a recipient's no-contact request or a bounce.
# Recognize only this exact audited reason; later human edits still prevail.
CARD_IMPORT_FOLLOWUP_HOLD_AUDIT="历史展会名片未核验联系人：修正接入后禁发标志，禁止对外触达"
# The current exhibition batch importer uses this exact phrase. This is
# an *import-only technical hold*, never an opt-out from the card holder.
CARD_IMPORT_CURRENT_HOLD_AUDIT="历史展会名片未核验，导入联系人必须禁发"
CARD_IMPORT_ARCHIVE_READBACK_AUDIT="历史展会名片未经独立核验，导入后禁发状态回读修正"
CARD_IMPORT_API_READBACK_AUDIT="历史展会名片未核验；导入后API回读纠正禁发字段"
CARD_IMPORT_AUDITS=(CARD_IMPORT_AUDIT,CARD_IMPORT_HOLD_AUDIT,
                    CARD_IMPORT_FOLLOWUP_HOLD_AUDIT,
                    CARD_IMPORT_CURRENT_HOLD_AUDIT,CARD_IMPORT_ARCHIVE_READBACK_AUDIT,CARD_IMPORT_API_READBACK_AUDIT)


ORIGINAL_MATERIAL_PREFIX="Customer Intake original material:"
LEDGER_CARD_PREFIX=CARD_SOURCE_PREFIX+"ledger:"
LEDGER_CARD_ACTOR="lanjing_intake_trial_worker"
LEDGER_CARD_REASON="Exact original exhibition ledger receipt matched current CRM customer, contact, name and email"
IMPORT_DNC_REPAIR_REASON="Correct audited exhibition import technical hold; verification and approval still required"

SOURCE_CLEAR_ACTOR="human_requested_20261118"
SOURCE_CLEAR_REASON="澜晶禁联清理：仅保留已证实收件人不存在永久退信；洛可历史限制、待核验、无MX、临时/策略性退信不作为澜晶禁联"

_CARD_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _card_secondary_emails_from_notes(notes: str | None, primary_email: str | None = None) -> list[str]:
    """Extract additional emails preserved on an original business card note.

    Skips OCR typo originals when an explicit spelling-correction section is
    present, and filters directory/placeholder/noncommercial/malformed emails.
    """
    raw = str(notes or "")
    if not raw or "【邮箱拼写更正" in raw:
        return []
    import third_party_directory_policy as DIR_POLICY
    primary = str(primary_email or "").strip().lower()
    found: list[str] = []
    for line in raw.splitlines():
        if "其他邮箱" not in line and "原始邮箱全部字符串" not in line:
            continue
        for match in _CARD_EMAIL_RE.findall(line):
            addr = match.strip().lower()
            if not addr or addr == primary or addr in found:
                continue
            if DIR_POLICY.is_directory_or_placeholder_email(addr):
                continue
            if DIR_POLICY.is_noncommercial_or_malformed_email(addr):
                continue
            found.append(addr)
    return found


def _intake_card_leads(conn,cid,*,repository=None):
    """Only explicit named+email card rows in the original saved intake
    (including secondary emails recorded on the same original card).

    This is a card CLAIM, not verified employment or present buyer intent.
    Never synthesize an address or harvest an unlabeled free-mail candidate.
    """
    out=[]
    from approval_evidence_repository import EvidenceRepository
    rows=(repository or EvidenceRepository(conn)).card_rows(cid)
    for row in rows:
        memo=str(row["notes"] or "")[:24000]
        if not re.search(r"名片|business\s*card",memo,re.I):
            continue
        for line in memo.splitlines():
            if "候选联系人：" not in line:
                continue
            name=re.search(r"姓名[：:]\s*([^；;\n]{2,90})",line)
            if not name:
                continue
            person=name.group(1).strip()
            if len(person)<2 or "@" in person:
                continue
            emails=[m.strip().lower() for m in _CARD_EMAIL_RE.findall(line)]
            if not emails:
                continue
            role=re.search(r"岗位[：:]\s*([^；;\n]{2,70})",line)
            phone=re.search(r"电话[：:]\s*([^；;\n]{6,35})",line)
            for idx, email in enumerate(emails):
                if not re.fullmatch(
                        r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",email):
                    continue
                if any(x["email"]==email for x in out):
                    continue
                out.append({
                    "intake_id":row["id"],"name":person,"email":email,
                    "role":role.group(1).strip() if role else "",
                    "phone":phone.group(1).strip() if phone else "",
                    "source":CARD_SOURCE_PREFIX+row["id"],
                    "secondary_card_email": idx > 0})
                if len(out)>=10:return out
    # Also preserve secondary emails explicitly recorded on existing card contacts'
    # notes (e.g. "其他邮箱：dipesh@sunplast.in" when primary was sales@sunplast.in).
    isolated_pg=bool(repository is not None and (
        getattr(repository,"_p3_role",False)
        or (getattr(repository,"index",0) and not getattr(conn,"_is_pg_compat",False))
    ))
    if not isolated_pg and DB_ACCESS.table_exists(conn,"contacts"):
        for crow in conn.execute(
            """SELECT name,role,phone,email,source,notes FROM contacts
               WHERE customer_id=? AND name IS NOT NULL AND trim(name)<>''
                 AND (notes LIKE '%其他邮箱%' OR notes LIKE '%原始邮箱全部字符串%')
                 AND (COALESCE(source,'') LIKE 'Customer Intake business card:%'
                      OR notes LIKE '%历史展会名片%')
               ORDER BY id""",
            (cid,),
        ).fetchall():
            cdict=dict(crow)
            person=str(cdict.get("name") or "").strip()
            if len(person)<2 or "@" in person:
                continue
            src=str(cdict.get("source") or "").strip()
            if not src.startswith((CARD_SOURCE_PREFIX,LEDGER_CARD_PREFIX)):
                if rows:
                    src=CARD_SOURCE_PREFIX+rows[0]["id"]
                else:
                    continue
            for sec_email in _card_secondary_emails_from_notes(cdict.get("notes"),cdict.get("email")):
                if any(x["email"]==sec_email for x in out):
                    continue
                out.append({
                    "intake_id":rows[0]["id"] if rows else None,
                    "name":person,"email":sec_email,
                    "role":str(cdict.get("role") or "").strip(),
                    "phone":str(cdict.get("phone") or "").strip(),
                    "source":src,
                    "secondary_card_email":True,
                    "parent_card_notes":str(cdict.get("notes") or "")[:1500],
                })
                if len(out)>=10:return out
    return out


def _intake_original_leads(conn,cid,*,repository=None):
    """Exact saved original contact claims, not generic external research hints."""
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    out=_intake_card_leads(conn,cid,repository=repo)
    rows=repo.rows("original_material_rows",cid)
    explicit=re.compile(r"用户(?:上传|提供)(?:的)?(?:原始)?(?:资料|文档|名单|展会资料)|展会(?:联系人名单|资料)|owner[- ]supplied (?:document|contact list)|exhibition contact list",re.I)
    for row in rows:
        for line in str(row['notes'] or '').splitlines():
            if "候选联系人：" not in line or not explicit.search(line):continue
            name=re.search(r"姓名[：:]\s*([^；;\n]{2,90})",line)
            email=re.search(r"邮箱[：:]\s*([^\s；;<>@]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",line,re.I)
            if not name or not email:continue
            n=name.group(1).strip();e=email.group(1).lower()
            if "@" in n or any(x['email']==e for x in out):continue
            role=re.search(r"岗位[：:]\s*([^；;\n]{2,70})",line)
            out.append({"intake_id":row["id"],"name":n,"email":e,"role":role.group(1).strip() if role else "","phone":"","source":ORIGINAL_MATERIAL_PREFIX+row["id"]})
    return out

def _ledger_card_claim(store,cid,contact):
    source=str(contact.get("source") or "")
    addr=str(contact.get("email") or "").strip().lower()
    name=str(contact.get("name") or "").strip().casefold()
    if not source.startswith(LEDGER_CARD_PREFIX):return None
    if not store.available("crm_customer_intake"):return None
    # Only the audited local ledger receipt can establish this provenance.
    # Source strings or mutable notes alone never establish a source claim.
    row=store.card_receipt(contact.get("id"),LEDGER_CARD_ACTOR,LEDGER_CARD_REASON,source)
    if not row:return None
    try:proof=json.loads(row["evidence_json"] or "{}")
    except (ValueError,TypeError):return None
    if not isinstance(proof,dict) or not isinstance(proof.get("name",""),str):return None
    if (proof.get("customer_id")!=cid or proof.get("contact_id")!=contact.get("id")
            or proof.get("email")!=addr or proof.get("name","").casefold()!=name
            or proof.get("source_key")!=source[len(LEDGER_CARD_PREFIX):]
            or not proof.get("identity_resolved")):return None
    return {"intake_id":None,"name":str(contact.get("name") or ""),"email":addr,
        "role":str(contact.get("role") or ""),"phone":"","source":source}


def _original_claim(conn,cid,contact,*,repository=None):
    if not contact:return None
    source=str(contact.get('source') or '')
    if source and not source.startswith((CARD_SOURCE_PREFIX,ORIGINAL_MATERIAL_PREFIX,"External Agent API:")):return None
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if not repo.available("crm_customer_intake"):return None
    addr=str(contact.get('email') or '').strip().lower()
    name=str(contact.get('name') or '').strip().casefold()
    if source.startswith(LEDGER_CARD_PREFIX):
        return _ledger_card_claim(repo,cid,contact)
    if name:
        return next((x for x in _intake_original_leads(conn,cid,repository=repo)
            if x['name'].casefold()==name and x['email']==addr
            and (not source or source==x['source'] or source.startswith("External Agent API:"))),None)
    # An explicitly recorded card email can be original evidence even if
    # the handwritten name was unreadable. Never infer a person from it.
    if not addr:return None
    for row in repo.rows("original_card_email_rows",cid):
        ref=CARD_SOURCE_PREFIX+row["id"]
        if source and source!=ref and not source.startswith("External Agent API:"):continue
        for line in str(row["notes"] or "").splitlines():
            if "候选联系人：" not in line or "历史展会名片" not in line or "姓名：" in line:continue
            m=re.search(r"邮箱[：:]\s*([^\s；;<>@]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",line,re.I)
            if m and m.group(1).lower()==addr:
                return {"intake_id":row["id"],"name":"","email":addr,"role":"","phone":"","source":ref}
    return None

def card_import_hold_repair_plan(conn, contact):
    """Strict classification of importer-only DNC, including phone-only cards.
    Read only. A real restriction always wins; no source inference from MX.
    """
    import quickemailverification_service as Q
    from lanjing_qev_contact_recovery import _hard_bounced
    c=dict(contact)
    if not c.get("is_do_not_send"):return None,"not_held"
    card_note="历史展会名片" in str(c.get("notes") or "")
    official_pending=bool(str(c.get("source") or "").startswith(CONTACT.SOURCE_PREFIX+":")
        and c.get("verify_result")=="待核验" and c.get("verify_note")==CONTACT.PENDING_VERIFY_NOTE)
    if not (card_note or official_pending):return None,"not_card_or_official_pending"
    logs=conn.execute("""SELECT actor,field,old_value,new_value,reason FROM change_log
        WHERE entity='contacts' AND entity_id=? AND field IN ('email','is_do_not_send','verify_result')
        ORDER BY id""",(c["id"],)).fetchall()
    holds=[x for x in logs if x["field"]=="is_do_not_send" and str(x["new_value"])=="1"]
    if not holds or any(x["actor"]!="web" or x["reason"] not in CARD_IMPORT_AUDITS for x in holds):
        return None,"real_or_unproven_hold"
    if _contact_has_operator_restriction(conn,c,card_claim=True):return None,"other_restriction"
    if c.get("verify_result") not in (None,"","待核验") or str(c.get("email_status") or "") not in ("","unverified"):
        return None,"verification_or_bounce_evidence"
    if c.get("email_mx") is not None or c.get("verified_at"):return None,"verification_evidence"
    addr=Q.normalize(c.get("email"))
    if addr and (Q.explicitly_invalid(conn,addr) or _hard_bounced(conn,addr) or conn.execute(
        "SELECT 1 FROM events WHERE lower(trim(coalesce(bounce_addr,'')))=? LIMIT 1",(addr,)).fetchone()):
        return None,"bounce_or_invalid_evidence"
    # Verify email has not been changed after the exact original import audit.
    claim=_original_claim(conn,c["customer_id"],c) if addr else None
    if addr and not claim and not official_pending and not any(x["actor"]=="web" and x["field"]=="email" and x["reason"] in CARD_IMPORT_AUDITS
        and Q.normalize(x["new_value"])==addr for x in logs):
        return None,"original_email_audit_missing"
    source=c.get("source")
    if claim and not source:source=claim["source"]
    return {"id":c["id"],"customer_id":c["customer_id"],"source":source,
        "email":addr,"exact_claim":bool(claim),"old_source":c.get("source"),
        "old_verify":c.get("verify_result"),"old_note":c.get("verify_note"),"official_pending":official_pending},("official_pending" if official_pending and not card_note else "email_pending" if addr else "no_email")


def repair_card_import_holds(conn, *, apply=False):
    """Only exact audited import holds; caller owns transaction and commit."""
    rows=conn.execute("""SELECT * FROM contacts co WHERE is_do_not_send=1
        AND (notes LIKE '%历史展会名片%' OR EXISTS(SELECT 1 FROM change_log l
            WHERE l.entity='contacts' AND l.entity_id=co.id AND l.field='is_do_not_send'
              AND l.new_value='1' AND l.actor='web' AND l.reason IN (?,?,?,?,?,?)))
        ORDER BY id""",CARD_IMPORT_AUDITS).fetchall()
    fixed=[];retained=[]
    for row in rows:
        plan,reason=card_import_hold_repair_plan(conn,row)
        if not plan:
            retained.append({"id":row["id"],"customer_id":row["customer_id"],"reason":reason})
            continue
        if apply:
            note=plan["old_note"] if plan["official_pending"] else CARD_PENDING_NOTE if plan["exact_claim"] else "original_material_verification_pending" if plan["email"] else "original_card_no_email"
            changed=conn.execute("""UPDATE contacts SET is_do_not_send=0,
                verify_result='待核验',verify_note=?,source=?
                WHERE id=? AND customer_id=? AND is_do_not_send=1
                  AND coalesce(email,'')=coalesce(?,'')
                  AND coalesce(verify_result,'') IN ('','待核验')
                  AND email_mx IS NULL AND verified_at IS NULL""",
                (note,plan["source"],row["id"],row["customer_id"],row["email"])).rowcount
            if changed!=1:raise RuntimeError("card_import_repair_concurrent_change:"+row["id"])
            for key,old,new in (("is_do_not_send",1,0),("verify_result",plan["old_verify"],"待核验"),
                                ("verify_note",plan["old_note"],note),("source",plan["old_source"],plan["source"])):
                SV.log_change(conn,"contacts",row["id"],key,old,new,
                    actor="lanjing_intake_trial_worker",reason=IMPORT_DNC_REPAIR_REASON)
        fixed.append({"id":row["id"],"customer_id":row["customer_id"],"reason":reason,"exact_claim":plan["exact_claim"]})
    requeued=[]
    if apply:
        for cid in sorted({x["customer_id"] for x in fixed if x["exact_claim"] and x["reason"]=="email_pending"}):
            account=_entry(conn,cid)
            if not account or HARD_STOP.search(str(account.get("notes") or "")):continue
            candidate=_candidate(conn,account)
            if not candidate or not candidate.get("_original_first") or candidate.get("is_do_not_send"):continue
            if FIRST._has_touch(conn,cid) or FIRST._has_customer_inbound(conn,cid) or FIRST._active_draft(conn,cid) or FIRST._pending_whatsapp(conn,cid):continue
            job=conn.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,)).fetchone()
            if not job or job["outbox_id"]:continue
            allowed=job["stage"] in ("category_evidence_waiting","contact_research_pending","auto_deferred_no_contact","evidence_insufficient_no_contact","auto_deferred_no_domain","evidence_insufficient_no_domain")
            # The source correction changes the recipient context. Reopen only
            # the explicit old cached-copy rejection, never unsettled receipts.
            allowed=allowed or (job["stage"]=="needs_human" and str(job["last_error"] or "").startswith("copy_generation:provider_copy_rejected_cached:"))
            if not allowed:continue
            stamp=now_str()
            changed=conn.execute("""UPDATE crm_intake_trial_jobs SET stage='card_first_touch_pending',contact_id=?,
                next_attempt_at=?,updated_at=?,last_error='original_card_import_hold_corrected'
                WHERE customer_id=? AND outbox_id IS NULL AND stage=? AND coalesce(last_error,'')=?""",
                (candidate["id"],stamp,stamp,cid,job["stage"],job["last_error"] or "")).rowcount
            if changed:
                SV.log_change(conn,"crm_intake_trial_jobs",cid,"stage",job["stage"],"card_first_touch_pending",
                    actor="lanjing_intake_trial_worker",reason="Original card source technical DNC corrected; verify exact address first; preserve previous attempts")
                requeued.append(cid)
    return {"scanned":len(rows),"eligible":fixed,"retained":retained,"requeued":requeued}


def normalize_original_contacts(conn,cid,*,normalized_ids=None,repository=None):
    """Worker-only provenance repair; never establishes identity or validity."""
    import lanjing_contact_priority as P
    if repository is not None and repository.conn is not conn:raise ValueError("Intake normalization connection mismatch")
    n=0
    for lead in _intake_original_leads(conn,cid,repository=repository):
        row=repository.original_contact(cid,lead["email"]) if repository else conn.execute("SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=?",(cid,lead['email'])).fetchone()
        if not row:
            is_orig_material=lead['source'].startswith(ORIGINAL_MATERIAL_PREFIX)
            is_secondary_card=bool(lead.get("secondary_card_email")) and lead['source'].startswith((CARD_SOURCE_PREFIX,LEDGER_CARD_PREFIX))
            if not (is_orig_material or is_secondary_card):continue
            if not P.cold_referral_eligible(lead):continue
            if (repository.bounced(lead["email"]) if repository else conn.execute("SELECT 1 FROM events WHERE lower(trim(COALESCE(bounce_addr,'')))=? LIMIT 1",(lead['email'],)).fetchone()):continue
            contact_id=repository.allocate_original_contact() if repository else IdGen(conn,"contacts","CON").next()
            note_text=(
                "【历史展会名片附加邮箱自动拆分】原名片含多个邮箱，已保留完整原始名片信息；待独立 MX/QEV 核验。\n"
                +str(lead.get("parent_card_notes") or "")
                if is_secondary_card else
                "Exact original supplied material; identity and role unverified."
            )
            if repository:repository.insert_original_contact(contact_id,cid,lead,CARD_PENDING_NOTE)
            else:conn.execute(
                "INSERT INTO contacts(id,customer_id,name,role,phone,email,email_type,source,verify_result,verify_note,is_do_not_send,notes) VALUES(?,?,?,?,?,?,'named',?,'待核验',?,0,?)",
                (contact_id,cid,lead['name'],lead['role'] or None,lead.get('phone') or None,lead['email'],lead['source'],CARD_PENDING_NOTE,note_text))
            SV.log_change(conn,"contacts",contact_id,"source",None,lead['source'],
                reason=("原名片多邮箱自动拆分入库；待独立核验" if is_secondary_card else "Structured original supplied contact, not verified"),
                actor="lanjing_intake_trial_worker",write_row=repository.original_contact_audit if repository else None)
            n+=1
            if normalized_ids is not None:normalized_ids.append(contact_id)
            continue
        c=dict(row)
        if not _original_claim(conn,cid,c,repository=repository) or not P.cold_referral_eligible(c):continue
        if str(c.get('source') or '') not in ('',lead['source'],'External Agent API:unverified','External Agent API:third_party','External Agent API:official'):continue
        if c.get('verify_result') not in (None,'','待核验','通过'):continue
        if c.get('is_do_not_send') or _contact_has_operator_restriction(conn,c,card_claim=True,repository=repository):continue
        if (repository.bounced(lead["email"]) if repository else conn.execute("SELECT 1 FROM events WHERE lower(trim(COALESCE(bounce_addr,'')))=? LIMIT 1",(lead['email'],)).fetchone()):continue
        if c.get('verify_result')=='通过' and c.get('email_mx')==1 and c.get('verified_at'):
            if c.get('source')==lead['source']:continue
            changed=repository.update_original_contact(c,cid,lead["source"],CARD_PENDING_NOTE,verified=True) if repository else conn.execute("UPDATE contacts SET source=? WHERE id=? AND customer_id=? AND is_do_not_send=0 AND COALESCE(source,'')=?",(lead['source'],c['id'],cid,c.get('source') or '')).rowcount
        else:
            if c.get('source')==lead['source'] and c.get('verify_note')==CARD_PENDING_NOTE:continue
            changed=repository.update_original_contact(c,cid,lead["source"],CARD_PENDING_NOTE,verified=False) if repository else conn.execute("""UPDATE contacts SET source=?,verify_result='待核验',verify_note=?
                WHERE id=? AND customer_id=? AND is_do_not_send=0 AND COALESCE(source,'')=? AND COALESCE(verify_result,'') IN ('','待核验','通过')""",(lead['source'],CARD_PENDING_NOTE,c['id'],cid,c.get('source') or '')).rowcount
        if changed:
            SV.log_change(conn,"contacts",c['id'],"source",c.get('source'),lead['source'],reason="Exact original supplied contact; independent verification required",actor="lanjing_intake_trial_worker",write_row=repository.original_contact_audit if repository else None)
            n+=1
            if normalized_ids is not None:normalized_ids.append(c["id"])
    return n


def _card_contact(conn,customer,contact,*,repository=None):
    """Exact match to a saved source row; no website or mail-owner assumption."""
    if not customer or not contact or not contact.get("name"):
        return False
    source=str(contact.get("source") or "")
    if not (source.startswith(CARD_SOURCE_PREFIX)
            or source.startswith("External Agent API:")):
        return False
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if source.startswith(LEDGER_CARD_PREFIX):
        return bool(_ledger_card_claim(store,customer["id"],contact))
    return any(
        x["name"].casefold()==str(contact["name"]).strip().casefold()
        and x["email"]==str(contact.get("email") or "").strip().lower()
        and (source==x["source"] or source.startswith("External Agent API:"))
        for x in _intake_card_leads(conn,customer["id"],repository=store))


def _contact_has_operator_restriction(conn,contact,*,card_claim=False,repository=None):
    """An import audit is provenance, not an operator's no-contact decision.

    Only a card contact exactly matched to the original intake can ignore the
    precise legacy *creation* audit. Subsequent edits, opt-outs and bounces
    retain their normal priority.
    """
    if repository is not None and repository.conn is not conn:raise ValueError("Operator evidence connection mismatch")
    rows=repository.operator_rows(contact["id"]) if repository else conn.execute(
        """SELECT actor,reason,field,new_value FROM change_log
           WHERE entity='contacts' AND entity_id=?
             AND field IN ('is_do_not_send','verify_result','email')
             AND actor NOT IN
                ('lanjing_research_verifier','lanjing_parallel_person_verifier',
                 'lanjing_legacy_card_sync','lanjing_contact_dnd_reclass_v1',
                 'system','agent','lanjing_legacy_referral_worker',
                 'lanjing_intake_trial_worker')""",
        (contact["id"],)).fetchall()
    repaired=not contact.get("is_do_not_send") and bool(repository.operator_repair(contact["id"],IMPORT_DNC_REPAIR_REASON) if repository else conn.execute(
        """SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=? AND field='is_do_not_send'
            AND actor='lanjing_intake_trial_worker' AND reason=? AND old_value='1' AND new_value='0'""",
        (contact["id"],IMPORT_DNC_REPAIR_REASON)).fetchone())
    return any(not ((card_claim and ((x["actor"]=="web"
                    and str(x["reason"] or "") in CARD_IMPORT_AUDITS)
                    or (x["actor"]==SOURCE_CLEAR_ACTOR and x["field"]=="is_do_not_send"
                        and str(x["new_value"])=="0" and x["reason"]==SOURCE_CLEAR_REASON)))
                    or (repaired and x["actor"]=="web" and x["field"]=="is_do_not_send"
                        and x["reason"] in CARD_IMPORT_AUDITS))
               for x in rows)


def _card_company_note_route(conn,customer,contact,*,repository=None):
    """Owner card-business note plus a separately sourced company inbox.

    The historical annotation supports an introductory SUPPLY TOPIC only;
    it does not prove current purchases or a card holder's employment.
    """
    if not customer or not contact or not contact.get("email"):
        return False
    src=str(contact.get("source") or "")
    official_prefix=CONTACT.SOURCE_PREFIX+":"
    if not src.startswith(official_prefix):
        return False
    if not PROGRESS._same_official(
            src[len(official_prefix):],customer.get("domain")):
        return False
    return bool(COPY._exhibition_card_business_hints(conn,customer,repository=repository) if repository else COPY._exhibition_card_business_hints(conn,customer))


def reconcile_card_prefixed_seller_grade_gate_once(conn, *, limit=4):
    """Recover one false pre-approval grade rejection from old prefix parsing.

    Only for card-sourced prospective seller offers already present in the
    immutable original intake and in the active Lanjing product catalog.
    A product proposal is NOT a buyer use, current PO or technical fit.
    Re-run fresh AI + independent history, grade, signatures and approval;
    never reuse old unapproved bytes or skip any actual DNC restriction.
    """
    rows=conn.execute(
        """SELECT t.customer_id,t.last_error
           FROM crm_intake_trial_jobs t JOIN customers c
             ON c.id=t.customer_id
           WHERE t.stage='needs_human' AND t.outbox_id IS NULL
             AND t.last_error LIKE
                 'draft_approval_gate:首封产品 % 未通过当前独立官方应用证据复核%'
             AND c.status='待背调' AND c.excluded=1
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=c.id
                 AND l.field='card_independent_website_recovery')
             AND NOT EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=c.id
                 AND l.field='card_prefixed_seller_offer_gate_recovery')
           ORDER BY t.updated_at,t.customer_id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),10)))
    ).fetchall()
    recovered=[]
    for row in rows:
        cid=row["customer_id"]
        match=re.search(
            r"首封产品\s+([A-Z0-9]+-[0-9A-Z-]+)\s+未通过当前独立官方应用证据复核",
            str(row["last_error"] or ""),re.I)
        if not match:
            continue
        code=match.group(1).upper()
        cust=_entry(conn,cid)
        person=_candidate(conn,cust) if cust else None
        if (not person or not _card_contact(conn,cust,person)
                or person.get("verify_result")!="通过"
                or person.get("email_mx")!=1 or not person.get("verified_at")
                or person.get("is_do_not_send")):
            continue
        try:
            import luoke_business_context as PRODUCT_SCOPE
            available=PRODUCT_SCOPE.allowed_products(conn)
            catalog={str(p.get("code") or "").upper():p for p in available}
            nominated=COPY._intake_sellable_offer_hints(conn,cust,catalog)
            if code not in {x["code"] for x in nominated}:
                continue
            _,hist=FIRST._facts(conn,cid,person["email"],require_link=False)
            if _hard_errors(conn,cust,person,hist):
                continue
        except Exception:
            continue
        stamp=now_str()
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs SET
                   stage='card_first_touch_pending',
                   next_attempt_at=?,last_error='card_prefixed_seller_offer_recheck',
                   updated_at=?
               WHERE customer_id=? AND stage='needs_human'
                 AND outbox_id IS NULL
                 AND last_error=?""",
            (stamp,stamp,cid,row["last_error"])
        ).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "card_prefixed_seller_offer_gate_recovery",
                row["last_error"],"one_independently_rechecked_seller_offer",
                reason="旧审批解析不认识接入产品前缀，如Antioxidant AO-168；"
                       "仅对原始名片接入、独立MX验证联系人、澜晶可售牌号"
                       "恢复一次AI首封，所有客户需求/技术适配/禁联/签名/"
                       "人工审批门禁仍严格检查；不自动发送",
                actor="lanjing_intake_trial_worker")
            recovered.append(cid)
    return recovered


def reconcile_card_only_false_demand_copy_once(conn,*,limit=4):
    """One AI-policy-version retry after a confirmed card-only copy rejection.

    Provider cache already has a rejected receipt. Reopen only when the sole
    rejection was unsupported buyer demand and a named card contact has
    independently passed MX. Fresh Provider prompt must be buyer-neutral;
    the central unsupported-demand/other actual safety gates stay unchanged.
    """
    if not DB_ACCESS.table_exists(conn,"provider_copy_yield"):
        return []
    rows=conn.execute(
        """SELECT t.customer_id
           FROM crm_intake_trial_jobs t JOIN customers c
             ON c.id=t.customer_id
           JOIN provider_copy_yield p ON p.customer_id=c.id
           WHERE t.stage='needs_human'
             AND t.last_error LIKE
                'copy_generation:provider_copy_rejected%'
             AND t.outbox_id IS NULL
             AND p.task_name='generate_initial_outreach_v1:central_copy_gate'
             AND p.last_outcome='provider_copy_rejected'
             AND p.reason='asserted_unverified_customer_demand'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=c.id
                 AND l.field='card_independent_website_recovery')
             AND NOT EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=c.id
                 AND l.field='card_only_copy_purpose_v2_recovery')
           ORDER BY t.updated_at,t.customer_id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),10)))
    ).fetchall()
    recovered=[]
    for row in rows:
        cid=row["customer_id"]
        customer=_entry(conn,cid)
        contact=_candidate(conn,customer) if customer else None
        if (not contact or not _card_contact(conn,customer,contact)
                or contact.get("verify_result")!="通过"
                or contact.get("email_mx")!=1
                or not contact.get("verified_at")
                or contact.get("is_do_not_send")):
            continue
        try:
            _,hist=FIRST._facts(
                conn,cid,contact["email"],require_link=False)
            if _hard_errors(conn,customer,contact,hist):
                continue
        except Exception:
            continue
        stamp=now_str()
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs SET
                   stage='card_first_touch_pending',
                   next_attempt_at=?,last_error='card_only_copy_purpose_v2',
                   updated_at=?
               WHERE customer_id=? AND stage='needs_human'
                 AND outbox_id IS NULL
                 AND last_error LIKE
                    'copy_generation:provider_copy_rejected%'""",
            (stamp,stamp,cid)
        ).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "card_only_copy_purpose_v2_recovery",
                "provider_rejected_unverified_buyer_demand",
                "one_new_buyer_neutral_supplier_introduction",
                reason="名片个人邮箱MX核验完成，首次AI文案有无证据采购需求"
                       "表述被事实检查拒绝；新版提示严格只介绍卖方供应能力，"
                       "单次恢复保留原拒绝证据；不豁免任何事实和发信门禁",
                actor="lanjing_intake_trial_worker")
            recovered.append(cid)
    return recovered


# A closed allowlist of old purely subjective/lexical Provider-copy vetoes.
# Unknown seller SKUs, hard DNC, real delivery errors, and explicit factual
# mismatches are deliberately NOT in the list.
RETIRED_V3_COPY_REASONS=frozenset({
    "asserted_unverified_customer_demand",
    "provider_hard_risk_flags",
    "provider_hard_risk_flags,asserted_unverified_customer_demand",
    "provider_hard_risk_flags,invalid_subject_length,invalid_body_length,copy_policy:首封正文需要明确澜晶公司身份,copy_policy:首封正文需要自然说明 China",
    "provider_hard_risk_flags,unapproved_focus_grade",
})
RETIRED_V3_RECOVERY_FIELD="unified_mail_gate_v3_retired_copy_recovery"


def reconcile_retired_v3_copy_failures(conn,*,limit=2,apply=False):
    """Bounded replay REQUEST through the ordinary autonomous intake worker.

    No Provider invocation here; never touch an existing email or authorize
    approval/sending. Preview uses the same current evidence and DNC proof.
    The normal orchestrator is the only caller allowed to set apply=True.
    """
    import provider_efficiency_guard as COPY_GUARD
    if not DB_ACCESS.table_exists(conn,"provider_copy_yield"):
        return {"eligible":0,"requeued":0,"reason":"no_copy_ledger"}
    sql="""SELECT t.customer_id,p.reason,p.guard_version
           FROM crm_intake_trial_jobs t JOIN customers c ON c.id=t.customer_id
           JOIN provider_copy_yield p ON p.customer_id=t.customer_id
           WHERE t.stage='needs_human' AND t.outbox_id IS NULL
             AND t.last_error LIKE 'copy_generation:provider_copy_rejected%'
             AND p.task_name='generate_initial_outreach_v1:central_copy_gate'
             AND p.last_outcome='provider_copy_rejected'
             AND p.guard_version<>?
             AND c.source_primary='Customer Intake'
             AND c.status='待背调' AND c.excluded=1
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_trial_jobs' AND l.entity_id=c.id
                  AND l.field=?)
           ORDER BY t.updated_at,t.customer_id LIMIT ?"""
    rows=conn.execute(sql,(COPY_GUARD.COPY_VERSION,INTAKE.HOLD,
                           RETIRED_V3_RECOVERY_FIELD,max(1,min(int(limit),4))*4)).fetchall()
    eligible=0;requeued=0
    for row in rows:
        if eligible>=max(1,min(int(limit),4)):
            break
        if str(row["reason"] or "") not in RETIRED_V3_COPY_REASONS:
            continue
        cid=row["customer_id"]
        customer=_entry(conn,cid)
        contact=_candidate(conn,customer) if customer else None
        if (not customer or not contact or contact.get("is_do_not_send")
            or contact.get("verify_result")!="通过"
            or contact.get("email_mx")!=1 or not contact.get("verified_at")):
            continue
        if (FIRST._has_touch(conn,cid) or FIRST._has_customer_inbound(conn,cid)
                or FIRST._active_draft(conn,cid) or FIRST._pending_whatsapp(conn,cid)):
            continue
        try:
            progress=PROGRESS.project(conn,cid)
            if not progress or not all(s.get("done") for s in progress["stages"][:3]):
                continue
            _,hist=FIRST._facts(conn,cid,contact["email"],require_link=False)
            if hist.get("history_lookup_unavailable") or _hard_errors(conn,customer,contact,hist):
                continue
        except Exception:
            continue
        eligible+=1
        if not apply:
            continue
        stamp=now_str()
        n=conn.execute("""UPDATE crm_intake_trial_jobs SET
            stage='pending',next_attempt_at=?,last_error=?,updated_at=?
            WHERE customer_id=? AND stage='needs_human' AND outbox_id IS NULL
              AND last_error LIKE 'copy_generation:provider_copy_rejected%'""",
            (stamp,'unified_mail_gate_v3_copy_policy_recovered',stamp,cid)).rowcount
        if n:
            SV.log_change(conn,'crm_intake_trial_jobs',cid,
                RETIRED_V3_RECOVERY_FIELD,row['reason'],'one_normal_worker_retry',
                reason=('仅恢复旧固定措辞/模型自评误拒；当前真实联系人、品类和'
                        '禁联重新通过后由正常AI工作队列生成待审稿；'
                        '旧Provider拒稿与次数不删除；不得人工批准、排程或发送'),
                actor='lanjing_intake_trial_worker')
            requeued+=1
    return {"eligible":eligible,"requeued":requeued,
            "limit":max(1,min(int(limit),4)),"no_send":True}


CARD_PHONE_PENDING_NOTE="intake_business_card_phone_only_no_email"


def _intake_card_phone_leads(conn,cid):
    """Named card with a printed phone but NO mailbox.

    Intake provenance is a submitted claim, not proof of a current employee,
    buyer role, WhatsApp registration, or contact consent. Never infer email
    from name or company domain; never trigger an outbound channel here.
    """
    out=[]
    for row in conn.execute(
        """SELECT id,notes FROM crm_customer_intake
           WHERE customer_id=? AND status='created_hold'
             AND source IN ('external_agent','manual_quick','manual',
                            'business_card','crm_api','card_import')
           ORDER BY created_at,id LIMIT 8""",(cid,)):
        raw=str(row["notes"] or "")[:24000]
        if not re.search(r"名片|business\s*card",raw,re.I):
            continue
        for line in raw.splitlines():
            if "候选联系人：" not in line:
                continue
            named=re.search(r"姓名[：:]\s*([^；;\n]{2,90})",line)
            phone=re.search(r"电话[：:]\s*([^；;\n]{7,36})",line)
            if not named or not phone or re.search(
                    r"邮箱[：:]\s*[^\s；;<>@]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                    line,re.I):
                continue
            name=named.group(1).strip()
            number=phone.group(1).strip()
            digits=re.sub(r"\D","",number)
            if (len(name)<3 or len(name)>90 or "@" in name
                    or not re.fullmatch(r"\+?[0-9 ()-]{7,36}",number)
                    or not 9<=len(digits)<=15):
                continue
            role=re.search(r"岗位[：:]\s*([^；;\n]{2,70})",line)
            if any(item["_digits"]==digits for item in out):
                continue
            out.append({
                "intake_id":row["id"],"name":name,
                "phone":number,"role":role.group(1).strip() if role else "",
                "_digits":digits,
                "source":CARD_SOURCE_PREFIX+row["id"],
            })
            if len(out)>=6:
                return out
    return out


def reconcile_card_phone_new_verified_company_evidence(conn,*,limit=25):
    """Wake a phone-only intake when fresh independent company + email evidence appears.

    The card phone itself NEVER permits sending, creating a draft or
    inferring an email. After actual official business research and a
    source-accepted company email candidate exist, return the account to the
    existing MX -> history -> product/copy -> human approval path.
    """
    rows=conn.execute(
        """SELECT t.customer_id
           FROM crm_intake_trial_jobs t JOIN customers c
             ON c.id=t.customer_id
           WHERE t.stage='card_phone_research_deferred'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
           ORDER BY t.updated_at,t.customer_id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),75)))
    ).fetchall()
    upgraded=[]
    for row in rows:
        cid=row["customer_id"]
        customer=_entry(conn,cid)
        if not customer or not customer.get("domain"):
            continue
        recipient=_candidate(conn,customer)
        if (not recipient or not recipient.get("email")
                or recipient.get("is_do_not_send")
                or recipient.get("verify_result") in
                    ("退信","无MX","语法非法","封禁")):
            continue
        progress=PROGRESS.project(conn,cid)
        if not progress or not all(
                s["done"] for s in progress["stages"][:3]):
            continue
        stamp=now_str()
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs
               SET stage='pending',last_error='card_phone_new_company_email_found',
                   next_attempt_at=?,updated_at=?
               WHERE customer_id=? AND stage='card_phone_research_deferred'
                 AND outbox_id IS NULL""",
            (stamp,stamp,cid)).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "card_phone_to_verified_company_email_recovery",
                "phone_only_no_verified_mailbox",
                "fresh_official_business_and_mailbox_evidence",
                reason="待审首封必须重新进入普通MX/历史禁联/采购适配/AI事实门禁；"
                       "独立官网与联系人来源已具备，不使用个人电话来猜邮箱，"
                       "不自动审批排程或发送",
                actor="lanjing_intake_trial_worker")
            upgraded.append(cid)
    return upgraded


def reconcile_card_phone_leads(conn,*,limit=20):
    """Preserve phone-only card leads without waiting for the official site.

    The trial gets a distinct research-deferred status, not an email-ready
    state. Existing official company search stays independently scheduled.
    The worker cannot synthesize an email or treat phone as WhatsApp consent.
    """
    rows=conn.execute(
        """SELECT t.customer_id,t.stage
           FROM crm_intake_trial_jobs t JOIN customers c
             ON c.id=t.customer_id
           WHERE t.outbox_id IS NULL
             AND t.stage IN ('pending','retry','needs_human',
                  'domain_research_pending','auto_deferred_no_domain',
                  'evidence_insufficient_no_domain')
             AND c.source_primary='Customer Intake'
             AND c.excluded=1 AND c.status='待背调'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND (t.stage!='needs_human'
                  OR t.last_error='company_category_not_established')
             AND EXISTS (
                 SELECT 1 FROM crm_customer_intake i
                 WHERE i.customer_id=c.id AND i.status='created_hold'
                   AND (i.notes LIKE '%名片%'
                        OR lower(i.notes) LIKE '%business card%'))
             AND NOT EXISTS(
                 SELECT 1 FROM email_outbox m
                 WHERE m.customer_id=c.id
                   AND (m.sent_at IS NOT NULL OR
                        m.smtp_message_id IS NOT NULL OR
                        m.status NOT IN ('cancelled','failed')))
           ORDER BY t.updated_at DESC,t.customer_id DESC LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),60)))
    ).fetchall()
    created=[]
    for raw in rows:
        cid=raw["customer_id"]
        customer=_entry(conn,cid)
        if not customer or HARD_STOP.search(str(customer.get("notes") or "")):
            continue
        leads=_intake_card_phone_leads(conn,cid)
        if not leads:
            continue
        all_contacts=[dict(x) for x in conn.execute(
            "SELECT * FROM contacts WHERE customer_id=?",(cid,))]
        # An existing company email has its own eligibility and research
        # path. Do not displace any pending or human-authored mail channel.
        if any(str(x.get("email") or "").strip() for x in all_contacts):
            continue
        for lead in leads:
            if any(re.sub(r"\D","",str(x.get("phone") or ""))==
                   lead["_digits"] for x in all_contacts):
                continue
            contact_id=IdGen(conn,"contacts","CON").next()
            conn.execute(
                """INSERT INTO contacts(
                    id,customer_id,name,role,phone,source,
                    verify_result,verify_note,is_do_not_send,notes)
                   VALUES(?,?,?,?,?,?,'待核验',?,0,?)""",
                (contact_id,cid,lead["name"],
                 (lead["role"]+" (card-claimed, unverified)")[:110],
                 lead["phone"],lead["source"],
                 CARD_PHONE_PENDING_NOTE,
                 "User/Agent-submitted business card; no printed email. "
                 "Phone, current employment, buying role, company industry "
                 "and opt-in to WhatsApp remain unverified. No outreach."))
            SV.log_change(
                conn,"contacts",contact_id,"source",None,lead["source"],
                reason="Preserved exact named phone-only original business-card "
                       "claim. No email inferred, no MX or role verification "
                       "implied, no WhatsApp or SMTP action authorized",
                actor="lanjing_intake_trial_worker")
            all_contacts.append({"id":contact_id,"phone":lead["phone"],
                                 "source":lead["source"]})
        preserved=any(
            x.get("source")==lead["source"] and
            re.sub(r"\D","",str(x.get("phone") or ""))==lead["_digits"]
            for x in all_contacts for lead in leads)
        if not preserved:
            continue
        due=conn.execute(
            "SELECT due_at FROM crm_intake_research_jobs "
            "WHERE customer_id=? ORDER BY created_at DESC LIMIT 1",
            (cid,)).fetchone()
        stamp=now_str()
        next_at=(due["due_at"] if due and due["due_at"] else stamp)
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs
               SET stage='card_phone_research_deferred',
                   last_error='card_phone_saved_email_and_fit_unverified',
                   next_attempt_at=?,updated_at=?
               WHERE customer_id=? AND stage=?
                 AND outbox_id IS NULL""",
            (next_at,stamp,cid,raw["stage"])).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "card_phone_independent_from_website",
                raw["stage"],"card_phone_research_deferred",
                reason="名片姓名/手机号独立建档；官网无法确认不丢失"
                       "已有联系方式。无邮箱与采购适配证据，保持非可发信；"
                       "公司官网复核仍按独立定期计划执行；不自动联系。",
                actor="lanjing_intake_trial_worker")
            created.append(cid)
    return {"phone_only_preserved":len(created),"customer_ids":created}


def reconcile_card_first_touch(conn,*,limit=16):
    """Start card-person MX/review independently from delayed website search."""
    rows=conn.execute(
        """SELECT t.customer_id,t.stage,t.last_error
           FROM crm_intake_trial_jobs t JOIN customers c
             ON c.id=t.customer_id
           WHERE t.outbox_id IS NULL
             AND t.stage IN (
                  'pending','needs_human','domain_research_pending',
                  'auto_deferred_no_domain','evidence_insufficient_no_domain',
                  'contact_research_pending','category_evidence_waiting',
                  'auto_deferred_no_contact','evidence_insufficient_no_contact')
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND (t.stage!='needs_human'
                  OR t.last_error='company_category_not_established')
             AND NOT EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=c.id
                 AND l.field='card_independent_website_recovery')
             AND EXISTS(
               SELECT 1 FROM crm_customer_intake i
               WHERE i.customer_id=c.id AND i.status='created_hold'
                 AND (i.notes LIKE '%名片%'
                      OR lower(i.notes) LIKE '%business card%'))
             AND NOT EXISTS(
               SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id
                 AND (m.sent_at IS NOT NULL OR m.smtp_message_id IS NOT NULL
                   OR m.status NOT IN ('cancelled','failed')))
           ORDER BY CASE WHEN EXISTS(
                 SELECT 1 FROM crm_customer_intake x
                 WHERE x.customer_id=c.id AND x.status='created_hold'
                   AND x.notes LIKE '%EXHIBITION-ARCHIVE-ID:%')
                 THEN -1 WHEN t.stage IN
                ('auto_deferred_no_domain','evidence_insufficient_no_domain')
                THEN 0 ELSE 1 END,
                t.updated_at DESC,t.customer_id DESC LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),40)))).fetchall()
    recovered=[]
    for raw in rows:
        cid=raw["customer_id"]
        customer=_entry(conn,cid)
        if not customer or HARD_STOP.search(str(customer.get("notes") or "")):
            continue
        leads=_intake_card_leads(conn,cid)
        if not leads:
            continue
        normalize_original_contacts(conn,cid)
        for lead in leads:
            already=conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=?",
                (cid,lead["email"])).fetchone()
            if already:
                # CRM intake may have already inserted this exact card hint
                # without its source. Upgrade provenance, never duplicate it.
                existing=dict(already)
                imported_hold=False
                if existing.get("is_do_not_send"):
                    # The old card importer wrote DNC=1 as a TECHNICAL
                    # unverified hold. Never clear a genuine opt-out: require
                    # its exact one-off importer audit and no later human edit.
                    imported_hold=bool(
                        str(existing.get("email_status") or "")=="unverified"
                        and conn.execute(
                            """SELECT 1 FROM change_log
                               WHERE entity='contacts' AND entity_id=?
                                 AND field='is_do_not_send'
                                 AND actor='web'
                               AND reason IN (?,?,?,?,?,?)
                               LIMIT 1""",(existing["id"],*CARD_IMPORT_AUDITS)
                        ).fetchone())
                if existing.get("is_do_not_send") and not card_import_hold_repair_plan(conn,existing)[0]:
                    continue
                if (str(existing.get("name") or "").strip().casefold()
                        !=lead["name"].casefold()
                        or str(existing.get("source") or "").strip()
                        or (existing.get("is_do_not_send") and not imported_hold)
                        or existing.get("verify_result") not in (None,"","待核验")
                        or "历史展会名片" not in str(existing.get("notes") or "")):
                    continue
                human_change=conn.execute(
                    """SELECT 1 FROM change_log WHERE entity='contacts'
                        AND entity_id=? AND field IN
                        ('email','name','source','is_do_not_send','verify_result')
                        AND actor NOT IN ('system','agent','lanjing_intake_trial_worker')
                        AND NOT (actor='web' AND reason IN (?,?,?,?,?,?))
                        LIMIT 1""",(existing["id"],*CARD_IMPORT_AUDITS)
                ).fetchone()
                if human_change:
                    continue
                changed=conn.execute(
                    """UPDATE contacts SET source=?,verify_result='待核验',
                       verify_note=?,is_do_not_send=0
                       WHERE id=? AND customer_id=?
                         AND is_do_not_send IN (0,1)
                         AND COALESCE(trim(source),'')=''
                         AND (verify_result IS NULL OR verify_result=''
                              OR verify_result='待核验')""",
                    (lead["source"],CARD_PENDING_NOTE,existing["id"],cid)
                ).rowcount
                if changed:
                    if imported_hold:
                        SV.log_change(conn,"contacts",existing["id"],
                            "is_do_not_send",1,0,
                            reason="仅纠正名片导入器误用 DNC 作为未核验技术暂挂；"
                                   "邮箱仍未验证，真实退订/退信硬门禁全部保留",
                            actor="lanjing_intake_trial_worker")
                    SV.log_change(conn,"contacts",existing["id"],"source",
                        None,lead["source"],
                        reason="补齐已导入名片原始线索的精确来源；邮箱仅待MX核验，"
                               "不证明本人任职、采购职责或同意联络",
                        actor="lanjing_intake_trial_worker")
                continue
            contact_id=IdGen(conn,"contacts","CON").next()
            conn.execute(
                """INSERT INTO contacts(
                   id,customer_id,name,role,email,phone,source,
                   verify_result,verify_note,is_do_not_send,notes)
                   VALUES(?,?,?,?,?,?,?,'待核验',?,0,?)""",
                (contact_id,cid,lead["name"],
                 (lead["role"]+" (card-claimed, unverified)")[:100],
                 lead["email"],lead["phone"] or None,lead["source"],
                 CARD_PENDING_NOTE,
                 "Business card as claimed in original customer intake; "
                 "mailbox ownership, employment and buyer role unverified."))
            SV.log_change(conn,"contacts",contact_id,"source",None,
                lead["source"],reason="Worker only structured an explicitly "
                "named emailed card lead; all technical/identity and "
                "approval checks remain",actor="lanjing_intake_trial_worker")
        if not any(_card_contact(conn,customer,dict(x)) for x in conn.execute(
                "SELECT * FROM contacts WHERE customer_id=?",(cid,))):
            continue
        updated=conn.execute(
            """UPDATE crm_intake_trial_jobs
               SET stage='card_first_touch_pending',next_attempt_at=?,
                   last_error='card_contact_independent_of_website',
                   updated_at=?
               WHERE customer_id=? AND stage=? AND outbox_id IS NULL""",
            (now_str(),now_str(),cid,raw["stage"])).rowcount
        if updated:
            SV.log_change(conn,"crm_intake_trial_jobs",cid,
                "card_independent_website_recovery",raw["stage"],
                "card_first_touch_pending",
                reason="官网继续查找但不阻止名片人选MX与待审批首封；"
                "不宣称个人邮箱归属/任职、采购型号和现在需求已核实",
                actor="lanjing_intake_trial_worker")
            recovered.append(cid)
    return {"requeued":len(recovered),"customer_ids":recovered}


def reconcile_card_person_for_existing_sales_review(conn,*,limit=6):
    """Repair old importer-only card holds without touching an existing EML.

    Only the original intake's exact named+email card claim can be normalized.
    This is *not* MX approval, identity verification, draft generation or a
    reason to discard a pending human review. After safe normalization the
    normal intake recipient verifier and redraft path can evaluate it.
    """
    import lanjing_contact_priority as PRIORITY
    rows=conn.execute("""SELECT m.id email_id,m.customer_id,m.contact_id,
                                m.to_addr,m.task_id
         FROM email_outbox m JOIN customers a ON a.id=m.customer_id
         JOIN crm_intake_trial_jobs t ON t.customer_id=m.customer_id
         WHERE a.source_primary='Customer Intake' AND a.excluded=0
           AND COALESCE(a.merged_into,'')=''
           AND t.stage='awaiting_approval' AND t.outbox_id=m.id
           AND m.status='awaiting_approval'
           AND m.approval_status='awaiting_approval'
           AND m.approved_at IS NULL AND m.sent_at IS NULL
           AND m.scheduled_at IS NULL AND m.smtp_message_id IS NULL
           AND m.email_mcp_msgid IS NULL
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
             WHERE e.customer_id=m.customer_id
               AND (e.sent_at IS NOT NULL OR e.smtp_message_id IS NOT NULL
                    OR e.status IN ('approved','scheduled','sending','dispatching')))
         ORDER BY m.updated_at,m.id LIMIT ?""",
         (max(1,min(int(limit)*10,100)),)).fetchall()
    normalized=[]
    for row in rows:
        cid=row["customer_id"]
        old=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                         (row["contact_id"],cid)).fetchone()
        if not old or _original_claim(conn,cid,dict(old)):
            continue
        normalize_original_contacts(conn,cid,normalized_ids=normalized)
        if len(normalized)>=limit:return {"normalized":len(normalized),"contact_ids":normalized}
        if PRIORITY.classification(dict(old)) not in ('general_inquiry','sales_department','other_department','uncategorized'):continue
        account=_entry(conn,cid,manually_authorized=True)
        if not account or HARD_STOP.search(str(account.get("notes") or "")):
            continue
        for lead in _intake_card_leads(conn,cid):
            existing=conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=?",
                (cid,lead["email"])).fetchone()
            if not existing:continue
            contact=dict(existing)
            if (str(contact.get("name") or "").strip().casefold()!=
                    lead["name"].casefold()
                or str(contact.get("source") or "").strip()
                or not contact.get("is_do_not_send")
                or str(contact.get("email_status") or "")!="unverified"
                or contact.get("verify_result") not in (None,"","待核验")
                or "历史展会名片" not in str(contact.get("notes") or "")):
                continue
            if _contact_has_operator_restriction(conn,contact,card_claim=True):
                continue
            if not card_import_hold_repair_plan(conn,contact)[0]:continue
            # Only the exact audited technical hold of the original importer
            # qualifies; no inference from generic is_do_not_send=1.
            hold=conn.execute("""SELECT 1 FROM change_log
                 WHERE entity='contacts' AND entity_id=?
                   AND field='is_do_not_send' AND actor='web'
                   AND reason IN (?,?,?,?,?,?) LIMIT 1""",
                 (contact["id"],*CARD_IMPORT_AUDITS)).fetchone()
            if not hold:
                continue
            if conn.execute("""SELECT 1 FROM events
                 WHERE lower(trim(COALESCE(bounce_addr,'')))=? LIMIT 1""",
                 (lead["email"],)).fetchone():
                continue
            stamp=now_str()
            changed=conn.execute("""UPDATE contacts
                SET source=?,verify_result='待核验',verify_note=?,
                    is_do_not_send=0,verified_at=NULL,email_mx=NULL
                WHERE id=? AND customer_id=? AND COALESCE(trim(source),'')=''
                  AND is_do_not_send=1 AND email_status='unverified'
                  AND COALESCE(verify_result,'') IN ('','待核验')""",
                (lead["source"],CARD_PENDING_NOTE,contact["id"],cid)).rowcount
            if changed:
                SV.log_change(conn,"contacts",contact["id"],"source",None,
                              lead["source"],actor="lanjing_intake_trial_worker",
                              reason="从原始名片精确恢复具名收件人来源，仅进入独立邮箱技术核验")
                SV.log_change(conn,"contacts",contact["id"],"is_do_not_send",
                              1,0,actor="lanjing_intake_trial_worker",
                              reason="只撤销有精确导入审计的名片未核验技术暂挂；不撤销真实禁联")
                normalized.append(contact["id"])
                if len(normalized)>=limit:
                    return {"normalized":len(normalized),"contact_ids":normalized}
    return {"normalized":len(normalized),"contact_ids":normalized}


def reconcile_card_review_policy_v2(conn,*,limit=60):
    """Resume real-card leads left in the old website/category waiting lane.

    Card identity and handwritten commercial context are supplied by the
    owner. The website is supplementary research, not a draft prerequisite.
    This transition never clears an opt-out, sends, or approves anything.
    """
    rows=conn.execute(
        """SELECT t.customer_id,t.stage FROM crm_intake_trial_jobs t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.outbox_id IS NULL
             AND t.stage IN ('category_evidence_waiting',
                             'contact_research_pending',
                             'auto_deferred_no_contact',
                             'evidence_insufficient_no_domain')
             AND c.source_primary='Customer Intake'
             AND c.status='待背调' AND c.excluded=1
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND EXISTS(SELECT 1 FROM crm_customer_intake i
                        WHERE i.customer_id=c.id AND i.status='created_hold'
                          AND i.notes LIKE '%EXHIBITION-ARCHIVE-ID:%')
             AND NOT EXISTS(SELECT 1 FROM change_log l
                            WHERE l.entity='crm_intake_trial_jobs'
                              AND l.entity_id=c.id
                              AND l.field='card_review_policy_v2_recovery')
             AND NOT EXISTS(SELECT 1 FROM email_outbox e
                            WHERE e.customer_id=c.id AND
                              (e.sent_at IS NOT NULL OR
                               e.smtp_message_id IS NOT NULL OR
                               e.status NOT IN ('cancelled','failed')))
           ORDER BY t.updated_at DESC,t.customer_id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),80)))).fetchall()
    resumed=[]
    for row in rows:
        cid=row["customer_id"]
        customer=_entry(conn,cid)
        if (not customer or COUNTRY.country_blocked(customer.get("country"))
                or HARD_STOP.search(str(customer.get("notes") or ""))):
            continue
        contact=_candidate(conn,customer)
        if not contact or not (
                _card_contact(conn,customer,contact)
                or _card_company_note_route(conn,customer,contact)):
            continue
        # A shared recipient may refer to a different legal company. Keep
        # actual company/recipient collisions in the normal review lane.
        if conn.execute(
            """SELECT 1 FROM contacts ct JOIN customers cu
                 ON cu.id=ct.customer_id
               WHERE ct.customer_id<>? AND lower(trim(ct.email))=lower(trim(?))
                 AND COALESCE(cu.merged_into,'')='' LIMIT 1""",
            (cid,contact["email"])).fetchone():
            continue
        if (contact.get("verify_result")=="通过"
                and (contact.get("email_mx")!=1 or not contact.get("verified_at"))):
            continue
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs SET
                 stage='card_first_touch_pending',next_attempt_at=?,
                 last_error='card_owner_evidence_review_policy_v2',
                 updated_at=?
               WHERE customer_id=? AND stage=? AND outbox_id IS NULL""",
            (now_str(),now_str(),cid,row["stage"])).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "card_review_policy_v2_recovery",row["stage"],
                "card_first_touch_pending",
                reason="展会名片/企业备注作为提交者提供的开发背景；"
                       "官网仅做现状辅助调查，联系人邮箱MX/历史禁联/去重仍检查；"
                       "仅生成待人工审批的AI开发信，绝不自动发送。",
                actor="lanjing_intake_trial_worker")
            resumed.append(cid)
    return {"requeued":len(resumed),"customer_ids":resumed}


# These are dedicated complaints, privacy, HR or legal handling channels,
# never a B2B purchase referral path even when their MX is reachable.
_NONCOMMERCIAL_CONTACT_LOCAL = re.compile(
    r"^(?:grievance(?:cell)?|complaints?|ombudsman|ethics|whistleblow(?:er|ing)?|"
    r"privacy|dpo|gdpr|legal|abuse|postmaster|noreply|no-reply|"
    r"recruit(?:ment|ing)?|careers?|jobs?|hr|humanresources)(?:[._-].*)?$",
    re.I,
)


def _contact_commercial_route_rank(c):
    """Buyer route > technical route > general-company inquiry.

    Only applicable AFTER first-party source, opt-out and bounced-address
    checks. A departmental 'purchase@' is NOT a named person.
    """
    import lanjing_contact_priority as PRIORITY
    kind=PRIORITY.classification(c)
    # A source-bound personal lead has already passed the existing
    # identity/route checks in _candidate. Preserve that priority even
    # when its precise role remains unknown. Anonymous unknown inboxes
    # never inherit this exception.
    if kind=="uncategorized" and c.get("_personal_priority"):
        kind="named_business"
    # Never promote a department's outbound product-sales inquiry inbox into
    # purchasing because its MX is good, or because it is the only official
    # mailbox in the company contact page.
    return {
        "named_procurement":0,"procurement_department":0,
        "named_management":1,
        "named_technical":2,"technical_department":2,
        "named_business":3,"general_inquiry":4,
        "other_department":5,"uncategorized":6,
        "sales_department":7,"unsuitable":9,
    }[kind]


def _candidate(conn,customer,*,repository=None):
    """P0: named same-company contact; P3: corporate inbox ONLY as fallback.

    Imported cards/agent leads are not treated as first-party employment proof.
    They receive source-preserving independent MX and history checks before
    *any* draft. Pending credible personal leads block premature info@ drafts.
    Invalid/bounced/explicitly suppressed people never block fallback.
    """
    import lanjing_parallel_named_contact_service as PERSON
    if repository is not None and repository.conn is not conn:raise ValueError("Intake candidate connection mismatch")
    evidence=repository.identity if repository else None
    results=[]
    company_domain=PROGRESS._host(customer.get("domain"))
    for row in (repository.candidate_contacts(customer["id"]) if repository else conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? AND email IS NOT NULL ORDER BY id",
        (customer["id"],))):
        c=dict(row)
        import quickemailverification_service as QEV
        if QEV.explicitly_invalid(conn,c.get("email"),repository=evidence):
            continue
        if (repository.mx_blocked(QEV.normalize(c.get("email"))) if repository else DB_ACCESS.table_exists(conn,"crm_qev_verifications") and conn.execute("SELECT 1 FROM crm_qev_verifications WHERE email=? AND status='mx_blocked'",(QEV.normalize(c.get("email")),)).fetchone()):
            continue
        import lanjing_contact_priority as PRIORITY
        if not PRIORITY.cold_referral_eligible(c):
            continue  # sales/export/Product Sales Inquiries are NOT buyer referrals
        import third_party_directory_policy as DIR_POLICY
        if DIR_POLICY.is_directory_or_placeholder_email(
                c.get("email"), company_domain=company_domain):
            continue
        if DIR_POLICY.is_noncommercial_or_malformed_email(c.get("email")):
            continue
        source=str(c.get("source") or "")
        official=source.startswith(CONTACT.SOURCE_PREFIX+":")
        official_url=(source[len(CONTACT.SOURCE_PREFIX)+1:] if official else "")
        employment_page=bool(re.search(
            r"(?:tuyen-dung|recruit|career|job|vacanc|viec-lam)",
            official_url,re.I))
        if employment_page:
            continue  # do not relabel an HR/recruiting site email as personal
        explicit_procurement_route=(_contact_commercial_route_rank(c)==0)
        official=(
            official
            and not DIR_POLICY.is_directory_or_platform_host(customer.get("domain"))
            and PROGRESS._same_official(official_url,customer.get("domain"))
            and (
                explicit_procurement_route
                or DIR_POLICY.email_domain_related_to_company(
                    c.get("email"), customer.get("domain"), customer.get("name"),
                    allow_free_webmail=False)
            )
        )
        same_company=(str(c.get("email") or "").strip().lower()
                      .rsplit("@",1)[-1]==company_domain)
        related_company=(
            same_company
            or DIR_POLICY.email_domain_related_to_company(
                c.get("email"), customer.get("domain"), customer.get("name"),
                allow_free_webmail=False)
        )
        card_claim=_card_contact(conn,customer,c,repository=evidence)
        original_claim=bool(_original_claim(conn,customer["id"],c,repository=repository) and str(c.get("source") or "").startswith((CARD_SOURCE_PREFIX,ORIGINAL_MATERIAL_PREFIX,"External Agent API:")))
        card_personal=(original_claim and PERSON._named(c))
        personal=(card_personal or (related_company and PERSON._named(c) and
                  (official or source.startswith(PERSON.PREFIX))))
        # Public association/import rosters can establish a departmental
        # purchasing ROUTE but not a person. Allow only same-company-domain
        # mailboxes after independent MX recheck; cross-domain associations
        # remain held pending stronger first-party company confirmation.
        supported_procurement_alias=bool(same_company)
        if (not supported_procurement_alias
                and source.startswith(
                    "External Agent API:public_procurement_research:")
                and "证据等级：已读取源页面" in str(c.get("notes") or "")
                and _contact_commercial_route_rank(c)==0):
            import lanjing_procurement_contact_research_service as BUYER
            mail_host=str(c.get("email") or "").rsplit("@",1)[-1].lower()
            supported_procurement_alias=(
                BUYER._first_party_published_related_domain(
                    conn,customer["id"],company_domain,mail_host,repository=repository))
        sourced_buyer_department=(
            supported_procurement_alias
            and source.startswith("External Agent API:public_procurement_research:")
            and _contact_commercial_route_rank(c)==0
            and not PERSON._named(c)
            and c.get("verify_result")=="通过"
            and c.get("email_mx")==1
            and bool(c.get("verified_at"))
            and not c.get("is_do_not_send"))
        # A printed company/department mailbox is also a direct card route;
        # it need not pass a second website-ownership/employee-role inquiry.
        if not (official or personal or sourced_buyer_department or original_claim):
            continue
        if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",
                            str(c.get("email") or "")):
            continue
        local=str(c.get("email") or "").split("@",1)[0].strip().lower()
        if _NONCOMMERCIAL_CONTACT_LOCAL.match(local):
            continue
        if HARD_STOP.search(str(c.get("notes") or "")):
            continue
        # A genuine operator contact restriction takes priority over ALL ranks.
        hold=str(c.get("verify_note") or "")
        pending_machine_hold=(
            hold in (CONTACT.PENDING_VERIFY_NOTE,
                     "external_agent_unverified_needs_research",
                     PERSON.CARDS.HOLD,CARD_PENDING_NOTE)
            and c.get("verify_result")=="待核验")
        if c.get("is_do_not_send") and not pending_machine_hold:
            continue
        if _contact_has_operator_restriction(conn,c,card_claim=original_claim,repository=repository):
            continue
        if c.get("verify_result") in ("退信","无MX","语法非法","封禁"):
            continue
        if str(c.get("email_status") or "").lower() in ("bounce","退信","封禁"):
            continue
        if (repository.bounced(c["email"]) if repository else conn.execute(
            "SELECT 1 FROM events WHERE lower(trim(COALESCE(bounce_addr,'')))=? "
            "LIMIT 1",(str(c["email"]).lower().strip(),)
        ).fetchone()):
            continue
        if not official and c.get("verify_result")!="通过" and not pending_machine_hold:
            continue
        c["_personal_priority"]=bool(personal)
        c["_card_first"]=bool(card_claim)
        c["_original_first"]=original_claim
        results.append(c)
    # A verified company inbox is not allowed to preempt a sourced named
    # contact while its independent technical check is still outstanding.
    # MX is NOT a ranking signal; genuine hard bounces/DNC are excluded above.
    # The original business card's named route takes precedence over newly
    # found company mailboxes of similar role; procurement roles still outrank
    # unrelated named business contacts outside the card context.
    # Named procurement > procurement dept > CEO/management > technical > named business
    # ALWAYS outrank generic/branch/uncategorized fallback mailboxes (even if a generic
    # inbox appeared on an original card or was MX-checked earlier).
    def _candidate_sort_key(c):
        rank = _contact_commercial_route_rank(c)
        is_generic_fallback = 1 if rank >= 4 else 0
        return (
            is_generic_fallback,
            rank,
            not c["_personal_priority"],
            0 if c["_original_first"] else 1,
            c["id"],
        )
    results.sort(key=_candidate_sort_key)
    return results[0] if results else None




def _hard_errors(conn,c,contact,history,*,ignore_active_email_id=None,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Intake hard limit connection mismatch")
    card_options={"repository":repository} if repository else {}
    blockers=[]
    if not c or c.get("source_primary")!="Customer Intake":
        return ["not_intake_company"]
    if COUNTRY.country_blocked(c.get("country")):
        blockers.append("country_suppressed")
    # An unknown location delays the sending slot; it need not prevent a
    # card-origin first-email DRAFT from reaching the owner's review queue.
    if not c.get("country") and not (
            contact and (_card_contact(conn,c,contact,**card_options)
                         or _card_company_note_route(conn,c,contact,**card_options))):
        blockers.append("country_missing")
    # Explicit customer opt-outs are hard stops, not transient worker errors.
    if HARD_STOP.search(str(c.get("notes") or "")):
        blockers.append("explicit_opt_out_in_notes")
    if not contact:
        blockers.append("official_company_contact_missing")
    else:
        import lanjing_contact_priority as PRIORITY
        if not PRIORITY.cold_referral_eligible(contact):
            blockers.append("recipient_business_purpose_ineligible")
        if (contact.get("verify_result")!="通过" or contact.get("email_mx")!=1
                or not contact.get("verified_at") or contact.get("is_do_not_send")):
            blockers.append("official_email_mx_not_verified")
    domain=PROGRESS._host(c.get("domain"))
    card_first=bool(contact and _card_contact(conn,c,contact,**card_options))
    import third_party_directory_policy as DIR_POLICY
    if (not domain or domain.endswith((".local",".invalid",".example",".test"))
            ) and not card_first:
        blockers.append("company_domain_invalid")
    if domain and not card_first and DIR_POLICY.is_directory_or_platform_host(domain):
        blockers.append("company_domain_third_party_directory_or_media")
    if contact:
        if DIR_POLICY.is_directory_or_placeholder_email(contact.get("email"), company_domain=domain):
            blockers.append("recipient_third_party_directory_or_placeholder")
        if DIR_POLICY.is_noncommercial_or_malformed_email(contact.get("email")):
            blockers.append("recipient_noncommercial_or_malformed")
        if (str(contact.get("source") or "").startswith(CONTACT.SOURCE_PREFIX+":")
                and not card_first
                and _contact_commercial_route_rank(contact)!=0
                and not DIR_POLICY.email_domain_related_to_company(
                    contact.get("email"), c.get("domain"), c.get("name"),
                    allow_free_webmail=False)):
            blockers.append("official_scraped_email_domain_unrelated")
    rows=repository.trial_duplicate(c) if repository else conn.execute(
        """SELECT id FROM customers WHERE id<>? AND COALESCE(merged_into,'')=''
           AND (lower(trim(coalesce(domain,'')))=lower(trim(?))
                OR (COALESCE(norm_name,'')<>'' AND norm_name=?))
           LIMIT 2""",
        (c["id"],c.get("domain"),c.get("norm_name") or "")
    ).fetchall()
    if rows:
        blockers.append("duplicate_company")
    if contact:
        another=repository.trial_shared_recipient(c["id"],contact["email"]) if repository else conn.execute(
            """SELECT 1 FROM contacts ct JOIN customers cu ON cu.id=ct.customer_id
               WHERE ct.customer_id<>? AND lower(trim(ct.email))=lower(trim(?))
                 AND COALESCE(cu.merged_into,'')='' LIMIT 1""",
            (c["id"],contact["email"])
        ).fetchone()
        if another:
            blockers.append("recipient_shared_with_another_company")
    if FIRST._has_touch(conn,c["id"],**card_options) or FIRST._has_customer_inbound(conn,c["id"],**({"repository":repository.qev_repo} if repository else {})):
        blockers.append("already_contacted_or_replied")
    active=repository.trial_active_draft(c["id"]) if repository else FIRST._active_draft(conn,c["id"])
    if ignore_active_email_id and active and active["id"]==ignore_active_email_id:
        other=repository.trial_other_draft(c["id"],ignore_active_email_id) if repository else conn.execute("""SELECT 1 FROM email_outbox
            WHERE customer_id=? AND id<>? AND status NOT IN
              ('sent','sent_archive_failed','cancelled')
              AND NOT (status='failed' AND smtp_status='preflight_refused'
                  AND delivery_status='blocked_before_smtp'
                  AND sent_at IS NULL AND smtp_message_id IS NULL)
            LIMIT 1""",(c["id"],ignore_active_email_id)).fetchone()
        if other:blockers.append("existing_active_message")
    elif active:
        blockers.append("existing_active_message")
    if (repository.trial_pending_whatsapp(c["id"]) if repository else FIRST._pending_whatsapp(conn,c["id"])):
        blockers.append("existing_active_message")
    # Simulate removing ONLY the new intake technical hold for policy checks;
    # never actually release it until the draft is successfully validated.
    candidate={**c,"excluded":0,"status":"待开发"}
    blockers.extend(FIRST._restriction_errors(
        candidate,history,(contact or {}).get("email") or ""))
    if contact:
        blockers.extend(FIRST._contact_errors(contact))
        from lanjing_historical_referral_intelligence import relationship_first_touch_block
        reason=relationship_first_touch_block(
            conn,candidate,history,contact["email"],**({"repository":repository.history_store()} if repository else {}))
        if reason:blockers.append(reason)
    return list(dict.fromkeys(blockers))


def _mark(conn,cid,stage,error="",contact_id=None,outbox_id=None,delay=RETRY_MINUTES,*,repository=None):
    next_time=(_time()+dt.timedelta(minutes=delay)).strftime("%Y-%m-%d %H:%M:%S")
    if repository is not None:return repository.mark_trial(cid,stage,str(error)[:420],contact_id,outbox_id,next_time,now_str())
    conn.execute(
        """UPDATE crm_intake_trial_jobs SET stage=?,last_error=?,
           contact_id=COALESCE(?,contact_id),outbox_id=COALESCE(?,outbox_id),
           next_attempt_at=?,updated_at=? WHERE customer_id=?""",
        (stage,str(error)[:420],contact_id,outbox_id,next_time,now_str(),cid))


def reconcile_missing_official_domain(conn, *, limit=60):
    """Missing first-party company identity is an autonomous research task.

    Only the exact temporary intake hold is eligible. Real hard holds and
    contacts are untouched; a domain appearing later restarts ordinary draft
    eligibility checks rather than approving outreach.
    """
    rows=conn.execute(
        """SELECT t.customer_id,t.stage,c.domain,c.notes,
                  j.status AS research_status,j.last_error AS research_error,
                  j.due_at
           FROM crm_intake_trial_jobs t
           JOIN customers c ON c.id=t.customer_id
           LEFT JOIN crm_intake_research_jobs j ON j.customer_id=c.id
           WHERE t.stage IN ('needs_human','domain_research_pending',
                             'auto_deferred_no_domain',
                             'evidence_insufficient_no_domain')
             AND t.last_error='company_category_not_established'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
           ORDER BY t.updated_at,t.customer_id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(limit,100)))
    ).fetchall()
    stats={"research_pending":0,"deferred":0,"reopened":0}
    for row in rows:
        cid=row["customer_id"]
        if HARD_STOP.search(str(row["notes"] or "")):
            continue
        if str(row["domain"] or "").strip():
            target="pending"
            new_error="official_domain_source_recovered"
        elif row["research_status"]=="evidence_exhausted" and (
                row["research_error"]=="official_company_domain_unverified"):
            target="evidence_insufficient_no_domain"
            new_error="company_category_not_established"
        elif row["research_status"]=="auto_deferred" and (
                row["research_error"]=="official_company_domain_unverified"):
            target="auto_deferred_no_domain"
            new_error="company_category_not_established"
        elif (row["research_status"] in ("pending","retry","running")
              or (row["research_status"]=="needs_human" and
                  row["research_error"]=="official_company_domain_unverified")):
            target="domain_research_pending"
            new_error="company_category_not_established"
        else:
            continue  # genuine identity/country/collision restriction
        # Existing, nonempty domains with an actual category-evidence failure
        # must not be requeued as though their site had just been recovered.
        if target=="pending" and row["stage"]=="needs_human":
            continue
        if target==row["stage"]:
            continue
        due=(str(row["due_at"] or "") if target=="auto_deferred_no_domain"
             else now_str())
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs SET stage=?,last_error=?,
               next_attempt_at=?,updated_at=?
               WHERE customer_id=? AND stage=?
                 AND last_error='company_category_not_established'
                 AND outbox_id IS NULL""",
            (target,new_error,due,now_str(),cid,row["stage"])
        ).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "autonomous_official_domain_dependency",
                row["stage"],target,
                reason=("无官网域名时CRM自主执行差异化搜索并定期复核；"
                        "发现官网后重走品类/邮箱/MX/禁联/审批，"
                        "不由用户手工研究或直接释放发件权限"),
                actor="lanjing_intake_trial_worker")
            stats[("reopened" if target=="pending" else
                   "deferred" if target=="auto_deferred_no_domain"
                   else "research_pending")]+=1
    return stats


def reconcile_autonomous_contact_gaps(conn, *, limit=60):
    """Keep an ordinary missing corporate email in the CRM-owned lane.

    No mailbox or personal identity is inferred, and no DNC/history/mail
    safety gate is weakened. Only a separately sourced same-domain eligible
    candidate can reopen the trial, through ordinary MX and approval checks.
    """
    rows=conn.execute(
        """SELECT customer_id,stage FROM crm_intake_trial_jobs
           WHERE stage IN ('needs_human','contact_research_pending',
                           'auto_deferred_no_contact',
                           'evidence_insufficient_no_contact')
             AND last_error='official_contact_missing_or_suppressed'
             AND outbox_id IS NULL
           ORDER BY updated_at,customer_id LIMIT ?""",(max(1,min(limit,100)),)
    ).fetchall()
    stats={"reopened":0,"research_pending":0,"auto_deferred":0}
    for row in rows:
        cid=row["customer_id"]
        customer=_entry(conn,cid)
        if not customer:
            continue
        # Imported third-party Agent candidates carry a *machine* research
        # hold, not a human opt-out. A separate independently sourced company
        # mailbox must remain eligible, subject to all actual DNC protections.
        hard_channel=conn.execute(
            """SELECT 1 FROM contacts ct WHERE ct.customer_id=?
               AND ct.email IS NOT NULL AND trim(ct.email)<>''
               AND (ct.verify_result IN ('退信','无MX','语法非法','封禁')
                     OR (ct.is_do_not_send=1 AND
                         COALESCE(ct.verify_note,'') NOT IN (?,
                             'external_agent_unverified_needs_research'))
                    OR EXISTS (
                        SELECT 1 FROM change_log l
                        WHERE l.entity='contacts' AND l.entity_id=ct.id
                          AND l.field='is_do_not_send'
                          AND l.actor NOT IN
                            ('lanjing_research_verifier','lanjing_contact_dnd_reclass_v1','system','agent')))
               LIMIT 1""",
            (cid,CONTACT.PENDING_VERIFY_NOTE)
        ).fetchone()
        if hard_channel or HARD_STOP.search(str(customer.get("notes") or "")):
            continue
        candidate=_candidate(conn,customer)
        if candidate:
            changed=conn.execute(
                """UPDATE crm_intake_trial_jobs SET stage='pending',
                   next_attempt_at=?,last_error='official_contact_source_recovered',
                   updated_at=?
                   WHERE customer_id=? AND stage=?
                     AND last_error='official_contact_missing_or_suppressed'
                     AND outbox_id IS NULL""",
                (now_str(),now_str(),cid,row["stage"])
            ).rowcount
            if changed:
                SV.log_change(
                    conn,"crm_intake_trial_jobs",cid,
                    "official_contact_source_recovery",
                    "no_eligible_official_email","candidate_requires_mx_and_hard_gates",
                    reason="官网取得可靠来源的企业邮箱线索；自动恢复首封草稿处理，"
                           "MX/退信/禁联/审批不受影响",
                    actor="lanjing_intake_trial_worker")
                stats["reopened"]+=1
            continue
        research=conn.execute(
            """SELECT status,attempts FROM crm_intake_research_jobs
               WHERE customer_id=? ORDER BY created_at DESC LIMIT 1""",
            (cid,)
        ).fetchone()
        # Failures can become visible via scheduled recrawl. Only documented
        # hard blocks (opt-out/country/duplicate) require an actual owner.
        if research and research["status"]=="needs_human" and int(research["attempts"] or 0)<3:
            continue  # terminal identity/country issue; not a contact-research gap
        searching=not research or research["status"] in (
            "pending","retry","running") or int(research["attempts"] or 0)<3
        evidence_exhausted=bool(
            research and research["status"]=="done" and
            conn.execute(
                """SELECT COUNT(*) FROM change_log l
                   JOIN crm_intake_research_jobs j ON j.id=l.entity_id
                   WHERE j.customer_id=? AND l.entity='crm_intake_research_jobs'
                     AND l.field='periodic_official_contact_refresh'""",
                (cid,)
            ).fetchone()[0]>=2)
        target=("contact_research_pending" if searching
                else "evidence_insufficient_no_contact" if evidence_exhausted
                else "auto_deferred_no_contact")
        if target==row["stage"]:
            continue
        next_time=(_time()+dt.timedelta(
            hours=CONTACT_REFRESH_HOURS if target=="auto_deferred_no_contact" else 0)
        ).strftime("%Y-%m-%d %H:%M:%S")
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs SET stage=?,next_attempt_at=?,
               updated_at=? WHERE customer_id=? AND stage=?
               AND last_error='official_contact_missing_or_suppressed'
               AND outbox_id IS NULL""",
            (target,next_time,now_str(),cid,row["stage"])
        ).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,"automated_contact_gap",
                row["stage"],target,
                reason=("官网公开邮箱暂未核验成功，系统自动研究/定期复核；"
                        "不要求人工找联系人，也不准越过 MX、禁联或发信审批"),
                actor="lanjing_intake_trial_worker")
            stats["research_pending" if searching else "auto_deferred"]+=1
    return stats


def _official_research_excerpt(profile_text,domain,*,max_chars=1400):
    """Pass website evidence to the model, not obsolete CRM workflow notes.

    The older profile includes '待背调、已排除、不得发信' written BEFORE the
    customer was explicitly released. These are dated operational notes,
    not facts about the customer and not current sending restrictions.
    """
    excerpts=[]
    for line in str(profile_text or "").splitlines():
        line=line.strip()
        match=re.match(r"^-\s+(https?://\S+?)\s*[：:]\s*(.+)$",line)
        if not match or not PROGRESS._same_official(match.group(1),domain):
            continue
        source,text=match.groups()
        excerpts.append(source+"： "+text[:650])
        if len("\n".join(excerpts))>=max_chars:
            break
    return "\n".join(excerpts)[:max_chars]


def reconcile_stale_profile_copy_rejections(conn):
    """One CRM-owned retry when the AI mistook dated internal status for law.

    No real opt-out, verified restriction or hard gate is relaxed.
    """
    rows=conn.execute(
        """SELECT t.* FROM crm_intake_trial_jobs t
           WHERE t.stage='needs_human' AND t.outbox_id IS NULL
             AND t.last_error LIKE 'copy_generation:provider_copy_rejected:%'
             AND t.last_error LIKE '%待背调%'
             AND NOT EXISTS (
               SELECT 1 FROM change_log log
               WHERE log.entity='crm_intake_trial_jobs'
                 AND log.entity_id=t.customer_id
                 AND log.field='current_evidence_copy_revision')
           ORDER BY t.updated_at,t.customer_id LIMIT 4"""
    ).fetchall()
    if not rows or not AIP.provider_status().get("callable"):
        return {"requeued":0}
    for row in rows:
        cid=row["customer_id"]
        c=_entry(conn,cid,manually_authorized=True)
        if not c:
            continue
        contact=_candidate(conn,c)
        if not contact:
            continue
        try:
            _,history=FIRST._facts(conn,cid,contact["email"],require_link=False)
            if _hard_errors(conn,c,contact,history):
                continue
        except Exception:
            continue
        current=conn.execute(
            "SELECT stage,last_error,outbox_id FROM crm_intake_trial_jobs WHERE customer_id=?",
            (cid,)).fetchone()
        if not current or current["stage"]!="needs_human" or current["outbox_id"]:
            continue
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs SET
                stage='manual_first_touch_authorized',
                next_attempt_at=?,last_error='',updated_at=?
               WHERE customer_id=? AND stage='needs_human'
                 AND outbox_id IS NULL
                 AND last_error LIKE 'copy_generation:provider_copy_rejected:%'
                 AND last_error LIKE '%待背调%'""",
            (now_str(),now_str(),cid),
        ).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,"current_evidence_copy_revision",
                "stale_research_workflow_text",CURRENT_EVIDENCE_RECOVERY_VERSION,
                reason=("纠正旧官网研究报告中过期的内部禁发状态；重新按正式CRM当前状态核验后"
                        "由CRM Worker再生成一次首封待审核邮件。真实退订和发信门禁不变"),
                actor="lanjing_intake_current_evidence_worker",
            )
            conn.commit()
            return {"requeued":1,"customer_id":cid}
    return {"requeued":0}

# Autonomous recovery is bounded independently of copy-quality retries.
# Existing valid output must be reused; exactly one extra (possibly billed)
# attempt is permitted per exact prompt fingerprint.
MAX_AUTOMATIC_ORPHAN_RECOVERIES_PER_DAY=3
ORPHAN_RECOVERY_ACTOR="lanjing_intake_orphan_receipt_worker"


def reconcile_provider_receipts(conn):
    """Requeue orphaned intake requests *inside normal CRM background cycles*.

    This routine never invokes AI or sends a message. It only releases an
    eligible, approved-intake job for the standard, budgeted draft worker.
    """
    import provider_result_receipt as RECEIPTS
    if not AIP.provider_status().get("callable"):
        return {"requeued":0,"reason":"provider_not_callable"}
    day=_time().strftime("%Y-%m-%d")
    used=conn.execute(
        """SELECT COUNT(*) FROM change_log
           WHERE entity='crm_intake_trial_jobs'
             AND field='provider_receipt_auto_recovery'
             AND actor=? AND substr(changed_at,1,10)=?""",
        (ORPHAN_RECOVERY_ACTOR,day),
    ).fetchone()[0]
    if used>=MAX_AUTOMATIC_ORPHAN_RECOVERIES_PER_DAY:
        return {"requeued":0,"reason":"daily_recovery_budget_exhausted"}
    rows=conn.execute(
        """SELECT t.* FROM crm_intake_trial_jobs t
           WHERE t.stage='needs_human'
             AND t.last_error LIKE 'provider_receipt_unsettled:%'
             AND t.outbox_id IS NULL
           ORDER BY t.updated_at,t.customer_id LIMIT 8"""
    ).fetchall()
    root=AIP.RUNTIME_SETTINGS_PATH.parent/"provider_receipts"
    for raw in rows:
        trial=dict(raw);cid=trial["customer_id"]
        c=_entry(conn,cid,manually_authorized=True)
        if not c:
            continue
        contact=_candidate(conn,c)
        if not contact:
            continue
        # The same official contact, restriction and duplicate checks remain
        # mandatory. Recovering a receipt never overrides a true hard stop.
        try:
            _,history=FIRST._facts(conn,cid,contact["email"],require_link=False)
            if _hard_errors(conn,c,contact,history):
                continue
        except Exception:
            continue
        receipt=PROGRESS.provider_receipt_recovery(conn,cid,trial)
        receipt_id=receipt.get("receipt_id")
        if not receipt.get("available") or not receipt_id:
            continue
        recovered=bool(receipt.get("can_recover_output"))
        orphaned=bool(receipt.get("can_confirm"))
        if not recovered and not orphaned:
            continue
        archived=None
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Do not requeue based on stale state from before another worker.
            current=conn.execute(
                "SELECT stage,last_error,outbox_id FROM crm_intake_trial_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            if not current or current["stage"]!="needs_human" or current["outbox_id"] or \
                    not str(current["last_error"] or "").startswith("provider_receipt_unsettled:"):
                conn.rollback()
                continue
            if orphaned:
                source,dest=RECEIPTS.archive_for_confirmed_retry(
                    root,receipt_id,recovery_actor=ORPHAN_RECOVERY_ACTOR)
                archived=(source,dest)
            else:
                # Stable result exists: leave original files intact; reserve()
                # will validate and recover them when the worker resumes.
                source=dest=None
            stamp=now_str()
            changed=conn.execute(
                """UPDATE crm_intake_trial_jobs
                   SET stage='manual_first_touch_authorized',
                       next_attempt_at=?,last_error='',updated_at=?
                   WHERE customer_id=? AND stage='needs_human'
                     AND outbox_id IS NULL
                     AND last_error LIKE 'provider_receipt_unsettled:%'""",
                (stamp,stamp,cid),
            ).rowcount
            if changed!=1:
                raise ValueError("intake job changed during receipt recovery")
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,"provider_receipt_auto_recovery",
                "orphaned" if orphaned else "stable_cli_output","requeued",
                reason=("CRM自主恢复旧Provider回执 "+receipt_id+
                        ("；最多补试一次且受当日预算限制；原回执已完整归档"
                         if orphaned else "；已有完整输出，复用而不重新计费")+
                        "；仅恢复首封草稿准备，不批准或发送"),
                actor=ORPHAN_RECOVERY_ACTOR,
            )
            conn.commit()
            return {"requeued":1,"customer_id":cid,
                    "source":"bounded_orphan_retry" if orphaned else "existing_output"}
        except (RECEIPTS.OutcomeUncertain,ValueError, OSError):
            conn.rollback()
            if archived:
                source,dest=archived
                try:dest.rename(source)
                except OSError:pass
            continue
        except Exception:
            conn.rollback()
            if archived:
                source,dest=archived
                try:dest.rename(source)
                except OSError:pass
            raise
    return {"requeued":0}


def reconcile_technical_hold_copy_rejections(conn):
    """One bounded retry for model confusion about new-intake technical hold.

    A hard CRM suppression has NOT changed. Every recovered customer must
    pass current contact, historical, DNC and outreach checks again.
    The old copy rejection/cost audit remains untouched.
    """
    candidates=conn.execute(
        """SELECT customer_id FROM crm_intake_trial_jobs
           WHERE stage='needs_human' AND outbox_id IS NULL
             AND last_error LIKE 'copy_generation:provider_copy_rejected:%'
             AND last_error LIKE '%current_crm_workflow.customer_excluded%'
             AND NOT EXISTS (
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=crm_intake_trial_jobs.customer_id
                 AND l.field='intake_technical_hold_copy_revision')
           ORDER BY updated_at,customer_id LIMIT 10"""
    ).fetchall()
    recovered=[]
    for row in candidates:
        cid=row["customer_id"]
        c=_entry(conn,cid)
        if not c:
            continue
        progress=PROGRESS.project(conn,cid)
        if not progress or not all(
                stage["done"] for stage in progress["stages"][:3]):
            continue
        contact=_candidate(conn,c)
        if not contact:
            continue
        try:
            _,history=FIRST._facts(conn,cid,contact["email"],require_link=False)
            if _hard_errors(conn,c,contact,history):
                continue
        except Exception:
            continue
        updated=conn.execute(
            """UPDATE crm_intake_trial_jobs
               SET stage='pending',next_attempt_at=?,
                   last_error='technical_hold_copy_context_corrected',
                   updated_at=?
               WHERE customer_id=? AND stage='needs_human'
                 AND last_error LIKE '%current_crm_workflow.customer_excluded%'""",
            (now_str(),now_str(),cid)).rowcount
        if not updated:
            continue
        SV.log_change(
            conn,"crm_intake_trial_jobs",cid,
            "intake_technical_hold_copy_revision",
            "v3_raw_customer_excluded","v4_explicit_temporary_technical_hold",
            reason=("修正 AI 将新录入技术禁发误读为真实客户退订；恢复一次文案准备，"
                    "收件人、历史禁联、发信身份和人工审批门禁不变"),
            actor="lanjing_intake_copy_policy_worker",
        )
        recovered.append(cid)
    return {"requeued":len(recovered),"customer_ids":recovered}


def reconcile_sender_identity_false_rejections(conn, *, limit=6):
    """Reopen only Alex-owned first-touch falsely rejected for naming Alex.

    This is a policy bug, not an opt-out or missing sender credential. Keep
    all prior provider receipts, failed attempt counts and independent gates;
    an upgraded sender-aware prompt must generate a NEW copy proposal.
    """
    rows=conn.execute(
        """SELECT t.customer_id FROM crm_intake_trial_jobs t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.stage='needs_human' AND t.outbox_id IS NULL
             AND t.last_error=
                'copy_generation:provider_copy_rejected:wrong_employee_sender_in_ai_body'
             AND c.owner_user_id='usr_alex'
             AND c.source_primary='Customer Intake'
             AND c.excluded=1 AND c.status='待背调'
             AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=t.customer_id
                   AND l.field='alex_sender_copy_false_rejection_recovery')
           ORDER BY t.updated_at,t.customer_id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),12)))
    ).fetchall()
    recovered=[]
    for row in rows:
        cid=row["customer_id"]
        customer=_entry(conn,cid)
        if not customer:
            continue
        contact=_candidate(conn,customer)
        if not contact:
            continue
        try:
            import multi_sales_email_policy as SENDER
            identity=SENDER.ai_sender_context(conn,cid)
            if identity and (
                identity["user_id"]!="usr_alex"
                or str(identity["sender_email"]).lower()!="alex@lanjingchemical.com"
            ):
                continue
            _,history=FIRST._facts(conn,cid,contact["email"],require_link=False)
            if _hard_errors(conn,customer,contact,history):
                continue
        except Exception:
            continue
        current=conn.execute(
            "SELECT stage,last_error,outbox_id FROM crm_intake_trial_jobs "
            "WHERE customer_id=?",(cid,)
        ).fetchone()
        if (not current or current["stage"]!="needs_human"
                or current["outbox_id"]
                or current["last_error"]!=
                    "copy_generation:provider_copy_rejected:"
                    "wrong_employee_sender_in_ai_body"):
            continue
        stamp=now_str()
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs SET
                   stage='pending',next_attempt_at=?,
                   last_error='sender_aware_copy_policy_recovered',
                   updated_at=?
               WHERE customer_id=? AND stage='needs_human'
                 AND outbox_id IS NULL
                 AND last_error=
                  'copy_generation:provider_copy_rejected:wrong_employee_sender_in_ai_body'""",
            (stamp,stamp,cid)
        ).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "alex_sender_copy_false_rejection_recovery",
                "old_blanket_alex_name_rejection",
                "new_verified_sender_aware_copy_generation",
                reason="旧AI提示和正文校验无条件禁用Alex姓名，误拒了Alex本人"
                       "负责的首封；只恢复一次新的AI草稿准备。原3次失败"
                       "与审计保留，必须重新通过联系人/MX/禁联/身份/人工审批",
                actor="lanjing_intake_trial_worker"
            )
            recovered.append(cid)
    return {"requeued":len(recovered),"customer_ids":recovered}


REPLACEMENT_HOLD_REASON="Original recipient priority: replacement verification in progress"


def _lock_original_review(conn,cid,old_id):
    """Persist the hold in the same transaction as the replacement claim."""
    old=_old_general_review_still_untouched(conn,cid,old_id)
    if not old:return False
    if old.get("review_held_at"):return True # preserve another existing hold
    stamp=now_str()
    changed=conn.execute("""UPDATE email_outbox SET review_held_at=?,updated_at=?
        WHERE id=? AND customer_id=? AND status='awaiting_approval'
          AND approval_status='awaiting_approval' AND approved_at IS NULL
          AND scheduled_at IS NULL AND sent_at IS NULL AND smtp_message_id IS NULL
          AND email_mcp_msgid IS NULL AND review_held_at IS NULL""",
        (stamp,stamp,old_id,cid)).rowcount
    if changed:
        SV.log_change(conn,"email_outbox",old_id,"review_held_at",None,stamp,
            actor="lanjing_intake_trial_worker",reason=REPLACEMENT_HOLD_REASON)
    return bool(changed)


def _retry_original_review(conn,cid,old_id,reason,contact_id=None):
    if _lock_original_review(conn,cid,old_id):
        _mark(conn,cid,"named_priority_redraft",reason,contact_id,delay=15)
        return True
    _mark(conn,cid,"needs_human","old_review_changed_during_replacement")
    return False


def _old_general_review_still_untouched(conn,cid,old_id):
    """Repeated at claim and inside BEGIN IMMEDIATE before any cancellation."""
    if not old_id:
        return None
    row=conn.execute(
        """SELECT * FROM email_outbox
           WHERE id=? AND customer_id=?
             AND status='awaiting_approval'
             AND approval_status='awaiting_approval'
             AND approved_at IS NULL AND sent_at IS NULL
             AND smtp_message_id IS NULL AND scheduled_at IS NULL
             AND email_mcp_msgid IS NULL AND approved_content_hash IS NULL
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='email_outbox' AND l.entity_id=email_outbox.id
                   AND l.actor NOT IN
                    ('lanjing_intake_trial_worker','system','agent')
                   AND NOT (l.actor='lanjing_generic_review_worker'
                            AND l.field='review_held_at'))
           LIMIT 1""",(old_id,cid)).fetchone()
    if not row:
        return None
    import lanjing_parallel_named_contact_service as PERSON
    mail=dict(row)
    import lanjing_contact_priority as PRIORITY
    existing=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                          (mail.get("contact_id"),cid)).fetchone()
    sales_purpose=bool(existing and PRIORITY.classification(dict(existing)) in (
        "general_inquiry","sales_department","other_department"))
    original=any(_original_claim(conn,cid,dict(x)) and PRIORITY.cold_referral_eligible(dict(x))
        and not x['is_do_not_send'] and x['verify_result'] not in ('退信','无MX','语法非法','封禁')
        for x in conn.execute("SELECT * FROM contacts WHERE customer_id=? AND id<>?",(cid,mail.get('contact_id') or '')))
    return mail if (sales_purpose or
        str(mail.get("to_addr") or "").partition("@")[0].lower() in PERSON.GENERAL
        or (original and existing and not _original_claim(conn,cid,dict(existing)))) else None


def _restore_general_review(conn,cid,old_id,reason):
    """Keep original review and any hold; no automatic fallback send authority."""
    if _old_general_review_still_untouched(conn,cid,old_id):
        _mark(conn,cid,"awaiting_approval",
              "personal_priority_rewrite_not_ready:"+str(reason)[:90])
        return True
    _mark(conn,cid,"needs_human","old_general_review_changed_during_rewrite")
    return False


def reconcile_named_referral_false_rejections(conn, *, limit=3):
    """One-time autonomous retry for the retired referral-only copy veto.

    Revives a named-person rewrite of an UNAPPROVED generic review only
    when the persisted copy rejection is the sole legacy mandatory referral
    veto. The original review is untouched unless the CRM worker builds and
    checks the replacement atomically. No cache clearing, DNC override, send.
    """
    # Old and isolated bootstrap databases may not have the optional shared
    # Provider efficiency cache. Never fail the entire intake worker for it.
    if not DB_ACCESS.table_exists(conn,"provider_copy_yield"):
        return {"requeued":0,"reason":"provider_cache_table_absent"}
    rows=conn.execute(
        """SELECT t.customer_id,t.outbox_id
           FROM crm_intake_trial_jobs t
           JOIN provider_copy_yield p ON p.customer_id=t.customer_id
           WHERE t.stage='awaiting_approval'
             AND t.outbox_id IS NOT NULL
             AND t.last_error=
               'personal_priority_rewrite_not_ready:provider_copy_unavailable'
             AND p.task_name='generate_initial_outreach_v1:central_copy_gate'
             AND p.last_outcome='provider_copy_rejected'
             AND p.reason='sales_or_gateway_missing_procurement_referral'
             AND EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=t.customer_id
                 AND l.field='named_person_first_priority_recovery')
             AND NOT EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_trial_jobs'
                 AND l.entity_id=t.customer_id
                 AND l.field='named_person_referral_copy_policy_v1_recovery')
           ORDER BY t.updated_at,t.customer_id LIMIT ?""",
        (max(1,min(int(limit),10)),)
    ).fetchall()
    recovered=[]
    for raw in rows:
        cid,old_id=raw["customer_id"],raw["outbox_id"]
        if not _old_general_review_still_untouched(conn,cid,old_id):
            continue
        c=_entry(conn,cid,manually_authorized=True)
        if not c or HARD_STOP.search(str(c.get("notes") or "")):
            continue
        person=_candidate(conn,c)
        if (not person or not person.get("_personal_priority")
                or person.get("verify_result")!="通过"
                or person.get("email_mx")!=1
                or not person.get("verified_at")
                or person.get("is_do_not_send")):
            continue
        try:
            _,hist=FIRST._facts(conn,cid,person["email"],require_link=False)
            if _hard_errors(
                conn,c,person,hist,ignore_active_email_id=old_id):
                continue
        except Exception:
            continue
        if not _lock_original_review(conn,cid,old_id):continue
        now=now_str()
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs
               SET stage='named_priority_redraft',
                   last_error='referral_only_false_rejection_policy_recovered',
                   next_attempt_at=?,updated_at=?
               WHERE customer_id=? AND outbox_id=?
                 AND stage='awaiting_approval'
                 AND last_error=
                   'personal_priority_rewrite_not_ready:provider_copy_unavailable'""",
            (now,now,cid,old_id)
        ).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "named_person_referral_copy_policy_v1_recovery",
                old_id,"retry_named_first_touch_after_purpose_first_policy",
                reason="具名个人开发信曾仅因缺少采购转介套话被误拒；"
                       "新的文案版本取消此软性硬拦截；恢复一次全门禁验证，"
                       "原已生成的通用邮箱未审批草稿暂留，不批准或发送",
                actor="lanjing_intake_trial_worker")
            recovered.append(cid)
    return {"requeued":len(recovered),"customer_ids":recovered}


def reconcile_named_priority_existing_reviews(conn, *, limit=3):
    """Prepare replacement of untouched general draft after named MX proof."""
    import lanjing_parallel_named_contact_service as PERSON
    rows=conn.execute(
        """SELECT t.customer_id,t.outbox_id FROM crm_intake_trial_jobs t
           JOIN email_outbox m ON m.id=t.outbox_id
           JOIN customers c ON c.id=t.customer_id
           WHERE t.stage='awaiting_approval'
             AND c.source_primary='Customer Intake'
             AND c.status='待开发' AND c.excluded=0
             AND COALESCE(c.merged_into,'')=''
             AND m.status='awaiting_approval'
             AND m.approval_status='awaiting_approval'
             AND m.approved_at IS NULL AND m.sent_at IS NULL
             AND m.smtp_message_id IS NULL
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='email_outbox' AND l.entity_id=m.id
                   AND l.actor NOT IN
                       ('lanjing_intake_trial_worker','system','agent')
                   AND NOT (l.actor='lanjing_generic_review_worker'
                            AND l.field='review_held_at'))
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=t.customer_id
                   AND l.field='named_person_first_priority_recovery')
           ORDER BY t.updated_at,t.customer_id""").fetchall()
    recovered=[]
    for row in rows:
        cid=row["customer_id"]
        mail=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                               (row["outbox_id"],)).fetchone())
        import lanjing_contact_priority as PRIORITY
        prior_contact=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (mail.get("contact_id"),cid)).fetchone()
        old_purpose=(PRIORITY.classification(dict(prior_contact))
                     if prior_contact else None)
        # An official product SALES desk can have an arbitrary local-part
        # (e.g. poinquiry), so the generic local-part list alone was not
        # sufficient to recognize a lower-priority unsent review.
        if not _old_general_review_still_untouched(conn,cid,mail["id"]):continue
        account=_entry(conn,cid,manually_authorized=True)
        if not account or HARD_STOP.search(str(account.get("notes") or "")):
            continue
        normalize_original_contacts(conn,cid)
        named=_candidate(conn,account)
        named_verified=bool(
            named and named.get("verify_result")=="通过"
            and named.get("email_mx")==1 and named.get("verified_at")
            and not named.get("is_do_not_send"))
        card_pending=bool(
            named and named.get("_original_first")
            and named.get("verify_result")=="待核验"
            and named.get("verify_note")==CARD_PENDING_NOTE
            and not named.get("is_do_not_send"))
        if (not named or not named.get("_personal_priority")
                or not (named_verified or card_pending)):
            continue
        try:
            _,hist=FIRST._facts(conn,cid,named["email"],require_link=False)
            blockers=_hard_errors(conn,account,named,hist,
                                  ignore_active_email_id=mail["id"])
            if card_pending:
                # These two markers refer ONLY to the unfinished MX check.
                # Permit the normal named-redraft worker to perform that
                # check first. Before creating a new draft, the worker runs
                # ALL hard gates again with a fresh verified recipient.
                blockers=[b for b in blockers if b not in (
                    "official_email_mx_not_verified",
                    "联系人尚未完成澜晶邮箱核验")]
            if blockers:
                continue
        except Exception:
            continue
        if not _lock_original_review(conn,cid,mail["id"]):continue
        stamp=now_str()
        recovery_state=("card_person_pending_mx_verification" if card_pending
                        else "verified_person_preferred_over_general")
        changed=conn.execute(
            """UPDATE crm_intake_trial_jobs
               SET stage='named_priority_redraft',next_attempt_at=?,
                   last_error=?,updated_at=?
               WHERE customer_id=? AND stage='awaiting_approval'
                 AND outbox_id=?""",(stamp,recovery_state,stamp,cid,mail["id"])).rowcount
        if changed:
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "named_person_first_priority_recovery",mail["id"],
                "new_personal_review_pending",
                reason=(("原名片具名联系人来源已恢复，邮箱尚未完成MX技术核验；"
                         if card_pending else
                         "原通用邮箱草稿尚未批准，已取得独立MX通过的具名邮箱；")
                       +"只有新草稿通过所有独立检查，才原子撤销旧稿；仍需人工审批"),
                actor="lanjing_intake_trial_worker")
            recovered.append(cid)
            if len(recovered)>=max(1,min(int(limit),10)):break
    return {"requeued":len(recovered),"customer_ids":recovered}


def _prepare_trial_jobs(conn,*,repository=None):
    if repository is not None:return repository.prepare_trial_jobs(now_str(),INTAKE.HOLD,"policy_revision:"+COPY_RECOVERY_VERSION)
    # Reconcile even pre-existing intake customers.
    conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""INSERT OR IGNORE INTO crm_intake_trial_jobs
               (customer_id,stage,next_attempt_at,updated_at)
               SELECT i.customer_id,'pending',?,?
               FROM crm_customer_intake i JOIN customers c
                 ON c.id=i.customer_id
               WHERE i.status='created_hold' AND c.excluded=1
                 AND c.status='待背调' AND c.exclude_reason=?
                 AND c.source_primary='Customer Intake'""",
            pg="""INSERT INTO crm_intake_trial_jobs
               (customer_id,stage,next_attempt_at,updated_at)
               SELECT i.customer_id,'pending',%s,%s
               FROM crm_customer_intake i JOIN customers c
                 ON c.id=i.customer_id
               WHERE i.status='created_hold' AND c.excluded=1
                 AND c.status='待背调' AND c.exclude_reason=%s
                 AND c.source_primary='Customer Intake'
               ON CONFLICT (customer_id) DO NOTHING""",
        ),
        (now_str(),now_str(),INTAKE.HOLD))
    # One controlled policy transition: rejected old generic prompt
    # => materially different official-gateway inquiry prompt. Do NOT
    # delete the shared rejection cache or reset attempt counters.
    conn.execute(
        """UPDATE crm_intake_trial_jobs SET stage='pending',
           next_attempt_at=?,last_error=?,updated_at=?
           WHERE stage='needs_human' AND attempts<3 AND
             last_error IN ('copy_generation:provider_copy_rejected',
                            'copy_generation:provider_copy_rejected_cached')""",
        (now_str(),"policy_revision:"+COPY_RECOVERY_VERSION,now_str()))


def _normalize_trial_deadline(conn,*,repository=None):
    if repository is not None:return repository.normalize_trial_deadline(now_str())
    # Migration/reconciliation: a retry created under the previous 48h/6h
    # policy must never sleep through the new 30-minute decision deadline.
    # Only affects retry *scheduling*, never contact suppression or sends.
    conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""UPDATE crm_intake_trial_jobs
               SET next_attempt_at=CASE
                   WHEN (SELECT MIN(datetime(i.created_at,'+30 minutes'))
                         FROM crm_customer_intake i
                         WHERE i.customer_id=crm_intake_trial_jobs.customer_id
                           AND i.status='created_hold') < ?
                   THEN ?
                   ELSE (SELECT MIN(datetime(i.created_at,'+30 minutes'))
                         FROM crm_customer_intake i
                         WHERE i.customer_id=crm_intake_trial_jobs.customer_id
                           AND i.status='created_hold')
               END,
               updated_at=?
                WHERE stage='retry' AND next_attempt_at > ?
                  AND next_attempt_at >
                    (SELECT MIN(datetime(i.created_at,'+30 minutes'))
                     FROM crm_customer_intake i
                     WHERE i.customer_id=crm_intake_trial_jobs.customer_id
                       AND i.status='created_hold')""",
            pg="""UPDATE crm_intake_trial_jobs
               SET next_attempt_at=CASE
                   WHEN (SELECT MIN(to_char(CAST(i.created_at AS timestamp) + interval '30 minutes','YYYY-MM-DD HH24:MI:SS'))
                         FROM crm_customer_intake i
                         WHERE i.customer_id=crm_intake_trial_jobs.customer_id
                           AND i.status='created_hold') < %s
                   THEN %s
                   ELSE (SELECT MIN(to_char(CAST(i.created_at AS timestamp) + interval '30 minutes','YYYY-MM-DD HH24:MI:SS'))
                         FROM crm_customer_intake i
                         WHERE i.customer_id=crm_intake_trial_jobs.customer_id
                           AND i.status='created_hold')
               END,
               updated_at=%s
                WHERE stage='retry' AND next_attempt_at > %s
                  AND next_attempt_at >
                    (SELECT MIN(to_char(CAST(i.created_at AS timestamp) + interval '30 minutes','YYYY-MM-DD HH24:MI:SS'))
                     FROM crm_customer_intake i
                     WHERE i.customer_id=crm_intake_trial_jobs.customer_id
                       AND i.status='created_hold')""",
        ),
        (now_str(),now_str(),now_str(),now_str()))


_APPROVAL_EXCEPTIONAL_STAGES={"preflight_redraft","inplace_grade_redraft","inplace_natural_redraft","named_priority_redraft","manual_first_touch_authorized"}


def _select_trial_job(conn,target_customer_id=None,*,repository=None):
    row=repository.trial_rows(now_str(),target_customer_id) if repository else conn.execute(
        """SELECT t.* FROM crm_intake_trial_jobs t
           WHERE t.stage IN ('pending','retry','manual_first_touch_authorized',
                             'preflight_redraft','grade_redraft',
                             'inplace_grade_redraft','inplace_natural_redraft',
                             'named_priority_redraft',
                             'card_first_touch_pending')
             AND (t.next_attempt_at<=? OR t.stage IN
                  ('manual_first_touch_authorized','preflight_redraft',
                   'grade_redraft','inplace_grade_redraft',
                   'inplace_natural_redraft',
                   'card_first_touch_pending'))
             AND (CAST(? AS TEXT) IS NULL OR t.customer_id=?)
           ORDER BY CASE WHEN t.stage='named_priority_redraft' THEN -7
                         WHEN t.stage='card_first_touch_pending' THEN -6
                         WHEN t.stage='inplace_natural_redraft' THEN -4
                         WHEN t.stage='inplace_grade_redraft' THEN -3
                         WHEN t.stage='grade_redraft' THEN -2
                         WHEN t.stage='preflight_redraft' THEN -1
                         WHEN t.last_error IN (
              'employee_sender_binding_policy_recovered',
              'owner_approval_capacity_recovered',
              'personal_signature_db_check_recovered',
              'sender_aware_copy_policy_recovered') THEN 0 ELSE 1 END,
              t.next_attempt_at,t.customer_id""",
        (now_str(),target_customer_id,target_customer_id)
    ).fetchall()
    import approval_budget_service as ACCOUNT_BUDGET
    # Special owner-approved replacements retain existing validated
    # exceptions at the final gate, never implicit permission to send.
    exceptional=_APPROVAL_EXCEPTIONAL_STAGES
    if (repository.approval_store().configured() if repository else ACCOUNT_BUDGET.CONFIG.enabled(conn)):
        row=next((r for r in row if r["stage"] in exceptional or ACCOUNT_BUDGET.check(conn,"email",customer_id=r["customer_id"],**({"repository":repository.approval_store()} if repository else {}))["allowed"]),None)
    else:row=row[0] if row else None
    return row


def _verify_trial_mx(conn,cid,contact,*,card_first,named_redraft=False,named_old_ref=None,check_fn=None,repository=None):
    if repository is not None and (repository.conn is not conn or named_redraft or check_fn is None):
        raise ValueError("Isolated ordinary Intake MX path requires explicit check")
    pending_note=str(contact.get("verify_note") or "")
    imported_personal=bool(
        contact.get("_personal_priority") and
        pending_note in ("external_agent_unverified_needs_research",
                         CARD_PENDING_NOTE))
    if (contact["verify_result"]=="待核验"
            and contact["is_do_not_send"] in (0,1)
            and pending_note in (
                CONTACT.PENDING_VERIFY_NOTE,
                "external_agent_unverified_needs_research",
                "历史名片待重新核验",CARD_PENDING_NOTE)):
        check=(check_fn or EC.check)(contact["email"],check_mx=True)
        mx=str(check.get("mx_status") or "")
        outcome=str(check.get("result") or "")
        if mx=="ok" and outcome=="通过":
            verified_note=(("名片个人邮箱MX技术检查通过；本人归属、任职及采购职责未核实；仅待人审"
                            if card_first else
                            "具名导入来源+同公司域名+独立MX通过；现任职及采购职责未核实，需人工审批")
                           if imported_personal else
                           "官网来源 + 独立 MX 通过；仅解除研究暂挂，外发仍需人工批准")
            updated=repository.trial_mx_pass(contact,cid,pending_note,verified_note,now_str()) if repository else conn.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                   verified_at=?,is_do_not_send=0,verify_note=?
                   WHERE id=? AND customer_id=? AND verify_result='待核验'
                     AND is_do_not_send IN (0,1) AND verify_note=?
                     AND NOT EXISTS(SELECT 1 FROM change_log
                        WHERE entity='contacts' AND entity_id=?
                          AND field IN ('is_do_not_send','verify_result','email')
                          AND actor NOT IN (
                            'lanjing_research_verifier',
                            'lanjing_parallel_person_verifier',
                            'lanjing_legacy_card_sync',
                            'lanjing_contact_dnd_reclass_v1','system','agent',
                            'lanjing_legacy_referral_worker',
                            'lanjing_intake_trial_worker')
                          AND NOT (?=1 AND actor='web' AND reason IN (?,?,?,?,?,?))
                          AND NOT (actor='web' AND field='is_do_not_send' AND reason IN (?,?,?,?,?,?)
                              AND EXISTS(SELECT 1 FROM change_log fix WHERE fix.entity='contacts'
                                  AND fix.entity_id=change_log.entity_id AND fix.field='is_do_not_send'
                                  AND fix.actor='lanjing_intake_trial_worker' AND fix.reason=?
                                  AND fix.old_value='1' AND fix.new_value='0')
                              AND contacts.is_do_not_send=0)
                          AND NOT (?=1 AND actor=? AND field='is_do_not_send' AND new_value='0' AND reason=?))""",
                (now_str(),verified_note,contact["id"],cid,pending_note,
                 contact["id"],int(bool(contact.get("_original_first"))),*CARD_IMPORT_AUDITS,*CARD_IMPORT_AUDITS,IMPORT_DNC_REPAIR_REASON,int(bool(contact.get("_original_first"))),SOURCE_CLEAR_ACTOR,SOURCE_CLEAR_REASON)
            ).rowcount
            if updated:
                SV.log_change(
                    conn,"contacts",contact["id"],"verify_result",
                    "待核验","通过",
                    reason=("具名联系人同公司域名MX技术验证，非在职/采购职责证明"
                            if imported_personal else
                            "官网公开邮箱独立MX可用；仍需人工审批"),
                    actor="lanjing_parallel_person_verifier"
                          if imported_personal else "lanjing_research_verifier",write_row=repository.trial_audit if repository else None)
                if repository is None:conn.commit()
                contact=dict(repository.contact(cid,contact["id"]) if repository else conn.execute(
                    "SELECT * FROM contacts WHERE id=?",
                    (contact["id"],)).fetchone())
            else:
                _mark(conn,cid,"retry","recipient_state_changed",contact["id"],repository=repository)
                if repository is None:conn.commit()
                return contact,{"ok":True,"action":"retry","reason":"recipient_state_changed",
                        "sent":False}
        elif mx=="none" or outcome in ("无MX","语法非法"):
            if repository:repository.trial_mx_invalid(cid,contact["id"],"无MX" if mx=="none" else "语法非法")
            else:conn.execute(
                """UPDATE contacts SET verify_result=?,email_mx=0
                   WHERE id=? AND verify_result='待核验'
                     AND is_do_not_send IN (0,1)""",
                ("无MX" if mx=="none" else "语法非法",contact["id"]))
            if named_redraft:
                _restore_general_review(conn,cid,named_old_ref,
                                        "card_email_technical_verification_failed")
                if repository is None:conn.commit()
                return contact,{"ok":True,"action":"awaiting_approval",
                        "reason":"card_email_invalid_no_replacement",
                        "sent":False}
            _mark(conn,cid,"retry","named_contact_invalid_try_next"
                  if contact.get("_personal_priority")
                  else "official_email_invalid",contact["id"],repository=repository)
            if repository is None:conn.commit()
            return contact,{"ok":True,"action":"retry",
                    "reason":"email_invalid_try_next","sent":False}
        else:
            if named_redraft:
                _retry_original_review(conn,cid,named_old_ref,
                                        "card_email_mx_temporarily_unavailable",contact["id"])
                if repository is None:conn.commit()
                return contact,{"ok":True,"action":"awaiting_approval",
                        "reason":"mx_temporarily_unavailable",
                        "sent":False}
            _mark(conn,cid,"retry","named_contact_mx_pending"
                  if contact.get("_personal_priority")
                  else "mx_lookup_temporarily_unavailable",contact["id"],repository=repository)
            if repository:repository.trial_mx_attempt(cid)
            else:conn.execute(
                "UPDATE crm_intake_trial_jobs SET attempts=attempts+1 WHERE customer_id=?",
                (cid,))
            if repository is None:conn.commit()
            return contact,{"ok":True,"action":"retry","reason":"mx_unavailable",
                    "sent":False}
    return contact,None


def _trial_warm_context(c,contact,*,history_pack,official,scope,card_first=False,card_note_route=False,
        preflight_redraft=False,grade_redraft=False,inplace_redraft=False,inplace_natural=False,replay_receipt=False):
    pack=history_pack
    if scope.get("target_unit"):
        official={**official,"application_terms":[],
            "application_fit_products":[],"source_quality":"group_only"}
    older=_official_research_excerpt(c.get("profile_md"),c.get("domain"))
    legacy_evidence=([{"type":"official_website_research",
                       "source":"official first-party CRM research",
                       "url":"https://"+PROGRESS._host(c["domain"]),
                       "summary":older}] if len(older)>35 else [])
    if scope.get("target_unit"):
        # A parent-group menu may describe other subsidiaries. Remove
        # ALL parent-wide product hints rather than letting a model
        # promote them to the account's specific manufacturing line.
        legacy_evidence=[]
        official={**official,"evidence":[]}
    warm={
        "card_first_touch_without_official_site":card_first,
        "exhibition_business_note_context":card_note_route,
        "card_contact_evidence":({
            "name":contact.get("name"),"email":contact.get("email"),
            "source":contact.get("source"),"role_as_printed":contact.get("role"),
            "verification":"card claim + MX technical check only",
            "current_purchase_or_employment_proven":False,
        } if card_first else None),
        "preflight_redraft_after_verified_no_smtp":preflight_redraft,
        "grade_fit_redraft_after_bad_weak_match":grade_redraft,
        "business_scope_quality_redraft":grade_redraft,
        "inplace_quality_redraft":inplace_redraft,
        "inplace_natural_rewrite":inplace_natural,
        "verified_provider_receipt_replay":replay_receipt,
        "business_scope":scope,
        "full_historical_relationship":pack,
        "evidence":official["evidence"]+legacy_evidence,
        "official_application_terms":official["application_terms"],
        "application_fit_products":official["application_fit_products"],
        "official_evidence_quality":official["source_quality"],
    }
    return warm


def _release_trial_hold(conn,cid,now,*,repository=None):
    changed=repository.release_trial_hold(cid,now,INTAKE.HOLD) if repository else conn.execute(
        """UPDATE customers SET status='待开发',excluded=0,exclude_reason=NULL,
           updated_at=? WHERE id=? AND status='待背调'
             AND excluded=1 AND exclude_reason=?""",
        (now,cid,INTAKE.HOLD)).rowcount
    return changed


def _audit_trial_release(conn,cid,card_first,*,repository=None):
    SV.log_change(conn,"customers",cid,"excluded","1","0",
                  reason=("名片个人邮箱仅通过MX技术检查；官网及个人归属尚未核实；只准待审草稿"
                          if card_first else
                          "官网类别吻合+官方邮箱 MX 通过；仅放行人审首封草稿，非自动发送"),
                  actor="lanjing_intake_trial_worker",write_row=repository.trial_draft_audit if repository else None)


def _insert_trial_task(conn,cid,current,now,card_first,*,repository=None):
    tid=repository.allocate_trial_task() if repository else IdGen(conn,"tasks","TSK").next()
    note=(("名片具名联系人优先；官网/邮箱归属/在职未核验，仅人工审批草稿"
           if card_first else
           "优先具名同域名联系人；在职及采购职责未证实；仍须人审，未证明采购需求")
          if current.get("name") else
          "仅依据官网品类与通用邮箱；未证明采购需求；任何发送必须人工审批")
    if repository:
        repository.insert_trial_task(tid,cid,now,note)
        return tid
    conn.execute(
        """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
           status,is_send,task_type,processing_state,requires_approval,
           note,created_at,updated_at)
           VALUES(?,?,?,?,'waiting','B','open',0,'first_touch',
                   'awaiting_email_approval',1,?,?,?)""",
        (tid,cid,"审核澜晶新接入客户试探性首封邮件",now,
         note,
         now,now))
    return tid


def _maybe_persist_inferred_customer_geo(conn, cid, customer, contact, provider_research):
    """Persist evidenced country/tz from CRM clues or AI research when blank; never override confirmed values."""
    cur_country = str(customer.get("country") or "").strip()
    cur_tz = str(customer.get("tz") or "").strip()
    if cur_country and SV.tz_for(cur_country, cur_tz):
        return customer, False
    import customer_timezone_inference as TZ_INFER
    inferred = TZ_INFER.infer_customer_geo(
        customer,
        contacts=[contact] if isinstance(contact, dict) else (),
        to_addr=(contact.get("email") if isinstance(contact, dict) else None),
        allow_fallback=False,
    )
    if not inferred or not inferred.get("tz"):
        inferred = TZ_INFER.infer_from_provider_research(provider_research)
    if not inferred or not inferred.get("tz"):
        return customer, False
    found_country = inferred.get("country") or None
    found_tz = inferred.get("tz") or None
    if found_country and COUNTRY.country_blocked(found_country):
        return {**customer, "country": found_country, "tz": found_tz}, True
    sets = []
    params = []
    if found_country:
        sets.append("country=CASE WHEN trim(COALESCE(country,''))='' THEN ? ELSE country END")
        params.append(found_country)
    if found_tz:
        sets.append("tz=CASE WHEN trim(COALESCE(tz,''))='' THEN ? ELSE tz END")
        params.append(found_tz)
    if sets:
        sets.append("updated_at=?")
        params.extend([now_str(), cid])
        conn.execute(
            "UPDATE customers SET " + ", ".join(sets) + " WHERE id=?",
            tuple(params),
        )
    SV.log_change(
        conn, "customers", cid, "tz", None,
        f"{found_country or ''}|{found_tz or ''}",
        reason=f"首封草稿生成阶段依据调查证据补齐客户国家与时区 ({inferred.get('source')})",
        actor="lanjing_intake_trial_worker",
    )
    updated = {
        **customer,
        "country": cur_country or found_country,
        "tz": cur_tz or found_tz,
    }
    return updated, False


def _complete_trial_draft(conn,cid,contact_id,outbox_id,manually_authorized,*,repository=None):
    if not manually_authorized:
        SV.log_change(conn,"customers",cid,"status","待背调","待开发",
                      reason="官网试探首封邮件仅进入待人工审批队列",
                      actor="lanjing_intake_trial_worker",write_row=repository.trial_draft_audit if repository else None)
    _mark(conn,cid,"awaiting_approval","",contact_id,outbox_id,repository=repository)


def _settle_copy_failure(conn,job,c,contact,origin,rejection_info,*,expired,manually_authorized=False,repository=None):
    import lanjing_intake_dependency_recovery as DEP
    cid=c["id"]
    if origin=="provider_receipt_unsettled":
        # Never consume an additional *copy-quality* retry for an
        # ambiguous upstream billable call. Human review is required
        # once the time box has expired, unless a validated receipt
        # later becomes available through the normal Provider path.
        stage="needs_human" if expired else "retry"
        _mark(conn,cid,stage,
              "provider_receipt_unsettled:no_safe_duplicate_paid_call",
              contact["id"],repository=repository)
        if repository is None:conn.commit()
        return {"ok":True,"action":stage,
                "reason":"provider_receipt_unsettled","sent":False}
    if str(origin).startswith("qev_") and not manually_authorized:
        # A verification dependency is not a copy failure and must
        # never spend the writing retry allowance or the SLA.
        if origin in DEP.INVALID:
            result=DEP._alternative(conn,job,c,contact["id"],repository=repository)
            action="pending" if result=="alternative_ready" else "contact_research_pending"
        else:
            action=DEP.WAIT if origin in DEP.WAIT_REASONS else DEP.REVIEW
            _mark(conn,cid,action,str(origin),contact["id"],repository=repository)
        if repository is None:conn.commit()
        return {"ok":True,"action":action,"reason":origin,"provider_called":False,"sent":False}
    if origin=="provider_result_evidence_review":
        _mark(conn,cid,"needs_human","copy_generation:provider_result_evidence_review:"+",".join(rejection_info.get("reasons") or [])[:240],contact["id"],repository=repository)
        if repository is None:conn.commit()
        return {"ok":True,"action":"needs_human","reason":origin,"sent":False}
    stage="needs_human" if expired or job["attempts"]>=MAX_ATTEMPTS-1 else "retry"
    # The central identical-source cache is intentional: no repeated
    # billing until input/evidence/policy actually changes. Surface
    # the blocked copy reason instead of hiding it behind "research".
    detail=(":"+",".join(rejection_info.get("reasons") or [])[:190]
            if rejection_info.get("reasons") else "")
    if rejection_info.get("provider_hard_risks"):
        detail+=(":actual_model_risk="+
                 "|".join(rejection_info["provider_hard_risks"])[:155])
    _mark(conn,cid,stage,"copy_generation:"+str(origin)+detail,contact["id"],repository=repository)
    if repository:repository.trial_mx_attempt(cid)
    else:conn.execute("UPDATE crm_intake_trial_jobs SET attempts=attempts+1 WHERE customer_id=?",(cid,))
    if repository is None:conn.commit()
    return {"ok":True,"action":stage,"reason":"copy_generation:"+str(origin),"sent":False}


def run_once(*,check_fn=None,copy_fn=None,target_customer_id=None):
    """One bounded customer per periodic cycle; optionally one exact CRM customer.

    Targeted run is for an owner-requested single-customer acceptance test:
    it does not generate unrelated prospects' drafts or send anything.
    """
    conn=get_conn()
    try:
        import company_runtime_scope as SCOPE
        if SCOPE.active_company()!="LANJING":
            return {"ok":True,"action":"wrong_company","sent":False}
        import lanjing_intake_dependency_recovery as DEP
        dependencies=DEP.reconcile_qev(conn)
        if DEP.enabled():DEP.reconcile_business(conn)
        # Contact precedence and old-draft protection are local operations;
        # they must not be suspended by the AI writer's quota.
        repair_card_import_holds(conn,apply=True)
        reconcile_card_person_for_existing_sales_review(conn)
        reconcile_named_priority_existing_reviews(conn)
        conn.commit()
        if copy_fn is None and AIP.quota_wait_state("generate_initial_outreach_v1"):
            return {"ok":True,"action":"provider_quota_wait","quota":AIP.quota_wait_state("generate_initial_outreach_v1"),"dependency_recovery":dependencies,"sent":False}
        # Verify 4193's SIGNED terminal SMTP-no-call receipt before returning
        # an intake to its original AI first-contact review path. Do not
        # re-use the terminal queue ID or the prior approval.
        import lanjing_preflight_redraft_recovery as PREFLIGHT_RECOVERY
        preflight_recovered=PREFLIGHT_RECOVERY.reconcile(conn,limit=18)
        # Restricted to owner-requested bad-grade drafts; CRM worker only.
        import lanjing_grade_redraft_recovery as GRADE_RECOVERY
        grade_recovered=GRADE_RECOVERY.reconcile(conn)
        grade_copy_retried=GRADE_RECOVERY.reconcile_rejected_quality(conn)
        import lanjing_inplace_grade_recovery as INPLACE
        inplace_recovered=INPLACE.reconcile(conn)
        inplace_natural_recovered=INPLACE.reconcile(conn,revision="natural")
        # The owner-authorized second draft was definitively rejected by the
        # Codex subscription quota BEFORE any model output, not by the Web
        # research policy. Schedule a single verified recovery after the
        # provider-advertised reset, never a blind billable hot-loop.
        inplace_natural_quota=INPLACE.recover_verified_quota_refusal(conn)
        # One-time recovery of a COMPLETE Provider result wrongly blocked
        # because focus_products held a valid category rather than an SKU.
        # The result is replayed through every current independent gate.
        inplace_family_replay=INPLACE.recover_rejected_focus_family(conn)
        _prepare_trial_jobs(conn)
        # A missing official corporate email is a research dependency, NOT a
        # demand for the owner to research a prospect or write its mail.
        # Claim only first-party eligible inboxes; the normal MX, historical
        # exclusion, sender and approval gates remain intact.
        reconcile_autonomous_contact_gaps(conn)
        reconcile_missing_official_domain(conn)
        reconcile_card_first_touch(conn)
        reconcile_card_person_for_existing_sales_review(conn)
        reconcile_card_review_policy_v2(conn)
        reconcile_card_phone_leads(conn)
        reconcile_card_phone_new_verified_company_evidence(conn)
        reconcile_card_only_false_demand_copy_once(conn)
        # Owner-approved V3 S4 recovery: at most two OLD, precisely
        # identified subjective-copy refusals per background cycle. The
        # current product/DNC/approval/SMTP gates are never bypassed.
        if os.environ.get("CRM_MAIL_GATE_RETIRED_COPY_RECOVERY")=="1":
            reconcile_retired_v3_copy_failures(conn,limit=2,apply=True)
        reconcile_card_prefixed_seller_grade_gate_once(conn)
        reconcile_named_priority_existing_reviews(conn)
        reconcile_named_referral_false_rejections(conn)
        # Repair past false rejections: 'manufacturer' and 'distributor'
        # aren't product types. The former gate ignored first-party evidence
        # of films, PP/PE, PVC, masterbatch and other buyer applications.
        # Only requeue when the *saved official evidence* now satisfies all
        # three mandatory first-touch research checkpoints. No outgoing mail
        # or contact status is changed here; all hard gates run normally.
        blocked=conn.execute(
            """SELECT customer_id FROM crm_intake_trial_jobs
               WHERE stage IN ('needs_human','category_evidence_waiting')
                 AND last_error IN ('company_category_not_established',
                                    'insufficient_verified_business_category')
               ORDER BY updated_at,customer_id LIMIT 60"""
        ).fetchall()
        for blocked_row in blocked:
            if DEP.enabled() and conn.execute("SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",(blocked_row["customer_id"],)).fetchone()[0]=="category_evidence_waiting":
                continue
            blocked_id=blocked_row["customer_id"]
            if not _entry(conn,blocked_id):
                continue
            new_progress=PROGRESS.project(conn,blocked_id)
            if not new_progress or not all(
                    step["done"] for step in new_progress["stages"][:3]):
                continue
            conn.execute(
                """UPDATE crm_intake_trial_jobs SET stage='pending',
                   next_attempt_at=?,last_error='category_policy_repaired',
                   updated_at=? WHERE customer_id=?
                   AND stage IN ('needs_human','category_evidence_waiting')
                   AND last_error IN ('company_category_not_established',
                                      'insufficient_verified_business_category')""",
                (now_str(),now_str(),blocked_id))
        # The 30-minute research SLA is not a decision that a person must
        # write a customer email. Existing category-only holds retain their
        # evidence dependency and are resumed when first-party facts improve.
        waiting=conn.execute(
            """SELECT t.customer_id FROM crm_intake_trial_jobs t
               JOIN customers c ON c.id=t.customer_id
               WHERE t.stage='needs_human'
                 AND t.last_error='company_category_not_established'
                 AND t.outbox_id IS NULL
                 AND c.source_primary='Customer Intake'
                 AND c.status='待背调' AND c.excluded=1
                 AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
               ORDER BY t.updated_at,t.customer_id LIMIT 60""",
            (INTAKE.HOLD,)
        ).fetchall()
        for waiting_row in waiting:
            waiting_id=waiting_row["customer_id"]
            changed=conn.execute(
                DB_ACCESS.sql_for(
                    conn,
                    sqlite="""UPDATE crm_intake_trial_jobs
                       SET stage='category_evidence_waiting',
                           last_error='insufficient_verified_business_category',
                           next_attempt_at=datetime('now','+1 day'),updated_at=?
                       WHERE customer_id=? AND stage='needs_human'
                         AND last_error='company_category_not_established'""",
                    pg="""UPDATE crm_intake_trial_jobs
                       SET stage='category_evidence_waiting',
                           last_error='insufficient_verified_business_category',
                           next_attempt_at=to_char(now() AT TIME ZONE 'UTC' + interval '1 day','YYYY-MM-DD HH24:MI:SS'),updated_at=%s
                       WHERE customer_id=%s AND stage='needs_human'
                         AND last_error='company_category_not_established'""",
                ),
                (now_str(),waiting_id)
            ).rowcount
            if changed:
                SV.log_change(
                    conn,"crm_intake_trial_jobs",waiting_id,"stage",
                    "needs_human","category_evidence_waiting",
                    reason="官网证据不能建立相关企业应用类别；30分钟研究时限"
                           "不应产生人工写信义务。新证据到达后自动复核。",
                    actor="lanjing_intake_trial_worker")
        # A missing timezone is NEVER a reason to suspend draft generation.
        # Determine the IANA zone from country and existing location clues;
        # when still ambiguous, create an unscheduled review draft. Only
        # approval/scheduling and physical delivery require a valid local slot.
        missing_tz_jobs=conn.execute(
            """SELECT customer_id FROM crm_intake_trial_jobs
               WHERE stage='needs_human'
                 AND last_error='canonical_draft_guard:缺少客户时区，无法安全排发送时间'
               ORDER BY updated_at,customer_id LIMIT 30"""
        ).fetchall()
        for tz_job in missing_tz_jobs:
            tz_cid=tz_job["customer_id"]
            held=_entry(conn,tz_cid)
            if not held:
                continue
            progress=PROGRESS.project(conn,tz_cid)
            if not progress or not all(s["done"] for s in progress["stages"][:3]):
                continue
            safe_zone=SV.tz_for(held.get("country"),held.get("tz"))
            if safe_zone:
                try:
                    ZoneInfo(safe_zone)
                except (KeyError,ValueError,TypeError):
                    safe_zone=None
            recovery_field=("known_country_timezone_recovery" if safe_zone
                            else "timezone_unscheduled_draft_recovery")
            if conn.execute(
                """SELECT 1 FROM change_log
                   WHERE entity='crm_intake_trial_jobs' AND entity_id=?
                     AND field IN ('known_country_timezone_recovery',
                                   'timezone_unscheduled_draft_recovery')
                   LIMIT 1""",(tz_cid,)
            ).fetchone():
                continue
            recovery_reason=("known_country_timezone_recovered" if safe_zone
                             else "timezone_unscheduled_draft_recovered")
            changed=conn.execute(
                """UPDATE crm_intake_trial_jobs SET stage='pending',
                   next_attempt_at=?,last_error=?,updated_at=?
                   WHERE customer_id=? AND stage='needs_human'
                     AND last_error='canonical_draft_guard:缺少客户时区，无法安全排发送时间'""",
                (now_str(),recovery_reason,now_str(),tz_cid)
            ).rowcount
            if changed:
                SV.log_change(
                    conn,"crm_intake_trial_jobs",tz_cid,recovery_field,
                    "no_resolvable_country_timezone",
                    safe_zone or "awaiting_local_send_schedule",
                    reason="国家和城市时区应由CRM自动解析；时区暂未知也必须继续生成"
                           "待审批草稿，但禁止自动排程或发送。仍核验邮箱、禁联、"
                           "本人身份、签名和人工审批。",
                    actor="lanjing_intake_trial_worker")
        _normalize_trial_deadline(conn)
        conn.commit()
        # A rejected Provider output is never casually re-used. The revised
        # prompt is materially different; this is an explicit one-time,
        # audited recovery, not clearing a safety flag or rejection cache.
        if reconcile_technical_hold_copy_rejections(conn)["requeued"]:
            conn.commit()
        reconcile_provider_receipts(conn)
        reconcile_stale_profile_copy_rejections(conn)
        reconcile_sender_identity_false_rejections(conn)
        # Technical M6 sender snapshot failures produced BEFORE the employee
        # binding fix must not remain permanently parked as human failures.
        # Reopen each exact failure at most once, only when its own verified
        # employee mailbox and signature are now present. New AI generation
        # will use the employee identity in its prompt and immutable draft.
        old_sender_jobs=conn.execute(
            """SELECT customer_id FROM crm_intake_trial_jobs
               WHERE stage='needs_human' AND
                 last_error='canonical_draft_guard:personal_ai_sender_snapshot_stale'
               ORDER BY updated_at,customer_id LIMIT 20"""
        ).fetchall()
        for old_job in old_sender_jobs:
            recovery_id=old_job["customer_id"]
            if not _entry(conn,recovery_id):
                continue
            existing_recovery=conn.execute(
                """SELECT 1 FROM change_log WHERE entity='crm_intake_trial_jobs'
                   AND entity_id=? AND field='employee_sender_binding_recovery'
                   LIMIT 1""",(recovery_id,)).fetchone()
            if existing_recovery:
                continue
            try:
                import multi_sales_email_policy as PERSON
                identity=PERSON.ai_sender_context(conn,recovery_id)
            except Exception:
                continue
            if not identity:
                continue
            changed=conn.execute(
                """UPDATE crm_intake_trial_jobs SET stage='pending',
                   next_attempt_at=?,last_error='employee_sender_binding_policy_recovered',
                   updated_at=?
                   WHERE customer_id=? AND stage='needs_human'
                     AND last_error='canonical_draft_guard:personal_ai_sender_snapshot_stale'""",
                (now_str(),now_str(),recovery_id)).rowcount
            if changed:
                SV.log_change(
                    conn,"crm_intake_trial_jobs",recovery_id,
                    "employee_sender_binding_recovery",
                    "old_worker_missing_sender_snapshot","retry_with_verified_personal_sender",
                    reason="仅恢复本人已核验邮箱+签名的未发送AI草稿准备；不审批/不发送",
                    actor="lanjing_intake_trial_worker")
        # An old global approval cap can contain 27 Alex drafts and prevent
        # Iris's first one. Recheck the SAME per-owner cap, never override it.
        # This transition is once-only per customer; any later actual
        # capacity exhaustion must still wait for genuine human reviews.
        cap_blocked=conn.execute(
            """SELECT customer_id FROM crm_intake_trial_jobs WHERE
               stage='needs_human' AND
               last_error='canonical_draft_guard:approval_cap_reached'
               ORDER BY updated_at,customer_id LIMIT 30""").fetchall()
        for cap_job in cap_blocked:
            recovered_id=cap_job["customer_id"]
            source=_entry(conn,recovered_id)
            if not source:
                continue
            existing=conn.execute(
                """SELECT 1 FROM change_log WHERE entity='crm_intake_trial_jobs'
                   AND entity_id=? AND field='owner_approval_capacity_recovery'
                   LIMIT 1""",(recovered_id,)).fetchone()
            if existing:
                continue
            import multi_sales_email_policy as OWNER_SCOPE
            import approval_budget_service as APPROVAL_CAP
            owner=OWNER_SCOPE._new_draft_owner(conn,recovered_id)
            if not owner or not OWNER_SCOPE.native_employee_drafts_enabled():
                continue
            if not APPROVAL_CAP.check(conn,"email",owner_user_id=owner)["allowed"]:
                continue
            changed=conn.execute(
                """UPDATE crm_intake_trial_jobs SET stage='pending',
                   next_attempt_at=?,last_error='owner_approval_capacity_recovered',
                   updated_at=?
                   WHERE customer_id=? AND stage='needs_human' AND
                     last_error='canonical_draft_guard:approval_cap_reached'""",
                (now_str(),now_str(),recovered_id)).rowcount
            if changed:
                SV.log_change(
                    conn,"crm_intake_trial_jobs",recovered_id,
                    "owner_approval_capacity_recovery",
                    "global_approval_cap_reached","recheck_independent_owner_capacity",
                    reason="本人待审额度充足，其他员工待审核不再占用；仍逐封审批",
                    actor="lanjing_intake_trial_worker")
        # Recover the precise old missing-conn false negative after the
        # signature verifier now receives conn=. Check real personal signing
        # evidence before retrying; this never waives the signature gate.
        previous_signature_errors=conn.execute(
            """SELECT customer_id FROM crm_intake_trial_jobs
               WHERE stage='needs_human' AND
                 last_error='draft_approval_gate:缺少本人邮箱签名核验数据库连接'
               ORDER BY updated_at,customer_id LIMIT 20""").fetchall()
        for stale in previous_signature_errors:
            recovered_id=stale["customer_id"]
            if not _entry(conn,recovered_id):
                continue
            earlier=conn.execute(
                """SELECT 1 FROM change_log WHERE entity='crm_intake_trial_jobs'
                   AND entity_id=? AND field='personal_signature_db_recovery'
                   LIMIT 1""",(recovered_id,)).fetchone()
            if earlier:
                continue
            try:
                import multi_sales_email_policy as SIGNER
                sender=SIGNER.ai_sender_context(conn,recovered_id)
            except Exception:
                continue
            if not sender:
                continue
            changed=conn.execute(
                """UPDATE crm_intake_trial_jobs SET stage='pending',
                   next_attempt_at=?,last_error='personal_signature_db_check_recovered',
                   updated_at=?
                   WHERE customer_id=? AND stage='needs_human'
                     AND last_error='draft_approval_gate:缺少本人邮箱签名核验数据库连接'""",
                (now_str(),now_str(),recovered_id)).rowcount
            if changed:
                SV.log_change(
                    conn,"crm_intake_trial_jobs",recovered_id,
                    "personal_signature_db_recovery",
                    "legacy_verifier_missing_connection","retry_with_real_db_signature",
                    reason="本人邮件签名存在且核验连接已修复；仍须严格重新验签并人审",
                    actor="lanjing_intake_trial_worker")
        conn.commit()
        import approval_budget_service as ACCOUNT_BUDGET
        exceptional=_APPROVAL_EXCEPTIONAL_STAGES
        row=_select_trial_job(conn,target_customer_id)
        if not row:
            return {"ok":True,"action":"idle","sent":False}
        job=dict(row);cid=job["customer_id"]
        named_redraft=job["stage"]=="named_priority_redraft"
        named_old_ref=job.get("outbox_id") if named_redraft else None
        if named_redraft:
            if not _lock_original_review(conn,cid,named_old_ref):
                _mark(conn,cid,"needs_human","old_review_changed_during_replacement")
                conn.commit()
                return {"ok":True,"action":"needs_human","sent":False}
            conn.commit()
        preflight_redraft=job["stage"]=="preflight_redraft"
        grade_redraft=job["stage"]=="grade_redraft"
        inplace_natural=job["stage"]==INPLACE.NATURAL_STAGE
        inplace_redraft=(job["stage"]==INPLACE.STAGE or inplace_natural)
        inplace_revision="natural" if inplace_natural else "grade"
        inplace_ref=INPLACE.SOURCE_ID if inplace_redraft else None
        replay_receipt=(INPLACE.replay_receipt_for_claimed_job(conn,cid)
                        if inplace_natural else None)
        if inplace_redraft and (cid!=INPLACE.CUSTOMER_ID or
                               not INPLACE.eligible(
                                   conn,claimed=True,revision=inplace_revision)):
            _mark(conn,cid,"needs_human","inplace_source_no_longer_eligible")
            conn.commit()
            return {"ok":True,"action":"needs_human",
                    "reason":"inplace_source_no_longer_eligible","sent":False}
        grade_source_ref=None
        if grade_redraft:
            grade_source_ref=GRADE_RECOVERY.source_for_job(conn,cid)
            if not grade_source_ref or not GRADE_RECOVERY.eligible(
                    conn,grade_source_ref,requeued=True):
                _mark(conn,cid,"needs_human","grade_redraft_source_no_longer_eligible")
                conn.commit()
                return {"ok":True,"action":"needs_human",
                        "reason":"grade_redraft_source_no_longer_eligible","sent":False}
        source_ref=None
        if preflight_redraft:
            source=conn.execute(
                """SELECT old_value FROM change_log
                   WHERE entity='crm_intake_trial_jobs' AND entity_id=?
                     AND field=? AND actor=?
                   ORDER BY id DESC LIMIT 1""",
                (cid,PREFLIGHT_RECOVERY.AUDIT_FIELD,PREFLIGHT_RECOVERY.ACTOR),
            ).fetchone()
            source_ref=source["old_value"] if source else None
            if not source_ref:
                _mark(conn,cid,"needs_human","missing_signed_preflight_recovery")
                conn.commit()
                return {"ok":True,"action":"needs_human","sent":False,
                        "reason":"missing_signed_preflight_recovery"}
        # Both statuses require an already released eligible customer. This
        # does NOT carry forward any previously approved send authorization.
        manually_authorized=(job["stage"]=="manual_first_touch_authorized"
                             or preflight_redraft or grade_redraft or inplace_redraft
                             or named_redraft)
        c=_entry(conn,cid,manually_authorized=manually_authorized)
        if not c:
            _mark(conn,cid,"cancelled","intake_hold_or_identity_changed")
            conn.commit()
            return {"ok":True,"action":"cancelled","sent":False}
        deadline=_parse(c.get("intake_created_at"))
        elapsed_minutes=(_time().replace(tzinfo=None)-deadline).total_seconds()/60 if deadline else 999
        expired=elapsed_minutes>=DECISION_DEADLINE_MINUTES
        progress=PROGRESS.project(conn,cid)
        normalize_original_contacts(conn,cid)
        contact=_candidate(conn,c)
        card_first=bool(contact and contact.get("_card_first")
                        and _card_contact(conn,c,contact))
        card_note_route=bool(not card_first and
                             _card_company_note_route(conn,c,contact))
        verified_person=bool(contact and contact.get("verify_result")=="通过"
             and contact.get("email_mx")==1 and contact.get("verified_at")
             and not contact.get("is_do_not_send"))
        pending_card=bool(contact and contact.get("_original_first")
             and contact.get("verify_result")=="待核验"
             and contact.get("verify_note")==CARD_PENDING_NOTE
             and not contact.get("is_do_not_send"))
        if named_redraft and (
                not _old_general_review_still_untouched(conn,cid,named_old_ref)
                or not contact or not contact.get("_personal_priority")
                or not (verified_person or pending_card)):
            _restore_general_review(conn,cid,named_old_ref,"recipient_or_old_draft_changed")
            conn.commit()
            return {"ok":True,"action":"awaiting_approval","sent":False}
        if not (card_first or card_note_route) and (not progress or not all(
                stage["done"] for stage in progress["stages"][:3])):
            if named_redraft:
                _retry_original_review(conn,cid,named_old_ref,
                                        "company_category_temporarily_unavailable",contact["id"] if contact else None)
                conn.commit()
                return {"ok":True,"action":"awaiting_approval","sent":False}
            status="category_evidence_waiting" if expired else "retry"
            error=("insufficient_verified_business_category" if expired
                   else "company_category_not_established")
            _mark(conn,cid,status,error,
                  delay=24*60 if expired else RETRY_MINUTES)
            conn.commit()
            return {"ok":True,"action":status,"reason":error,"sent":False}
        if not contact:
            research=conn.execute(
                """SELECT status,attempts FROM crm_intake_research_jobs
                   WHERE customer_id=? ORDER BY created_at DESC LIMIT 1""",
                (cid,)
            ).fetchone()
            exhausted=bool(
                research and int(research["attempts"] or 0)>=3
                and research["status"] not in ("pending","retry","running"))
            state=("auto_deferred_no_contact" if exhausted
                   else "contact_research_pending")
            _mark(conn,cid,state,"official_contact_missing_or_suppressed",
                  delay=CONTACT_REFRESH_HOURS*60 if exhausted else RETRY_MINUTES)
            conn.commit()
            return {"ok":True,"action":state,"reason":"official_contact_missing",
                    "sent":False}

        # Never jump the gun with a generic/shared fallback mailbox (info@/contact@/office@)
        # before full-time AI procurement contact research completes for this customer.
        if (not card_first and not named_redraft and not manually_authorized
                and _contact_commercial_route_rank(contact) >= 4
                and DB_ACCESS.table_exists(conn, "crm_procurement_research")):
            pr_row = conn.execute(
                "SELECT status FROM crm_procurement_research WHERE customer_id=?",
                (cid,),
            ).fetchone()
            pr_status = str(pr_row["status"] or "") if pr_row else ""
            if pr_status not in ("done", "done_no_buyer"):
                _mark(conn, cid, "contact_research_pending",
                      "waiting_procurement_research_before_generic_fallback",
                      contact["id"], delay=60)
                conn.commit()
                return {"ok": True, "action": "contact_research_pending",
                        "reason": "waiting_procurement_research_before_generic_fallback",
                        "sent": False}

        contact,mx_result=_verify_trial_mx(conn,cid,contact,card_first=card_first,
            named_redraft=named_redraft,named_old_ref=named_old_ref,check_fn=check_fn)
        if mx_result is not None:return mx_result


        try:
            customer_for_history,history=FIRST._facts(
                conn,cid,(contact or {}).get("email") or "",require_link=False)
            blockers=_hard_errors(
                conn,c,contact,history,
                ignore_active_email_id=(
                    inplace_ref if inplace_redraft else
                    grade_source_ref if grade_redraft else
                    named_old_ref if named_redraft else None))
        except Exception as exc:
            blockers=["history_suppression_check_unavailable:"+type(exc).__name__]
            history={}
        if blockers and named_redraft:
            _restore_general_review(conn,cid,named_old_ref,",".join(blockers[:3]))
            conn.commit()
            return {"ok":True,"action":"awaiting_approval","sent":False}
        if blockers:
            # MX already attempted. Never repeatedly call a model for a hard
            # block. Only the operator may adjudicate a legitimate override.
            stage=("needs_human" if expired or
                   any(x not in ("official_email_mx_not_verified",) for x in blockers)
                   else "retry")
            _mark(conn,cid,stage,",".join(blockers),contact["id"])
            conn.commit()
            return {"ok":True,"action":stage,"reason":blockers[:4],"sent":False}
        if named_redraft and not _old_general_review_still_untouched(conn,cid,named_old_ref):
            _restore_general_review(conn,cid,named_old_ref,"old_draft_changed")
            conn.commit()
            return {"ok":True,"action":"awaiting_approval","sent":False}
        # Ordinary new info/enquiry first-touch requires CONTACT RESEARCH
        # before any billable writing call. Owner-authorized manual drafts,
        # already-created in-place redrafts and legitimate recipient
        # replacements have their own explicit review lifecycle.
        if not manually_authorized:
            import lanjing_generic_recipient_review as GENERIC_PREFLIGHT
            recipient=GENERIC_PREFLIGHT.before_new_cold_draft(
                conn,cid,contact["email"])
            if not recipient["allowed"]:
                _mark(conn,cid,"retry",
                      "recipient_prewrite_research:"+recipient["decision"],
                      contact["id"],delay=24*60)
                conn.commit()
                return {"ok":True,"action":"recipient_prewrite_research",
                        "reason":recipient["decision"],
                        "provider_called":False,"sent":False}
        if named_redraft:
            import quickemailverification_service as Q
            proof=Q.gate(conn,contact["email"],customer_id=cid,contact_id=contact["id"],lane="original_material_redraft")
            if not proof["allowed"]:
                if proof["reason"] in DEP.WAIT_REASONS:
                    _mark(conn,cid,"named_priority_redraft","original_material_qev_wait",contact["id"],delay=15)
                    conn.commit()
                    return {"ok":True,"action":"original_material_qev_wait","sent":False,"provider_called":False}
                _restore_general_review(conn,cid,named_old_ref,proof["reason"])
                conn.commit()
                return {"ok":True,"action":"awaiting_approval","sent":False,"reason":proof["reason"]}
        if copy_fn is None and AIP.quota_wait_state("generate_initial_outreach_v1"):
            conn.commit()
            return {"ok":True,"action":"provider_quota_wait","quota":AIP.quota_wait_state("generate_initial_outreach_v1"),"sent":False}
        if (not AIP.provider_status().get("callable")
                or AIP.provider_status().get("mode") in ("fake","disabled","off","none")):
            if named_redraft:
                _retry_original_review(conn,cid,named_old_ref,
                                        "provider_temporarily_unavailable",contact["id"])
                conn.commit()
                return {"ok":True,"action":"awaiting_approval","sent":False}
            stage="needs_human" if expired else "retry"
            _mark(conn,cid,stage,"ai_provider_unavailable",contact["id"])
            conn.commit()
            return {"ok":True,"action":stage,"reason":"provider_unavailable","sent":False}

        if ACCOUNT_BUDGET.CONFIG.enabled(conn) and job["stage"] not in exceptional:
            budget=ACCOUNT_BUDGET.check(conn,"email",customer_id=cid)
            if not budget["allowed"]:
                conn.commit()
                return {"ok":True,"action":"owner_approval_capacity_wait","approval_budget":budget,"sent":False}
        pack=REFERRAL.provider_history_pack(
            history,company_domain=c.get("domain") or "")
        # The independent Lanjing buyer has never confirmed purchasing exact
        # grades. AI may introduce product FAMILIES, never assert SKU demand.
        # The older profile text can be just the company name. Reuse the
        # completed official research's structured application/product
        # signals instead of asking the Provider to invent a buyer use case.
        import first_touch_evidence_brief as BRIEF
        official=BRIEF.from_research(conn,cid,c.get("domain"))
        import first_touch_business_quality as BUSINESS_SCOPE
        scope=BUSINESS_SCOPE.brief(conn,c)
        if (scope.get("commercial_role")=="industry_service_provider_research_first"
                and not manually_authorized):
            # The company supplies industrial machines TO plastics makers.
            # Do not bill a writing Provider or stage an unrelated AO draft.
            # An owner-authored contact is still governed by ordinary review.
            _mark(conn,cid,"needs_human",
                  "industrial_equipment_no_verified_additives_business",
                  contact["id"])
            conn.commit()
            return {"ok":True,"action":"needs_human",
                    "reason":"industrial_equipment_no_verified_additives_business",
                    "sent":False}
        # Group-wide matches cannot be attributed to a targeted subsidiary.
        # Example: a parent sells masterbatch in a separate country, while the
        # CRM's selected unit is a woven-sacks business. Do not hand the group
        # keyword to the Provider as if it described the chosen unit.
        warm=_trial_warm_context(c,contact,history_pack=pack,official=official,scope=scope,
            card_first=card_first,card_note_route=card_note_route,preflight_redraft=preflight_redraft,
            grade_redraft=grade_redraft,inplace_redraft=inplace_redraft,inplace_natural=inplace_natural,
            replay_receipt=replay_receipt)
        rejection_info={}
        if conn.in_transaction:
            conn.commit()
        if copy_fn is None:
            subject,body,origin=COPY._ai_first_touch_copy(
                conn,c,contact,warm_context=warm,
                rejection_info=rejection_info,trial_inquiry_mode=True)
        else:
            subject,body,origin=copy_fn(conn,c,contact,warm_context=warm)
        if origin=="provider_quota_wait":
            conn.commit()
            return {"ok":True,"action":"provider_quota_wait","quota":AIP.quota_wait_state("generate_initial_outreach_v1"),"sent":False}
        if origin!="ai_provider" or not subject or not body:
            if named_redraft:
                _restore_general_review(conn,cid,named_old_ref,"provider_copy_unavailable")
                conn.commit()
                return {"ok":True,"action":"awaiting_approval","sent":False}
            return _settle_copy_failure(conn,job,c,contact,origin,rejection_info,expired=expired,manually_authorized=manually_authorized)


        conn.commit()  # AI result may have persisted immutable copy diagnostics
        conn.execute("BEGIN IMMEDIATE")
        fresh=_entry(conn,cid,manually_authorized=manually_authorized)
        current=conn.execute("SELECT * FROM contacts WHERE id=?",(contact["id"],)).fetchone()
        current=dict(current) if current else None
        prior_grade_task_id=None
        if grade_redraft:
            prior_grade_task_id=GRADE_RECOVERY.cancel_source_in_transaction(
                conn,cid,grade_source_ref)
        if inplace_redraft and not INPLACE.eligible(
                conn,claimed=True,revision=inplace_revision):
            conn.rollback()
            _mark(conn,cid,"needs_human","inplace_changed_during_provider")
            conn.commit()
            return {"ok":True,"action":"needs_human",
                    "reason":"inplace_changed_during_provider","sent":False}
        try:
            _,current_history=FIRST._facts(conn,cid,contact["email"],require_link=False)
            errors=_hard_errors(
                conn,fresh,current,current_history,
                ignore_active_email_id=(inplace_ref if inplace_redraft else
                                        named_old_ref if named_redraft else None))
        except Exception as exc:
            errors=["fresh_hard_gate_failed:"+type(exc).__name__]
        if errors:
            conn.rollback()
            if named_redraft:
                _restore_general_review(conn,cid,named_old_ref,
                                        "fresh_recipient_gate_failed")
                conn.commit()
                return {"ok":True,"action":"awaiting_approval",
                        "reason":errors[:4],"sent":False}
            _mark(conn,cid,"needs_human",",".join(errors),contact["id"])
            conn.commit()
            return {"ok":True,"action":"needs_human","reason":errors[:4],"sent":False}
        # This is a permission to create a *review draft*, not permission to
        # send. Existing approval, mailbox, and scheduling guards still apply.
        now=now_str()
        if not manually_authorized:
            changed=_release_trial_hold(conn,cid,now)
            if changed!=1:
                conn.rollback()
                _mark(conn,cid,"needs_human","intake_technical_hold_changed",
                      contact["id"])
                conn.commit()
                return {"ok":True,"action":"needs_human",
                        "reason":"intake_hold_changed","sent":False}
            _audit_trial_release(conn,cid,card_first)
        prior_named_task=None
        if named_redraft:
            old=_old_general_review_still_untouched(conn,cid,named_old_ref)
            # This check runs inside BEGIN IMMEDIATE. Approval/scheduling
            # from another session cannot race with replacing the recipient.
            preferred=_candidate(conn,fresh) if fresh else None
            if (not old or not preferred or not preferred.get("_personal_priority")
                    or preferred["id"]!=current["id"]
                    or current["verify_result"]!="通过"
                    or current["email_mx"]!=1 or current["is_do_not_send"]):
                conn.rollback()
                _restore_general_review(conn,cid,named_old_ref,"old_or_named_changed")
                conn.commit()
                return {"ok":True,"action":"awaiting_approval","sent":False}
            prior_named_task=old.get("task_id")
            stopped=conn.execute(
                """UPDATE email_outbox SET
                   status='cancelled',approval_status='revoked',updated_at=?
                   WHERE id=? AND customer_id=? AND status='awaiting_approval' AND review_held_at IS NOT NULL
                     AND approval_status='awaiting_approval'
                     AND approved_at IS NULL AND sent_at IS NULL
                     AND smtp_message_id IS NULL""",
                (now,named_old_ref,cid)).rowcount
            if stopped!=1:
                raise RuntimeError("general_draft_changed_before_atomic_swap")
            SV.log_change(
                conn,"email_outbox",named_old_ref,"status",
                "awaiting_approval","cancelled",
                reason="新具名个人收件人已经通过MX及历史禁联检查；"
                       "旧通用邮箱未批准，只有新草稿全部验收成功才提交撤销",
                actor="lanjing_intake_trial_worker")
        if inplace_redraft:
            tid=conn.execute("SELECT task_id FROM email_outbox WHERE id=?",

                             (inplace_ref,)).fetchone()["task_id"]
        else:
            tid=_insert_trial_task(conn,cid,current,now,card_first)
        # Explicit owner request to replace exactly one deleted, unapproved
        # initial EML. Canonical draft constructor re-verifies the old ID,
        # signed ownership, state and audit before any approval-cap exception.
        removed_review=conn.execute(
            """SELECT old_value FROM change_log
               WHERE entity='crm_intake_trial_jobs' AND entity_id=?
                 AND field='owner_deleted_review_requeued'
                 AND actor='owner_deleted_first_touch_recovery'
               ORDER BY id DESC LIMIT 1""",(cid,)).fetchone()
        deleted_review_source=(str(removed_review["old_value"])
            if removed_review and job["stage"]=="manual_first_touch_authorized"
            else None)
        draft={
            "subject":subject,"body":body,
            "sender_binding":rejection_info.get("sender_binding") or None,
            "provider":{"mode":AIP.provider_status().get("mode"),
                        "model":AIP.provider_status().get("effective_model")},
            "prompt_version":VERSION,
            "audit_reason":(
                ("名片个人邮箱MX技术核验；官网/本人归属/任职/采购需求未确认；待人审"
                 if card_first else
                 "具名同域名联系人+独立MX核验；在职及采购职务仍未确认；待人工批准")
                if current.get("name") else
                "官网类别+公开官方邮箱+MX已核验；仅待人审，不代表已批准发送"),
            "metadata":{"company_id":"LANJING","workflow":VERSION,
                        "copy_origin":"ai_provider",
                        "subject_origin":(
                            "ai_provider_normalized_by_supplier_policy"
                            if rejection_info.get("subject_review")
                            else "ai_provider_original"),
                        "provider_subject_original":(
                            rejection_info.get("provider_subject_original")
                            if rejection_info.get("subject_review") else None),
                        "trial_inquiry_only":True,"human_approval_required":True,
                        "buyer_role_unverified":True,
                        "named_recipient_priority":bool(current.get("name")),
                        "card_only_first_touch":card_first,
                        "company_website_not_verified":bool(card_first and not c.get("domain")),
                        "card_personal_mailbox_owner_unverified":card_first,
                        "source_provenance":str(current.get("source") or "")[:160],
                        "replaces_unapproved_general_review":(
                            named_old_ref if named_redraft else None),
                        "exact_grade_demand_unverified":True,
                        "source":"customer_intake",
                        "owner_manual_generic_override":(
                            job["stage"]=="manual_first_touch_authorized"),
                        "owner_requested_preflight_recovery_source":(
                            source_ref if preflight_redraft else None),
                        "owner_requested_deleted_first_touch_source":
                            deleted_review_source,
                        "owner_requested_grade_fit_recovery_source":(
                            grade_source_ref if grade_redraft else None),
                        "business_copy_quality_version":(
                            BUSINESS_SCOPE.VERSION if grade_redraft else None),
                        "business_scope_snapshot":scope if grade_redraft else None,
                        "inplace_quality_policy":(
                            "owner_requested_natural_commercial_v6"
                            if inplace_natural else
                            "owner_requested_grade_evidence_confidence_v2"
                            if inplace_redraft else None),
                        "inplace_natural_quality_revision":(
                            "owner_requested_second_inplace_natural_rewrite"
                            if inplace_natural else None),
                        "grounded_copy_evidence":rejection_info.get("grounded_copy_evidence") or {},
                        "buyer_product_decision":rejection_info.get("buyer_product_decision") or None,
                        "buyer_product_provider_strategy":rejection_info.get(
                            "buyer_product_provider_strategy"),
                        "provider_research":rejection_info.get("provider_research"),
                        "provider_audit":rejection_info.get("provider_audit"),
                        "commercial_writing_review":rejection_info.get(
                            "commercial_writing_review"),
                        "product_purchase_unverified":True},
        }
        fresh, geo_blocked = _maybe_persist_inferred_customer_geo(
            conn, cid, fresh, current, rejection_info.get("provider_research")
        )
        if geo_blocked:
            conn.rollback()
            _mark(conn, cid, "needs_human", "inferred_country_suppressed", contact["id"])
            conn.commit()
            return {"ok": True, "action": "needs_human", "reason": "inferred_country_suppressed", "sent": False}
        result=AWS._create_email_draft(
            conn,{**fresh,"excluded":0,"status":"待开发"},current,
            tid,current["id"],"not_contacted",draft,
            actor="lanjing_intake_trial_worker",
            reuse_review_id=(inplace_ref if inplace_redraft else None))
        if not result.get("created"):
            conn.rollback()
            if named_redraft:
                _restore_general_review(conn,cid,named_old_ref,
                                        "canonical_new_person_draft_failed")
                conn.commit()
                return {"ok":True,"action":"awaiting_approval","sent":False}
            _mark(conn,cid,"needs_human" if expired
                  else "retry","canonical_draft_guard:"+str(result.get("blocked")),contact["id"])
            conn.commit()
            return {"ok":True,"action":"retry","reason":"canonical_draft_guard","sent":False}
        mail=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",(result["outbox_id"],)).fetchone())
        # An employee-owned mail requires the actual CRM connection to
        # validate the account's frozen personal signature. The Alex-only
        # call path used to omit it, causing correct Iris draft proposals
        # to be rolled back as if the signature were missing.
        errors=(FIRST.approval_errors(conn,mail)+
                EOS.outbound_closing_errors(mail,conn=conn)+
                EOS.mandatory_ai_source_errors(mail,conn))
        if errors or EOS.compute_content_hash(mail)!=mail["content_hash"]:
            conn.rollback()
            if named_redraft:
                _restore_general_review(conn,cid,named_old_ref,
                                        "new_personal_approval_gates_failed")
                conn.commit()
                return {"ok":True,"action":"awaiting_approval","sent":False}
            _mark(conn,cid,"needs_human","draft_approval_gate:"+",".join(errors),contact["id"])
            conn.commit()
            return {"ok":True,"action":"needs_human","reason":"draft_approval_gate","sent":False}
        _complete_trial_draft(conn,cid,contact["id"],result["outbox_id"],manually_authorized)
        if named_redraft:
            if prior_named_task:
                conn.execute(
                    """UPDATE tasks SET status='done',
                       processing_state='superseded_by_personal_first_touch',
                       note=COALESCE(note,'')||?,updated_at=?
                       WHERE id=? AND customer_id=? AND status='open'
                         AND task_type='first_touch'""",
                    ("\n旧通用邮箱待审批草稿 "+named_old_ref+
                     " 因优先具名联系人，由新邮件 "+result["outbox_id"]+
                     " 替代；旧稿从未发送。",now_str(),prior_named_task,cid))
            SV.log_change(
                conn,"crm_intake_trial_jobs",cid,
                "named_person_first_priority_replaced",
                named_old_ref,result["outbox_id"],
                reason="正式Worker已独立核验具名收件人并创建通过审批前检查的个人首封；"
                       "旧info邮件仅被撤销，历史审计保留，二者均未发送",
                actor="lanjing_intake_trial_worker")
        if grade_redraft:
            GRADE_RECOVERY.close_previous_task(
                conn,cid,prior_grade_task_id,grade_source_ref,result["outbox_id"])
        if preflight_redraft:
            # Close the superseded first-touch task ONLY after a new,
            # independently validated AI Provider draft is committed.
            old=conn.execute(
                """SELECT old_value FROM change_log
                   WHERE entity='crm_intake_trial_jobs' AND entity_id=?
                     AND field=? ORDER BY id DESC LIMIT 1""",
                (cid,PREFLIGHT_RECOVERY.AUDIT_FIELD),
            ).fetchone()
            if not old:raise RuntimeError("missing_signed_redraft_source_audit")
            previous=conn.execute(
                """SELECT task_id FROM email_outbox
                   WHERE id=? AND customer_id=? AND status='failed'""",
                (old["old_value"],cid),
            ).fetchone()
            if not previous:raise RuntimeError("missing_signed_redraft_source_mail")
            prior_task=conn.execute(
                """UPDATE tasks SET status='done',
                       processing_state='preflight_replaced_by_new_review',
                       note=COALESCE(note,'')||?,updated_at=?
                   WHERE id=? AND customer_id=? AND status='open'
                     AND task_type='first_touch'""",
                ("\n原邮件发送前被4193拒绝（SMTP未调用）；"
                 "新的AI首封审核邮件 "+result["outbox_id"]+
                 " 已生成，原编号禁止重发。",now_str(),
                 previous["task_id"],cid),
            ).rowcount
            if prior_task!=1:raise RuntimeError("preflight_redraft_old_task_changed")
            SV.log_change(
                conn,"tasks",previous["task_id"],
                "processing_state","awaiting_scheduled_send",
                "preflight_replaced_by_new_review",
                reason=("已核验4193发送前失败；新AI首封 "+
                        result["outbox_id"]+" 仅待本人审批，不发送"),
                actor=PREFLIGHT_RECOVERY.ACTOR)
        conn.commit()
        return {"ok":True,"action":"draft_waiting_approval",
                "customer_id":cid,"outbox_id":result["outbox_id"],
                "sent":False,"approved":False}
    except Exception as exc:
        conn.rollback()
        try:
            if "cid" in locals():
                if "named_redraft" in locals() and named_redraft:
                    _restore_general_review(
                        conn,cid,named_old_ref,"internal_error:"+type(exc).__name__)
                else:
                    _mark(conn,cid,"needs_human",
                          "internal_error:"+type(exc).__name__)
                conn.commit()
        except Exception:
            conn.rollback()
        return {"ok":True,"action":"error",
                "error":f"{type(exc).__name__}: {exc}"[:250],
                "sent":False,"approved":False}
    finally:
        conn.close()


def run_batch(*,limit=1):
    import release_drain as DRAIN
    results=[]
    for _ in range(max(1,min(int(limit),4))):
        if DRAIN.bg_holding("crm"):
            break
        result=run_once()
        results.append(result)
        if result.get("action") in ("idle","wrong_company","error","provider_quota_wait"):
            break
    return {"ok":True,"results":results,
            "processed":sum(x.get("action") not in ("idle","wrong_company","provider_quota_wait")
                            for x in results),
            "drafts_created":sum(x.get("action")=="draft_waiting_approval"
                                 for x in results),
            "sent":False,"approved":False}
