"""QuickEmailVerification deliverability gate for Lanjing AI email drafting.

Checking SMTP MX alone is not proof of an individual mailbox. This service
is deliberately separate from the contact evidence/priority hierarchy,
human approval, and the 4193 send queue.

Provider calls happen ONLY in run_background(), never inside a long-lived
sales-worker transaction or after a paid AI-writing call.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "qev-bounded-technical-retry-v5"
ENDPOINT = "https://api.quickemailverification.com/v1/verify"
KEY_ENV = "CRM_QEV_API_KEY"
TZ = ZoneInfo("Asia/Shanghai")
EMAIL_PATTERN = re.compile(r"^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$")
MAX_CALLS_PER_DAY = 100  # User-approved CRM cap; actual provider quota remains authoritative.


def _now():
    return datetime.now(TZ)


MAX_TECHNICAL_ATTEMPTS = 3
TECHNICAL_RETRY_MINUTES = 15
TRANSIENT_REASONS = frozenset({"api_timeout", "api_network_error", "network_or_timeout", "http_408", "http_429", "http_500", "http_502", "http_503", "http_504"})
QUOTA_REASONS = frozenset({"http_402"})


def _retry_due(reason, stamp):
    t=datetime.fromisoformat(stamp)
    if reason in QUOTA_REASONS:
        t=(t+timedelta(days=1)).replace(hour=0,minute=5,second=0,microsecond=0)
    else:
        t+=timedelta(minutes=TECHNICAL_RETRY_MINUTES)
    return t.strftime("%Y-%m-%d %H:%M:%S")


def attempt_policy(conn, email, row=None):
    """Immutable attempts determine eligibility, not mutable cache counters.

    Only completed, explicitly transient failures may be retried. A lost
    in-flight response or a real mailbox verdict never becomes a new call.
    Quota rejection has its own daily wait, not a technical failure strike.
    """
    if row is None:
        row=conn.execute("SELECT * FROM crm_qev_verifications WHERE email=?",(email,)).fetchone()
    attempts=conn.execute("""SELECT a.result,a.reason,a.requested_at,a.status_code,
        e.provider_verdict,e.technical_error,e.completed_at FROM crm_qev_api_audit a
        LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id WHERE a.email=? ORDER BY a.id""",(email,)).fetchall()
    if not attempts:return {"has_attempt":False,"retryable":False,"due":None,"technical_attempts":0}
    technical=sum(a['reason'] in TRANSIENT_REASONS for a in attempts)
    retryable=bool(row and row['verdict'] is None and row['status'] in ('retry','queued','mx_checking','mx_retry')
        and technical<MAX_TECHNICAL_ATTEMPTS and all(a['result']=='retry' and a['reason'] in TRANSIENT_REASONS|QUOTA_REASONS
        and not a['provider_verdict'] and (not a['technical_error'] or a['technical_error']==a['reason']) for a in attempts))
    last=attempts[-1]
    due=_retry_due(last['reason'],last['completed_at'] or last['requested_at']) if retryable else None
    if due and row['next_due_at']:due=max(due,row['next_due_at'])
    return {"has_attempt":True,"retryable":retryable,"due":due,"technical_attempts":technical}


def _provider_pause(conn, stamp):
    # A concurrent successful request cannot erase another request's explicit
    # quota/rate-limit response. Keep the longest active provider pause.
    pauses=[]
    for reason in ('http_402','http_429'):
        last=conn.execute("""SELECT a.requested_at,e.completed_at FROM crm_qev_api_audit a
            LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id
            WHERE a.result='retry' AND a.reason=? ORDER BY a.id DESC LIMIT 1""",(reason,)).fetchone()
        if last:
            due=_retry_due(reason,last['completed_at'] or last['requested_at'])
            if due>stamp:pauses.append(due)
    return max(pauses) if pauses else None


def _current_retry_relevant(conn, addr):
    # In production, legacy retry revival must still refer to an active exact
    # recipient. Bare isolated verification fixtures have no CRM tables.
    tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'contacts','customers'}<=tables:return True
    contact=conn.execute("""SELECT 1 FROM contacts co JOIN customers c ON c.id=co.customer_id
        WHERE lower(trim(co.email))=? AND COALESCE(co.is_do_not_send,0)=0
        AND COALESCE(co.verify_result,'') NOT IN ('\u9000\u4fe1','\u5c01\u7981','\u65e0MX','\u8bed\u6cd5\u975e\u6cd5') AND COALESCE(c.merged_into,'')=''
        AND COALESCE(c.excluded,0)=0 LIMIT 1""",(addr,)).fetchone()
    if contact:return True
    if 'crm_intake_trial_jobs' in tables:
        from customer_intake import HOLD
        if conn.execute("""SELECT 1 FROM crm_intake_trial_jobs j JOIN contacts co ON co.id=j.contact_id
            JOIN customers c ON c.id=j.customer_id AND c.id=co.customer_id
            WHERE lower(trim(co.email))=? AND COALESCE(co.is_do_not_send,0)=0
            AND COALESCE(co.verify_result,'') NOT IN ('\u9000\u4fe1','\u5c01\u7981','\u65e0MX','\u8bed\u6cd5\u975e\u6cd5')
            AND c.exclude_reason=? AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL
            AND (j.stage IN ('qev_wait','qev_evidence_review') OR (j.stage IN ('needs_human','retry') AND j.last_error LIKE 'copy_generation:qev_%')) LIMIT 1""",(addr,HOLD)).fetchone():return True
    return False


def normalize(email):
    address = str(email or "").strip().lower()
    if len(address) > 320 or not EMAIL_PATTERN.fullmatch(address):
        return ""
    return address


def explicitly_invalid(conn,email,*,repository=None):
    """Read-only exact-address QEV Invalid check for human approval gates.

    A third-party invalid verdict alone never permanently marks a person
    do-not-contact. But do not knowingly approve its currently blocked
    address until the person supplies a correction/new verification proof.
    """
    addr=normalize(email)
    if not addr:return False
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not store.available("crm_qev_verifications"):return False
    row=store.qev(addr)
    return bool(row and row["verdict"]=="invalid")


def configured():
    return bool(str(os.environ.get(KEY_ENV) or "").strip())


def required():
    """Production switch: explicitly enabled only for Lanjing email writers.

    Synthetic unit fixtures and unrelated historical Luoke/WhatsApp channels
    remain untouched. The production service exports the switch as 1.
    """
    if os.environ.get("CRM_QEV_REQUIRE_BEFORE_AI")!="1":
        return False
    import company_runtime_scope as SCOPE
    return SCOPE.active_company()=="LANJING"


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_qev_verifications(
        email TEXT PRIMARY KEY COLLATE NOCASE,
        status TEXT NOT NULL,
        verdict TEXT,
        reason TEXT,
        safe_to_send INTEGER,
        accept_all INTEGER,
        role_email INTEGER,
        disposable INTEGER,
        suggestion TEXT,
        checked_at TEXT,
        valid_until TEXT,
        next_due_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_qev_api_audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        result TEXT,
        reason TEXT,
        status_code INTEGER,
        charged_candidate INTEGER NOT NULL DEFAULT 1
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_qev_pending
                 ON crm_qev_verifications(status,next_due_at)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_qev_daily
                 ON crm_qev_api_audit(requested_at)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_qev_audit_email ON crm_qev_api_audit(email)")
    # Immutable per-attempt provider fields, separate from mutable address cache.
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_qev_api_evidence(
        audit_id INTEGER PRIMARY KEY REFERENCES crm_qev_api_audit(id),
        provider_verdict TEXT, safe_to_send INTEGER, accept_all INTEGER,
        role_email INTEGER, disposable INTEGER, provider_reason TEXT,
        technical_error TEXT, completed_at TEXT NOT NULL
    )""")
    # MX is a domain-level fact, not an address-level mailbox verdict.
    # Share it across multiple buyer addresses under the same domain.
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_qev_mx_domains(
        domain TEXT PRIMARY KEY COLLATE NOCASE,
        mx_status TEXT NOT NULL,
        record_count INTEGER NOT NULL DEFAULT 0,
        checked_at TEXT NOT NULL,
        valid_until TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_qev_mx_audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL,
        domain TEXT NOT NULL,
        checked_at TEXT NOT NULL,
        mx_status TEXT NOT NULL,
        source TEXT NOT NULL,
        provider_skipped INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_qev_mx_audit_date
                   ON crm_qev_mx_audit(checked_at)""")


def _mx_lookup(email):
    """Reuse canonical CRM DNS MX validation; no SMTP probe.

    A domain with no MX (including explicit null MX) is NOT eligible for a
    paid QEV lookup. SERVFAIL/timeout/error is INCONCLUSIVE, never Invalid.
    """
    import emailcheck as EC
    answer=EC.check(email,check_mx=True)
    if not answer.get("syntax_ok") or answer.get("is_placeholder"):
        return "none", 0
    state=str(answer.get("mx_status") or "").strip().lower()
    if state=="ok" and answer.get("result")=="通过":
        records=answer.get("mx_records") or []
        # A positive flag without an actual mail-exchanger hostname is
        # inconclusive; do not use a paid API credit on such a response.
        return ("ok",len(records)) if records else ("error",0)
    if state=="none":
        return "none",0
    return "error",0


def _mx_before_api(conn,email,*,resolver=None):
    domain=email.rsplit("@",1)[-1]
    now=_now()
    stamp=now.strftime("%Y-%m-%d %H:%M:%S")
    cached=conn.execute(
        """SELECT mx_status,record_count FROM crm_qev_mx_domains
           WHERE domain=? AND valid_until>?""",(domain,stamp)).fetchone()
    if cached:
        state,count=cached["mx_status"],int(cached["record_count"])
        source="cached"
        if state=="ok" and count<1:
            state="error"
    else:
        source="dns"
        try:
            state,count=(resolver or _mx_lookup)(email)
        except Exception:
            # DNS subprocess/resolver failure cannot be evidence of
            # nonexistent email or justify burning a provider credit.
            state,count="error",0
        if state not in ("ok","none","error"):
            state,count="error",0
        count=max(0,int(count or 0))
        if state=="ok" and not count:
            state="error"
        ttl=(timedelta(hours=24) if state=="ok" else
             timedelta(hours=6) if state=="none" else
             timedelta(minutes=15))
        expiry=(now+ttl).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""INSERT INTO crm_qev_mx_domains
            (domain,mx_status,record_count,checked_at,valid_until)
            VALUES(?,?,?,?,?)
            ON CONFLICT(domain) DO UPDATE SET
              mx_status=excluded.mx_status,
              record_count=excluded.record_count,
              checked_at=excluded.checked_at,
              valid_until=excluded.valid_until""",
            (domain,state,count,stamp,expiry))
    conn.execute("""INSERT INTO crm_qev_mx_audit
        (email,domain,checked_at,mx_status,source,provider_skipped)
        VALUES(?,?,?,?,?,?)""",
        (email,domain,stamp,state,source,int(state!="ok")))
    return state


def _bool(value):
    if isinstance(value,bool):return value
    if isinstance(value,str):return value.strip().lower()=="true"
    return bool(value) if value is not None else False


def _flag(value):
    if value is True or value==1 or isinstance(value,str) and value.strip().lower()=="true":return 1
    if value is False or value==0 or isinstance(value,str) and value.strip().lower()=="false":return 0
    return None

def _fresh(row, now):
    # Completed address-level verdict is retained indefinitely. Its age is
    # visible, but does not by itself authorize another paid call.
    return bool(row and row["checked_at"] and (row["verdict"] in ("valid","invalid","unknown") or
                (row["valid_until"] and row["valid_until"] > now)))


def _contact_evidence(conn,email,customer_id=None,contact_id=None,*,repository=None):
    """Exact current CRM address and first-party/card evidence, not MX alone."""
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    try:
        rows=store.exact_contacts(normalize(email),customer_id,contact_id)
        if len(rows)!=1:return None,"contact_missing_or_ambiguous"
        c=dict(rows[0])
    except sqlite3.Error:return None,"contact_evidence_unavailable"
    if c.get("is_do_not_send") or c.get("verify_result") in {"退信","无MX","语法非法","封禁"}:
        return c,"contact_restricted"
    if c.get("verify_result")!="通过" or c.get("email_mx")!=1 or not c.get("verified_at"):
        return c,"contact_technical_verification_pending"
    source=str(c.get("source") or "")
    if store.dialect=="postgresql" and source.startswith(("Customer Intake business card:","External Agent API:")):
        return c,"card_evidence_not_ported"
    notes=str(c.get("notes") or "")
    verify=str(c.get("verify_note") or "")
    if source.startswith(("Agent官网研究:","Prospect Discovery / company_")):
        excerpt=re.search(r"(?:页面摘录：|Source excerpt: )(.*?)(?:\n| / Prospect confidence:|$)",notes,re.S)
        if excerpt and re.search(r"(?<![\w@.+-])"+re.escape(normalize(email))+r"(?![\w@.-])",excerpt.group(1),re.I):
            return c,"official_exact_address"
        # Existing explicit independent verification record, not a generic
        # source URL or an unverified external agent's assertion.
        if ("官网独立复核确认公开了相同邮箱" in notes and "官网来源 + 独立 MX 通过" in verify
                or "personal email printed in official profile" in verify and "current_first_party" in verify):
            return c,"official_independent_exact_verification"
    # Reuse the immutable accepted first-party source when the formal
    # contact's shortened notes omit the excerpt. MX alone is insufficient.
    try:
        if store.linked_official_contact(c["customer_id"],c):
            return c,"official_exact_address"
    except (sqlite3.Error,KeyError,ValueError,TypeError,AttributeError):pass
    try:
        if store.contact_reply(c["customer_id"],normalize(email)):
            return c,"actual_customer_reply"
    except sqlite3.Error:pass
    try:
        if store.original_card(c["customer_id"],c):
            return c,"original_card"
    except (sqlite3.Error,ValueError,KeyError,TypeError):pass
    return c,"exact_address_evidence_missing"

def historical_reachability(conn,email,*,customer_id=None,repository=None):
    """Exact-address observed correspondence, NOT a QEV vendor verdict.
    SMTP accepted without later failure is operational evidence, not proof of
    inbox delivery. Never override a later negative delivery event.
    """
    addr=normalize(email)
    if not addr:return None
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    try:
        tables=store.tables(("email_outbox","email_inbound","email_bounces","email_temporary_delivery_failures"))
        positive=[]
        if "email_outbox" in tables:
            row=store.positive_sent(addr,customer_id)
            if row:positive.append((row["sent_at"],"smtp_accepted_no_observed_bounce" if row["delivery_status"]=="smtp_accepted_all" else "provider_delivered",row["id"]))
        if "email_inbound" in tables:
            row=store.positive_reply(addr,customer_id)
            if row:positive.append((row["received_at_bj"],"actual_customer_reply",row["id"]))
        if not positive:return None
        at,source,ref=max(positive)
        for table in ("email_bounces","email_temporary_delivery_failures","email_outbox"):
            if table in tables and store.later_negative(table,addr,at):return None
        return {"allowed":True,"reason":"historical_email_reachable","risk_level":"historical_reachability","evidence":source,"evidence_id":ref,"checked_at":at,"provider_called":False}
    except sqlite3.Error:
        return None


def _mark_historical(conn,addr,proof):
    # Preserve paid result and immutable audit; the historic status is only
    # used for a never-paid address. No fabricated safe_to_send/verdict.
    now=_now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("""INSERT INTO crm_qev_verifications(email,status,reason,checked_at,updated_at)
        VALUES(?,'historical_reachable',?,?,?)
        ON CONFLICT(email) DO UPDATE SET status='historical_reachable',
        reason=excluded.reason,checked_at=excluded.checked_at,next_due_at=NULL,
        updated_at=excluded.updated_at
        WHERE crm_qev_verifications.verdict IS NULL
        AND crm_qev_verifications.status<>'verifying'
        AND NOT EXISTS(SELECT 1 FROM crm_qev_api_audit WHERE email=excluded.email)
        AND (crm_qev_verifications.status<>'historical_reachable'
             OR IFNULL(crm_qev_verifications.reason,'')<>excluded.reason)""",
        (addr,proof["evidence"]+":"+proof["evidence_id"],proof["checked_at"],now))


def contrary_delivery_evidence(conn,row,email,*,customer_id=None,repository=None):
    """A prior vendor Valid is not permission to ignore a later real DSN.
    No paid retry, no rewriting provider verdicts, no permanent DNC here.
    """
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    addr=normalize(email)
    if not addr:return None
    pending=store.pending_signed_bounce(addr,customer_id)
    if pending:return {"allowed":False,"reason":"signed_bounce_pending_review",**pending}
    if not row or not row["checked_at"] or row["verdict"] not in ("valid","unknown"):return None
    at=row["checked_at"]
    if store.available("email_inbound"):
        reply=store.positive_reply(addr,customer_id)
        if reply and reply["received_at_bj"]>at:at=reply["received_at_bj"]
    if store.later_permanent_failure(addr,at):
        return {"allowed":False,"reason":"qev_later_delivery_failure_requires_review"}
    return None


def assess_cached(conn,row,email,*,customer_id=None,contact_id=None,now=None,repository=None):
    """QEV transport risk only; existing independent business route/approval
    policies remain authoritative, including sales-desk prohibition."""
    stamp=now or _now().strftime("%Y-%m-%d %H:%M:%S")
    from temporary_delivery_policy import cooldown
    temporary=cooldown(conn,normalize(email),stamp,repository=repository)
    if temporary:return {"allowed":False,**temporary}
    if row and row["verdict"]=="invalid":return {"allowed":False,"reason":"qev_blocked"}
    contrary=contrary_delivery_evidence(conn,row,email,customer_id=customer_id,repository=repository)
    if contrary:return contrary
    history=historical_reachability(conn,email,customer_id=customer_id,repository=repository)
    if history:return history
    if not _fresh(row,stamp):return {"allowed":False,"reason":"qev_verification_pending"}
    r=dict(row)
    if r.get("status") in {"mx_blocked","mx_retry","queued","retry","verifying","mx_checking"}:
        return {"allowed":False,"reason":"qev_"+r["status"]}
    flags={k:r.get(k) for k in ("verdict","safe_to_send","accept_all","role_email","disposable")}
    def result(allowed,reason,**kw):
        return {"allowed":allowed,"reason":reason,**flags,**kw}
    if r["verdict"]=="invalid":return result(False,"qev_blocked")
    if r["verdict"]!="valid":return result(False,"qev_uncertain")
    if r.get("disposable")!=0:return result(False,"qev_uncertain",risk_reason="disposable_or_unknown_flag")
    if r.get("safe_to_send")==1 and r.get("accept_all")==0:
        return result(True,None,risk_level="safe")
    if r.get("accept_all")!=1 and r.get("role_email")!=1:
        return result(False,"qev_uncertain",risk_reason="unexplained_provider_risk")
    c,evidence=_contact_evidence(conn,email,customer_id,contact_id,repository=repository)
    if evidence=="original_card" and r.get("accept_all")==1 and r.get("safe_to_send")!=1:
        # The card identifies a route, not current mailbox existence. A
        # risky catch-all needs stronger evidence than card + MX alone.
        return result(False,"qev_uncertain",risk_reason="unsafe_accept_all_card_only")
    if evidence in {"original_card","official_exact_address","official_independent_exact_verification","actual_customer_reply"}:
        return result(True,None,risk_level="evidence_supported",evidence=evidence)
    return result(False,"qev_uncertain",risk_reason=evidence)

def gate(conn, email, *, customer_id=None, contact_id=None, lane="email"):
    """Never calls provider/AI. Queue new addresses and wait for bounded technical retries, fail closed.

    Enqueueing is idempotent; the autonomous QEV worker will perform the
    external check with its own brief transaction outside the AI-writing
    worker. A changed To address always requires its OWN new verdict.
    """
    if not required():
        return {"allowed":True,"reason":"qev_not_enabled_for_company",
                "provider_called":False}
    addr=normalize(email)
    if not addr:
        return {"allowed":False,"reason":"qev_email_syntax_invalid",
                "provider_called":False}
    from temporary_delivery_policy import cooldown
    wait=cooldown(conn,addr)
    if wait:return {"allowed":False,"provider_called":False,**wait}
    ensure_schema(conn)
    now=_now().strftime("%Y-%m-%d %H:%M:%S")
    row=conn.execute("SELECT * FROM crm_qev_verifications WHERE email=?",
                     (addr,)).fetchone()
    if row and row["verdict"]=="invalid":
        return {"allowed":False,"reason":"qev_blocked","provider_called":False}
    contrary=contrary_delivery_evidence(conn,row,addr,customer_id=customer_id)
    if contrary:return {**contrary,"provider_called":False}
    proof=historical_reachability(conn,addr,customer_id=customer_id)
    if proof:
        if not row or (row["verdict"] is None and row["status"]!="verifying"):
            import qev_durable_intents as INTENTS
            INTENTS.remember(conn,addr,customer_id,contact_id)
            _mark_historical(conn,addr,proof)
        return proof
    if row and row["status"]=="historical_reachable":
        # A once-reachable address with new contrary evidence is not a
        # never-seen mailbox. Require contact review rather than paid retry.
        return {"allowed":False,"reason":"historical_reachability_requires_review","provider_called":False}
    if _fresh(row,now):
        result=assess_cached(conn,row,addr,customer_id=customer_id,contact_id=contact_id,now=now)
        return {**result,"checked_at":row["checked_at"],"valid_until":row["valid_until"],"provider_called":False}
    if row and row["status"]=="verifying":
        return {"allowed":False,"reason":"qev_verification_running",
                "provider_called":False}
    policy=attempt_policy(conn,addr,row)
    if policy["has_attempt"]:
        if policy["retryable"]:
            return {"allowed":False,"reason":"qev_verification_pending","provider_called":False,
                    "next_due_at":policy["due"],"technical_attempts":policy["technical_attempts"]}
        return {"allowed":False,"reason":"qev_attempt_recorded_manual_review","provider_called":False}
    if row and row["status"] in ("queued","retry") and (
            not row["next_due_at"] or row["next_due_at"]>=now):
        return {"allowed":False,
                "reason":"qev_api_key_missing" if not configured()
                         else "qev_verification_pending",
                "provider_called":False}
    if row and row["status"]=="mx_checking":
        return {"allowed":False,"reason":"qev_mx_check_running",
                "provider_called":False}
    if row and row["status"]=="mx_retry" and (
            row["next_due_at"] and row["next_due_at"]>now):
        return {"allowed":False,"reason":"qev_mx_retry",
                "provider_called":False}
    # This intent survives a rollback of the caller's draft transaction.
    # The independent worker revalidates the contact before materializing it.
    import qev_durable_intents as INTENTS
    INTENTS.remember(conn,addr,customer_id,contact_id)
    if row:
        conn.execute("""UPDATE crm_qev_verifications
            SET status='queued',next_due_at=?,updated_at=?
            WHERE email=?""",(now,now,addr))
    else:
        conn.execute("""INSERT INTO crm_qev_verifications
            (email,status,next_due_at,updated_at)
            VALUES(?,'queued',?,?)""",(addr,now,now))
    # No do-not-contact flag and no guessed deliverability status.
    return {"allowed":False,
            "reason":"qev_api_key_missing" if not configured()
                     else "qev_verification_pending",
            "provider_called":False}


def require(conn,email,*,customer_id=None,contact_id=None,lane="email"):
    result=gate(conn,email,customer_id=customer_id,
                contact_id=contact_id,lane=lane)
    if result["allowed"]:return result
    raise VerificationBlocked(result["reason"])


class VerificationBlocked(Exception):
    pass


def require_provider_context(task_name, context):
    """Last-chance gate immediately before an actual AI-writing transport.

    Defends against older direct AIP callers that bypass newer preflights.
    The provider never sees an unverified recipient; invalid/missing context
    fails closed instead of substituting a generic company email.
    """
    if not required() or task_name not in (
            "generate_initial_outreach_v1","generate_customer_followup_v1"):
        return
    data=context if isinstance(context,dict) else {}
    person=data.get("contact") or {}
    customer=data.get("customer") or data.get("prospect") or {}
    inbound=data.get("inbound") or {}
    if not isinstance(person,dict):person={}
    if not isinstance(customer,dict):customer={}
    if not isinstance(inbound,dict):inbound={}
    recipient=(person.get("email") or data.get("to_addr")
               or data.get("recipient_email") or
               data.get("recipient_address") or
               inbound.get("from_addr") or inbound.get("email"))
    if not normalize(recipient):
        raise VerificationBlocked("qev_provider_recipient_unresolved")
    # Never write or enqueue from an AI transport boundary. The upstream
    # writer may already own SQLite's BEGIN IMMEDIATE write lock, and a
    # second connection attempting DDL/INSERT would time out, strand the
    # work item and misclassify a deterministic QEV wait as WriterError.
    # Preflight queues independently; this boundary verifies a committed,
    # exact-address verdict using a read-only connection.
    import company_runtime_scope as SCOPE
    path=SCOPE.selected_db()
    conn=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",
                         uri=True,timeout=5)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        row=conn.execute(
            "SELECT * FROM crm_qev_verifications WHERE email=?",
            (normalize(recipient),)).fetchone()
        now=_now().strftime("%Y-%m-%d %H:%M:%S")
        assessment=assess_cached(conn,row,recipient,
            customer_id=customer.get("id") or data.get("customer_id"),
            contact_id=person.get("id") or data.get("contact_id"),now=now)
        if not assessment["allowed"]:
            raise VerificationBlocked("qev_provider_verification_not_passed")
    except sqlite3.Error as exc:
        raise VerificationBlocked("qev_provider_database_unavailable") from None
    finally:
        conn.close()


def _default_transport(email,key):
    # QEV's official v1 endpoint requires apikey and email query params.
    # Never log the request URL because it contains the secret key.
    query=urllib.parse.urlencode({"email":email,"apikey":key})
    request=urllib.request.Request(
        ENDPOINT+"?"+query,headers={"Accept":"application/json",
                                    "User-Agent":"LanjingCRM/QEV-1"},
        method="GET")
    with urllib.request.urlopen(request,timeout=9) as response:
        if response.status!=200:
            raise urllib.error.HTTPError(ENDPOINT,response.status,
                                         "provider status",{},None)
        body=response.read(65537)
        if len(body)>65536:raise ValueError("provider_response_too_large")
        return json.loads(body.decode("utf-8"))


def _interpret(body, email):
    if not isinstance(body,dict) or not _bool(body.get("success")):
        return "retry","provider_unsuccessful",None
    # Require an exact address match, never treat a typographical suggestion
    # as an automatically verified new contact.
    normalized=normalize(body.get("email"))
    if normalized!=email:
        return "retry","verified_email_mismatch",None
    verdict=str(body.get("result") or "").lower().strip()
    safe=_flag(body.get("safe_to_send"))
    catchall=_flag(body.get("accept_all"))
    disposable=_flag(body.get("disposable"))
    if verdict=="valid" and safe==1 and catchall==0 and disposable==0:
        status="passed"
    elif verdict=="invalid":
        status="blocked"
    elif verdict in ("valid","unknown"):
        status="uncertain"
    else:
        return "retry","unrecognized_provider_verdict",None
    return status,str(body.get("reason") or "")[:100],{
        "verdict":verdict,"safe_to_send":safe,
        "accept_all":catchall,"role_email":_flag(body.get("role")),
        "disposable":disposable,
        "suggestion":str(body.get("did_you_mean") or "")[:320]}


def status_snapshot(conn):
    ensure_schema(conn)
    today=_now().strftime("%Y-%m-%d")
    result={r["status"]:r["n"] for r in conn.execute(
        "SELECT status,count(*) AS n FROM crm_qev_verifications GROUP BY status")}
    calls=conn.execute(
        "SELECT count(*) FROM crm_qev_api_audit WHERE requested_at>=? AND requested_at<?",
        (today+" 00:00:00",(_now()+timedelta(days=1)).strftime("%Y-%m-%d")+" 00:00:00")).fetchone()[0]
    mx_skipped=conn.execute("""SELECT count(*) FROM crm_qev_mx_audit
        WHERE checked_at>=? AND provider_skipped=1""",
        (today+" 00:00:00",)).fetchone()[0]
    stats={k:0 for k in ("valid","invalid","unknown","technical_failure","in_flight","legacy_unresolved","safe","valid_risk")}
    for a in conn.execute("""SELECT a.*,e.provider_verdict,e.safe_to_send AS raw_safe,
        e.accept_all AS raw_catchall,e.disposable AS raw_disposable,e.technical_error,
        e.audit_id AS evidence_id,v.verdict AS cached_verdict,v.safe_to_send AS cached_safe,
        v.accept_all AS cached_catchall,v.disposable AS cached_disposable,v.status AS cached_status,
        (SELECT count(*) FROM crm_qev_api_audit b WHERE b.email=a.email) AS attempts
        FROM crm_qev_api_audit a LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id
        LEFT JOIN crm_qev_verifications v ON v.email=a.email
        WHERE a.requested_at>=? AND a.requested_at<?""",
        (today+" 00:00:00",(_now()+timedelta(days=1)).strftime("%Y-%m-%d")+" 00:00:00")):
        if a["result"]=="in_flight":stats["in_flight"]+=1;continue
        if a["result"]=="retry" or a["technical_error"]:stats["technical_failure"]+=1;continue
        verdict=a["provider_verdict"]
        safe,catchall,disposable=a["raw_safe"],a["raw_catchall"],a["raw_disposable"]
        if not a["evidence_id"] and a["attempts"]==1 and a["result"]==a["cached_status"]:
            verdict=a["cached_verdict"];safe=a["cached_safe"];catchall=a["cached_catchall"];disposable=a["cached_disposable"]
        if verdict not in ("valid","invalid","unknown"):
            stats["legacy_unresolved"]+=1;continue
        stats[verdict]+=1
        if verdict=="valid":stats["safe" if safe==1 and catchall==0 and disposable==0 else "valid_risk"]+=1
    from qev_delivery_policy import outcome_stats
    has_mail=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='email_outbox'").fetchone()
    comparison=outcome_stats(conn) if has_mail else {}
    return {"provider":"QuickEmailVerification","version":VERSION,
            "delivery_comparison":comparison,
            "key_configured":configured(),"daily_limit":MAX_CALLS_PER_DAY,
            "api_calls_today":calls,"mx_rejected_before_api_today":mx_skipped,
            "technical_retry_max_attempts":MAX_TECHNICAL_ATTEMPTS,"technical_retry_delay_minutes":TECHNICAL_RETRY_MINUTES,
            "today_results":stats,"today_timezone":"Asia/Shanghai","counts":result}


def _attempt_evidence(conn,audit_id):
    try:
        return conn.execute("""SELECT provider_verdict,safe_to_send,accept_all,
            role_email,disposable,provider_reason,technical_error,completed_at
            FROM crm_qev_api_evidence WHERE audit_id=?""",(audit_id,)).fetchone()
    except sqlite3.OperationalError:return None

def enrich_contact_verifications(conn, contacts, *, history_limit=8):
    """Attach a read-only QEV badge and audit to CURRENT contact addresses.

    MX-only contact.verify_result is deliberately untouched; the two checks
    are not equivalent. Audit is keyed by exact recipient, never merely by
    domain or by a similarly named person. Address changes do not inherit
    an earlier address's 'passed' result.
    """
    result=[dict(contact) for contact in contacts]
    tables={r[0] for r in conn.execute(
        """SELECT name FROM sqlite_master WHERE type='table'
           AND name IN ('crm_qev_verifications','crm_qev_api_audit',
                        'crm_qev_mx_audit')""")}
    if "crm_qev_verifications" not in tables:
        return result
    now=_now().strftime("%Y-%m-%d %H:%M:%S")
    max_history=max(1,min(int(history_limit),15))
    cache={}
    for contact in result:
        addr=normalize(contact.get("email"))
        if not addr:
            continue
        if addr not in cache:
            row=conn.execute(
                """SELECT status,verdict,reason,safe_to_send,accept_all,
                          role_email,disposable,suggestion,checked_at,
                          valid_until,next_due_at,attempts,last_error,
                          updated_at
                   FROM crm_qev_verifications WHERE email=?""",
                (addr,)).fetchone()
            if row is None:
                proof=historical_reachability(conn,addr,customer_id=contact.get("customer_id"))
                cache[addr]=({"status":"historical_reachable","verdict":None,"provider":"CRM 历史邮件证据",
                    "email":addr,"checked_at":proof["checked_at"],"reason":proof["evidence"],
                    "history":[],"is_fresh":True,"attempts":0} if proof else None)
            else:
                snapshot=dict(row)
                snapshot["provider"]="QuickEmailVerification"
                snapshot["email"]=addr
                snapshot["is_fresh"]=_fresh(row,now)
                # Eligibility is contact-specific; do not cache the decision
                # across contacts that happen to share an address.
                # Only recorded API calls are called API verifications.
                # MX and DNS failures must NEVER be labeled 'API invalid'.
                audit=[]
                if "crm_qev_api_audit" in tables:
                    audit.extend({
                        "stage":"api","provider":"QuickEmailVerification",
                        "at":r["requested_at"],"result":r["result"],
                        "reason":r["reason"],"status_code":r["status_code"],
                        "api_call_reserved":bool(r["charged_candidate"]),
                        **(dict(ev) if (ev:=_attempt_evidence(conn,r["id"])) else {})
                    } for r in conn.execute(
                        """SELECT id,requested_at,result,reason,status_code,
                                  charged_candidate
                           FROM crm_qev_api_audit
                           WHERE email=?
                           ORDER BY id DESC LIMIT ?""",
                        (addr,max_history)))
                if "crm_qev_mx_audit" in tables:
                    audit.extend({
                        "stage":"mx","provider":"CRM DNS MX",
                        "at":r["checked_at"],"result":r["mx_status"],
                        "reason":("QEV 未调用" if r["provider_skipped"]
                                  else "MX 通过，可以进入 QEV"),
                        "source":r["source"],
                        "api_call_reserved":False
                    } for r in conn.execute(
                        """SELECT checked_at,mx_status,source,provider_skipped
                           FROM crm_qev_mx_audit
                           WHERE email=? ORDER BY id DESC LIMIT ?""",
                        (addr,max_history)))
                snapshot["history"]=sorted(
                    audit,key=lambda a:a["at"] or "",reverse=True
                )[:max_history]
                cache[addr]=snapshot
        if cache[addr] is not None:
            snapshot=dict(cache[addr])
            assessment=assess_cached(conn,snapshot,addr,customer_id=contact.get("customer_id"),
                                      contact_id=contact.get("id"),now=now)
            snapshot["passed_for_ai"]=assessment["allowed"]
            snapshot["risk_assessment"]=assessment
            if assessment.get("reason")=="historical_email_reachable":
                snapshot["historical_reachable"]=True
                snapshot["reachability_source"]=assessment["evidence"]
                if snapshot.get("status")=="historical_reachable":
                    snapshot["provider"]="CRM 历史邮件证据"
                    snapshot["is_fresh"]=True
            # This is an independent business-purpose annotation, not a
            # changed vendor verdict or authorization for customer replies.
            import lanjing_contact_priority as PURPOSE
            snapshot["proactive_business_route_prohibited"]=(
                PURPOSE.classification(contact) in {"sales_department","unsuitable"})
            contact["qev_verification"]=snapshot
    return result


def seed_existing_pending(conn, *,limit=30):
    """Prime verifications for review/rewrite without generating any AI copy.

    These are already-human-review emails; seeding does NOT mutate them,
    authorize sending, change contact priority or assume the draft will be
    approved. It lets an explicit AI rewrite reuse a prechecked recipient.
    """
    if not required():
        return 0
    ensure_schema(conn)
    tables={r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('customers','email_outbox')")}
    if tables!={"customers","email_outbox"}:
        return 0
    addresses=conn.execute(
        """SELECT DISTINCT lower(trim(e.to_addr)) AS recipient
           FROM email_outbox e
           JOIN customers c ON c.id=e.customer_id
           WHERE e.status IN ('draft','awaiting_approval','approved','scheduled')
             AND e.sent_at IS NULL
             AND e.review_held_at IS NULL
             AND c.excluded=0 AND c.merged_into IS NULL
             AND e.to_addr IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM crm_qev_api_audit a WHERE a.email=lower(trim(e.to_addr)))
             AND NOT EXISTS (SELECT 1 FROM crm_qev_verifications v WHERE v.email=lower(trim(e.to_addr)))
           ORDER BY CASE WHEN e.status='scheduled' THEN 0 ELSE 1 END,e.send_at_beijing,e.updated_at DESC LIMIT ?""",(min(int(limit),50),)
    ).fetchall()
    created=0
    for row in addresses:
        address=normalize(row["recipient"])
        if not address:
            continue
        before=conn.execute(
            "SELECT status FROM crm_qev_verifications WHERE email=?",
            (address,)).fetchone()
        gate(conn,address,lane="existing_review_preverification")
        if not before:
            created+=1
    return created


def run_background(*,limit=4,transport=None,mx_resolver=None,
                   only_email=None):
    """Independent budgeted provider worker; no AI inference or SMTP.

    Claim is committed BEFORE network I/O. In-flight crash remains
    conservative until a later explicit retry, never produces false 'valid'.
    """
    from db import get_conn
    targeted=normalize(only_email) if only_email is not None else None
    if only_email is not None and not targeted:
        return {"ok":False,"reason":"invalid_specific_email","api_calls":0,
                "sent":False,"ai_called":False}
    key=str(os.environ.get(KEY_ENV) or "").strip()
    if not key:
        return {"ok":True,"key_configured":False,"verified":0,
                "blocked":0,"sent":False,"ai_called":False}
    conn=get_conn()
    counts={"verified":0,"blocked":0,"uncertain":0,"retry":0,
            "mx_blocked":0,"mx_retry":0,"mx_passed":0,"api_calls":0}
    try:
        ensure_schema(conn)
        import qev_durable_intents as INTENTS
        INTENTS.drain(conn)
        seeded=seed_existing_pending(conn,limit=30)
        conn.commit()
        for _ in range(max(0,min(int(limit),10))):
            now=_now()
            stamp=now.strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("BEGIN IMMEDIATE")
            # A crashed DNS-only claim can be safely rechecked. Unlike an
            # in-flight QEV request, this state has NOT spent a provider
            # credit, and can never have submitted a network API call.
            stale=(now-timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
            filter_sql=" AND email=?" if targeted else ""
            if _provider_pause(conn,stamp):
                conn.rollback();break
            row=None
            for candidate in conn.execute(
                """SELECT * FROM crm_qev_verifications
                   WHERE ((status IN ('queued','retry','mx_retry')
                             AND (next_due_at IS NULL OR next_due_at<=?))
                          OR (status='mx_checking' AND updated_at<=?))
                   AND (verdict IS NULL OR verdict NOT IN ('valid','invalid','unknown'))
                   """+filter_sql+" ORDER BY updated_at,email",
                   (stamp,stale,targeted) if targeted else (stamp,stale)).fetchall():
                policy=attempt_policy(conn,candidate['email'],candidate)
                if policy['has_attempt']:
                    if not policy['retryable'] or not _current_retry_relevant(conn,candidate['email']):continue
                    if policy['due']>stamp:continue
                row=candidate;break
            if not row:
                conn.rollback();break
            addr=row["email"]
            proof=historical_reachability(conn,addr)
            if proof:
                _mark_historical(conn,addr,proof)
                conn.commit()
                continue
            conn.execute(
                "UPDATE crm_qev_verifications SET status='mx_checking',"
                "updated_at=? WHERE email=?",
                (stamp,addr))
            conn.commit()

            # MX is free and must be completed BEFORE reserving any QEV
            # quota or creating an API-call audit record.
            mx_state=_mx_before_api(conn,addr,resolver=mx_resolver)
            # MX evidence is committed independently of any later QEV quota
            # claim. SQLite INSERT opened an implicit transaction.
            conn.commit()
            now=_now()
            checked=now.strftime("%Y-%m-%d %H:%M:%S")
            if mx_state!="ok":
                delay=(timedelta(hours=6) if mx_state=="none"
                       else timedelta(minutes=15))
                next_due=(now+delay).strftime("%Y-%m-%d %H:%M:%S")
                status=("mx_blocked" if mx_state=="none" else "mx_retry")
                conn.execute("""UPDATE crm_qev_verifications
                    SET status=?,verdict=NULL,reason=?,safe_to_send=NULL,
                        accept_all=NULL,role_email=NULL,disposable=NULL,
                        suggestion=NULL,checked_at=?,valid_until=?,
                        next_due_at=?,last_error=NULL,updated_at=?
                    WHERE email=? AND status='mx_checking'""",
                    (status,"mx_no_mail_exchange" if mx_state=="none"
                     else "mx_dns_inconclusive",checked,next_due,
                     None if mx_state=="none" else next_due,checked,addr))
                conn.commit()
                counts[status]+=1
                continue
            counts["mx_passed"]+=1

            # Budget is checked and reserved only AFTER successful MX.
            # A skipped invalid/uncertain DNS lookup cannot consume quota.
            conn.execute("BEGIN IMMEDIATE")
            # Recheck under the same write lock as the reservation. Even
            # a stale DNS claim cannot reserve a second paid attempt.
            claim=conn.execute("SELECT * FROM crm_qev_verifications WHERE email=?",(addr,)).fetchone()
            policy=attempt_policy(conn,addr,claim)
            if not claim or claim['status']!='mx_checking' or claim['updated_at']!=stamp or (policy['has_attempt'] and (not policy['retryable'] or policy['due']>checked or not _current_retry_relevant(conn,addr))):
                conn.rollback();continue
            pause=_provider_pause(conn,checked)
            if pause:
                conn.execute("UPDATE crm_qev_verifications SET status='queued',next_due_at=?,updated_at=? WHERE email=?",(pause,checked,addr))
                conn.commit();break
            proof=historical_reachability(conn,addr)
            if proof:
                _mark_historical(conn,addr,proof)
                conn.commit()
                continue
            date=now.strftime("%Y-%m-%d")
            used=conn.execute(
                "SELECT count(*) FROM crm_qev_api_audit WHERE requested_at>=?",
                (date+" 00:00:00",)).fetchone()[0]
            if used>=MAX_CALLS_PER_DAY:
                tomorrow=(now+timedelta(days=1)).strftime("%Y-%m-%d")+" 00:05:00"
                conn.execute("""UPDATE crm_qev_verifications
                    SET status='queued',next_due_at=?,updated_at=?
                    WHERE email=? AND status='mx_checking'""",
                    (tomorrow,checked,addr))
                conn.commit()
                break
            conn.execute(
                "UPDATE crm_qev_verifications SET status='verifying',"
                "attempts=attempts+1,updated_at=? "
                "WHERE email=? AND status='mx_checking'",
                (checked,addr))
            conn.execute("""INSERT INTO crm_qev_api_audit
                (email,requested_at,result) VALUES (?,?,'in_flight')""",
                (addr,checked))
            attempt_id=conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
            counts["api_calls"]+=1
            status="retry";reason="provider_unavailable";evidence=None;http_status=None
            try:
                body=(transport or _default_transport)(addr,key)
                http_status=200
                status,reason,evidence=_interpret(body,addr)
            except urllib.error.HTTPError as exc:
                http_status=exc.code
                reason="http_"+str(exc.code)
            except TimeoutError:
                reason="api_timeout"
            except urllib.error.URLError as exc:
                reason="api_timeout" if isinstance(exc.reason,TimeoutError) else "api_network_error"
            except (ValueError,TypeError):
                reason="unreadable_provider_response"
            except Exception:
                # No exception string: transport errors may contain the API
                # key URL and credentials.
                reason="provider_exception"
            now=_now()
            checked=now.strftime("%Y-%m-%d %H:%M:%S")
            # Keep historical age metadata for display only; completed
            # verdicts never expire into a new paid call.
            ttl=(14 if status=="passed" else 7 if status=="blocked" else
                 1 if status=="uncertain" else 0)
            until=(now+timedelta(days=ttl)).strftime("%Y-%m-%d %H:%M:%S") if ttl else None
            # Count the current completed technical failure, not quota
            # rejection; never synthesize a verdict from a transport failure.
            retry_at=None
            if status=='retry' and (reason in QUOTA_REASONS or (reason in TRANSIENT_REASONS and policy['technical_attempts']+1<MAX_TECHNICAL_ATTEMPTS)):
                retry_at=_retry_due(reason,checked)
            data=evidence or {}
            conn.execute("""UPDATE crm_qev_verifications
                SET status=?,verdict=?,reason=?,safe_to_send=?,accept_all=?,
                    role_email=?,disposable=?,suggestion=?,checked_at=?,
                    valid_until=?,next_due_at=?,last_error=?,updated_at=?
                WHERE email=? AND status='verifying'""",
                (status,data.get("verdict"),reason,data.get("safe_to_send"),
                 data.get("accept_all"),data.get("role_email"),
                 data.get("disposable"),data.get("suggestion"),
                 checked if evidence else None,until,
                 retry_at,
                 reason if status=="retry" else None,checked,addr))
            conn.execute("UPDATE crm_qev_api_audit SET result=?,reason=?,status_code=? WHERE id=?",
                         (status,reason,http_status,attempt_id))
            conn.execute("""INSERT INTO crm_qev_api_evidence
                (audit_id,provider_verdict,safe_to_send,accept_all,role_email,disposable,
                 provider_reason,technical_error,completed_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (attempt_id,data.get("verdict"),data.get("safe_to_send"),data.get("accept_all"),
                 data.get("role_email"),data.get("disposable"),reason if evidence else None,
                 None if evidence else reason,checked))
            conn.commit()
            counts["verified" if status=="passed" else status]+=1
            if reason in ("http_402","http_429"):break
        return {"ok":True,"key_configured":True,"seeded":seeded,**counts,
                "sent":False,"ai_called":False}
    finally:
        conn.close()
