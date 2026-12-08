"""Bounded, auditable generic-mailbox pending-draft reassessment.

The background orchestrator owns timed holds and atomic replacement drafts.
No approval, schedule, SMTP send, RFC-thread retargeting or fabricated
contact evidence is permitted. Production authoring remains Provider-only.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

import lanjing_contact_priority as PRIORITY

WORKDAY_LIMIT = 3
RESEARCH_ATTEMPT_LIMIT = 2
POLICY_START = date(2026, 11, 23)
INCIDENT_RELEASE_AT = "2026-11-30 00:01:09"


def _beijing_today() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def mailbox_kind(address: str, *, contact: dict | None = None) -> str:
    if contact is not None:
        purpose=PRIORITY.classification(contact)
        if purpose=="sales_department":return "sales"
        if purpose in ("general_inquiry","other_department","uncategorized"):
            return "info"
    local = str(address or "").strip().lower().partition("@")[0]
    if local in PRIORITY.GENERIC_INFO or local in PRIORITY.OTHER_GENERIC:
        return "info"
    if PRIORITY.classification({"email":address})=="sales_department":
        return "sales"
    return "other"


def mailbox_kind_for_customer(conn, customer_id: str, email: str,*,repository=None) -> str:
    """Use business purpose stored with this customer, not local-part alone."""
    if repository is not None and repository.conn is not conn:raise ValueError("Recipient connection mismatch")
    existing=repository.recipient(customer_id,email) if repository else conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=? "
        "ORDER BY id LIMIT 1",
        (customer_id,str(email or "").strip().lower())).fetchone()
    return mailbox_kind(email,contact=dict(existing) if existing else None)


def _workdays(start: date, today: date) -> int:
    """Elapsed business days, excluding the start day (weekends only)."""
    if today <= start:
        return 0
    count = 0
    day = start
    while day < today:
        day += timedelta(days=1)
        if day.weekday() < 5:
            count += 1
    return count


def _deadline(start: date) -> date:
    day = start
    days = 0
    while days < WORKDAY_LIMIT:
        day += timedelta(days=1)
        if day.weekday() < 5:
            days += 1
    return day


def ensure_schema(conn) -> None:
    """A separate durable ledger; no alteration of existing email schema."""
    conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_generic_draft_reviews (
        email_id TEXT PRIMARY KEY REFERENCES email_outbox(id),
        customer_id TEXT NOT NULL,
        started_at TEXT NOT NULL,
        deadline_date TEXT NOT NULL,
        base_research_attempts INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'research',
        held_at TEXT,
        research_attempts INTEGER NOT NULL DEFAULT 0,
        generation_attempts INTEGER NOT NULL DEFAULT 0,
        generation_last_date TEXT,
        proposed_contact_id TEXT,
        replacement_email_id TEXT,
        reason TEXT,
        updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_lanjing_generic_reviews_state
                    ON lanjing_generic_draft_reviews(state,deadline_date)""")
    # Pre-AI eligibility belongs to the customer/recipient, not to an EML.
    # Do not burn a writing Provider call just to create the legacy held mail
    # that previously supplied the only research scheduling signal.
    conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_generic_prewrite_reviews (
        customer_id TEXT NOT NULL REFERENCES customers(id),
        recipient TEXT NOT NULL,
        started_at TEXT NOT NULL,
        deadline_date TEXT NOT NULL,
        base_research_attempts INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'research',
        updated_at TEXT NOT NULL,
        PRIMARY KEY(customer_id,recipient)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_generic_prewrite_due
                    ON lanjing_generic_prewrite_reviews(state,deadline_date)""")


def _research_count(conn, customer_id: str) -> int:
    # The canonical procurement research worker increments this count before
    # every real attempt, not when the dashboard scans the approval queue.
    import database_access as DB_ACCESS
    if not DB_ACCESS.table_exists(conn, "crm_procurement_research"):
        return 0
    row = conn.execute(
        "SELECT attempt_count FROM crm_procurement_research WHERE customer_id=?",
        (customer_id,)).fetchone()
    return max(0,int(row[0] or 0)) if row else 0


def _procurement_state(conn, customer_id: str, *, repository=None) -> tuple[int,str]:
    """Expose investigation sequence and completion, not scheduler invocations."""
    if repository is not None:
        r=repository.procurement._lookup("procurement_row",customer_id).fetchone()
        return (max(0,int(r["attempt_count"] or 0)),str(r["status"] or "")) if r else (0,"")
    import database_access as DB_ACCESS
    if not DB_ACCESS.table_exists(conn, "crm_procurement_research"):
        return 0,""
    r=conn.execute(
        "SELECT attempt_count,status FROM crm_procurement_research "
        "WHERE customer_id=?",(customer_id,)).fetchone()
    return (max(0,int(r["attempt_count"] or 0)),str(r["status"] or "")) if r else (0,"")


def _completed_ai_research_receipts(conn, customer_id: str, started_at: str) -> list[str]:
    """Count genuinely completed NEW Provider research, never worker retries.

    The procurement attempt_count is an execution cursor: an off-topic free
    search, exhausted model budget, or another deferred task can increment it.
    It is NOT evidence that an AI contact investigation actually happened.
    Missing/legacy audit provenance is conservatively counted as zero, and
    the deadline alone is never evidence of completed research.
    """
    columns={str(x["name"]) for x in conn.execute(
        "PRAGMA table_info(provider_call_audit)")}
    required={"customer_id","task_name","started_at","status",
              "receipt_source","receipt_id"}
    if not required.issubset(columns):
        return []
    rows=conn.execute(
        """SELECT DISTINCT receipt_id
           FROM provider_call_audit
           WHERE customer_id=? AND task_name='discover_procurement_contacts_v1'
             AND started_at>=?
             AND status='completed'
             AND receipt_source IN (
                 'new_codex_execution','new_http_execution','new_antigravity_execution',
                 'cached','cached_receipt','recovered','recovered_after_interruption'
             )
             AND COALESCE(receipt_id,'')<>'' ORDER BY receipt_id""",
        (customer_id,str(started_at or "")[:10])).fetchall()
    return [str(r[0]) for r in rows]


def _completed_ai_research_count(conn, customer_id: str, started_at: str) -> int:
    return min(RESEARCH_ATTEMPT_LIMIT,len(_completed_ai_research_receipts(conn,customer_id,started_at)))


def _close_terminal_original_reviews(conn) -> list[dict]:
    """Conclude stale review ledger entries, never mutate the original mail.

    Reviews are not mail delivery state. An already sent or cancelled EML
    must not stay active merely because the review scan visits only pending
    drafts. No automatic resend, cancellation or approval is performed here.
    """
    from db import now_str
    import services as SV
    closed=[]
    rows=conn.execute(
        """SELECT g.email_id,g.state,m.status AS original_status
           FROM lanjing_generic_draft_reviews g
           JOIN email_outbox m ON m.id=g.email_id
           WHERE g.state IN
                 ('research','waiting_qualified_contact','ready_for_replacement','ready_for_fallback_rewrite')
             AND m.status IN ('cancelled','sent','sent_archive_failed')
           ORDER BY g.email_id LIMIT 200""").fetchall()
    for row in rows:
        original_status=str(row["original_status"] or "")
        terminal=("closed_original_cancelled" if original_status=="cancelled"
                  else "closed_original_sent")
        changed=conn.execute(
            """UPDATE lanjing_generic_draft_reviews
               SET state=?,reason=?,updated_at=?
               WHERE email_id=? AND state=?""",
            (terminal,"original_email_"+original_status,now_str(),
             row["email_id"],row["state"])).rowcount
        if changed:
            SV.log_change(
                conn,"lanjing_generic_draft_reviews",row["email_id"],
                "state",row["state"],terminal,
                actor="lanjing_generic_review_worker",
                reason=("Original email already "+original_status+
                        "; close research ledger only, preserve original"))
            closed.append({"email_id":row["email_id"],
                           "old_state":row["state"],"state":terminal})
    return closed


def _correct_legacy_released_ai_counts(conn) -> list[dict]:
    """Audit-correct historical *worker-created* false completion counters.

    Do not re-hold or alter already released, approved, scheduled or sent
    emails; and never override a genuine human release. Correct the numeric
    history and explicitly retain why the old worker had released it.
    """
    from db import now_str
    import services as SV
    repaired=[]
    rows=conn.execute(
        """SELECT email_id,customer_id,started_at,research_attempts
           FROM lanjing_generic_draft_reviews
           WHERE state='released'
             AND reason='research_deadline_or_attempt_limit'
           ORDER BY email_id LIMIT 200""").fetchall()
    for row in rows:
        if not _last_hold_release_was_our_worker(conn,row["email_id"]):
            continue
        truthful=_completed_ai_research_count(
            conn,row["customer_id"],row["started_at"])
        old=int(row["research_attempts"] or 0)
        if old==truthful:
            continue
        conn.execute(
            """UPDATE lanjing_generic_draft_reviews
               SET research_attempts=?,
                   reason='released_legacy_non_ai_attempts_corrected',
                   updated_at=?
               WHERE email_id=? AND state='released'
                 AND reason='research_deadline_or_attempt_limit'""",
            (truthful,now_str(),row["email_id"]))
        SV.log_change(
            conn,"lanjing_generic_draft_reviews",row["email_id"],
            "research_attempts",old,truthful,
            actor="lanjing_generic_review_worker",
            reason=("Correct legacy worker-attempt count against "
                    "completed new AI Provider research receipts; "
                    "release state and original message preserved"))
        repaired.append({"email_id":row["email_id"],
                         "old_count":old,"verified_ai_count":truthful})
    return repaired


def _last_hold_release_was_our_worker(conn, email_id: str) -> bool:
    """Distinguish 2026-11-23 false 'human_manual_resume' labels from owner actions."""
    row=conn.execute(
        """SELECT actor FROM change_log
           WHERE entity='email_outbox' AND entity_id=?
             AND field='review_held_at'
           ORDER BY id DESC LIMIT 1""",(email_id,)).fetchone()
    return bool(row and row["actor"]=="lanjing_generic_review_worker")


def _confirmed_current_named(contact: dict) -> bool:
    """Accept verified named contacts without self-contradictory boilerplate rejection."""
    if not (_verified(contact) and _personal_role_usable(contact)):
        return False
    source = str(contact.get("source") or "")
    if source.startswith("External Agent API:public_procurement_research:"):
        return str(contact.get("role_class") or "") in (
            "采购","技术研发","生产","管理层","商务")
    notes = " ".join(str(contact.get(k) or "")
                     for k in ("notes","verify_note","role")).lower()
    if (not source.startswith(("Agent官网研究:","Public research:"))
            or any(w in notes for w in (
                "not procurement evidence","former employee","retired"))):
        return False
    role = str(contact.get("role") or contact.get("role_class") or "")
    return bool(PRIORITY.BUYER.search(role) or PRIORITY.RELATED.search(role)
                or PRIORITY.MANAGEMENT.search(role))


def _recipient_already_used(conn, customer_id: str, email: str,*,repository=None) -> bool:
    """A sent or active recipient is an existing relationship, not a new first touch."""
    if repository is not None:return bool(repository.recipient_used(customer_id,email))
    return bool(conn.execute(
        """SELECT 1 FROM email_outbox WHERE customer_id=?
             AND lower(trim(to_addr))=?
             AND status IN ('draft','awaiting_approval','approved',
                            'scheduled','sending','sent','sent_archive_failed')
           LIMIT 1""",(customer_id,str(email).strip().lower())).fetchone())


def _source_date(created_at: str | None, today: date) -> date:
    try:
        original = date.fromisoformat(str(created_at or "")[:10])
    except ValueError:
        original = today
    # Historical pending drafts should have a new, bounded research window,
    # not expire the moment this feature is deployed.
    return max(POLICY_START, original)


def _verified(row: dict) -> bool:
    return bool(
        str(row.get("email") or "").strip()
        and row.get("verify_result") == "通过"
        and row.get("email_mx") == 1
        and row.get("verified_at")
        and not row.get("is_do_not_send")
        and str(row.get("email_status") or "").lower() not in ("bounce", "hard_bounce", "invalid", "退信", "封禁")
    )


def _personal_role_usable(contact: dict) -> bool:
    """Name, email and role evidence are distinct from a working MX record."""
    email = str(contact.get("email") or "").strip()
    local = email.partition("@")[0].lower()
    if PRIORITY.priority(contact)[0] >= 90 or not email:
        return False
    if mailbox_kind(email) != "other" or local in PRIORITY.OTHER_GENERIC:
        return False
    # No inferred role or assumed current employment from MX alone.
    return bool(str(contact.get("name") or "").strip() and
                str(contact.get("role") or contact.get("role_class") or "").strip())


def evaluate(conn, customer_id: str, email: str, *, today: date | None = None,
             created_at: str | None = None, research_attempts: int = 0,
             preserve_thread: bool = False,repository=None) -> dict:
    today = today or _beijing_today()
    kind = mailbox_kind_for_customer(conn,customer_id,email,repository=repository)
    if kind == "other":
        return {"decision": "not_generic", "kind": kind}
    if preserve_thread:
        if kind=="sales":
            return {"decision":"sales_referral_prohibited","kind":kind,
                    "finished":True,"reason":"outbound_thread_is_not_inbound_reply"}
        return {"decision": "preserve_sent_thread", "kind": kind,
                "finished": True}
    contacts = [dict(x) for x in (repository.eligible_contacts(customer_id) if repository else conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? AND is_do_not_send=0",
        (customer_id,)))]
    candidates = [c for c in contacts if _verified(c) and
                  str(c.get("email") or "").casefold() != str(email).casefold()
                  and not _recipient_already_used(
                      conn,customer_id,str(c.get("email") or ""),repository=repository)]
    named = sorted((c for c in candidates if _personal_role_usable(c)),
                   key=PRIORITY.priority)
    verified_info = sorted((c for c in candidates
                           if mailbox_kind(c["email"],contact=c) == "info"),
                          key=PRIORITY.priority)
    # Stronger contact is a proposal, not proof of a procurement position.
    if named:
        return {"decision": "review_named_replacement", "kind": kind,
                "contact_id": named[0]["id"], "finished": True,
                "reason": "usable_verified_named_contact_requires_role_review"}
    if kind == "sales" and verified_info:
        return {"decision": "review_info_replacement", "kind": kind,
                "contact_id": verified_info[0]["id"], "finished": True,
                "reason": "verified_info_preferred_to_sales"}
    known_unverified = any(
        _personal_role_usable(c) and not _verified(c)
        for c in contacts if str(c.get("email") or "").casefold() != str(email).casefold())
    elapsed = _workdays(_source_date(created_at, today), today)
    count = max(0, int(research_attempts or 0))
    expired = (count >= RESEARCH_ATTEMPT_LIMIT or
               (elapsed >= WORKDAY_LIMIT and (count > 0 or kind == "sales")))
    if not expired:
        return {"decision": "bounded_contact_research", "kind": kind,
                "elapsed_workdays": elapsed, "attempts": count,
                "max_workdays": WORKDAY_LIMIT, "max_attempts": RESEARCH_ATTEMPT_LIMIT,
                "known_unverified": known_unverified, "finished": False}
    return {"decision": ("keep_info_fallback" if kind == "info" else
                         "sales_referral_prohibited"), "kind": kind,
            "reason": "research_limit_reached", "elapsed_workdays": elapsed,
            "attempts": count, "finished": True}


def scan_pending(conn, *, today: date | None = None, limit: int = 40) -> dict:
    """Cheap periodic read-only reassessment. A scan is NOT a research attempt."""
    rows = conn.execute(
        """SELECT *
           FROM email_outbox
           WHERE status='awaiting_approval'
             AND approval_status='awaiting_approval'
           ORDER BY created_at,id LIMIT ?""",
        (max(1, min(int(limit), 200)),)).fetchall()
    decisions = []
    for raw in rows:
        row = dict(raw)
        if mailbox_kind_for_customer(conn,row["customer_id"],row["to_addr"]) == "other":
            continue
        try:
            meta = json.loads(row["ai_metadata_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        # A genuine RFC reply reference is never a new-recipient switch.
        thread = bool(row.get("in_reply_to") or
                      (row.get("references_json") not in (None, "", "[]", "null")))
        import sales_recipient_policy as SALES_ROUTE
        if (mailbox_kind_for_customer(conn,row["customer_id"],row["to_addr"])=="sales"
                and SALES_ROUTE.actual_reply(conn,row,row["to_addr"])):
            decisions.append({"outbox_id":row["id"],"customer_id":row["customer_id"],
                              "decision":"verified_inbound_reply","kind":"sales","finished":True})
            continue
        result = evaluate(conn, row["customer_id"], row["to_addr"],
                          today=today, created_at=row["created_at"],
                          research_attempts=(meta.get("generic_contact_research_attempts")
                                             or 0), preserve_thread=thread)
        decisions.append({"outbox_id": row["id"],
                          "customer_id": row["customer_id"], **result})
    return {"ok": True, "read_only": True, "scanned": len(rows),
            "generic_count": len(decisions), "decisions": decisions,
            "auto_approved": False, "sent": False, "new_drafts": 0}


def before_new_cold_draft(conn, customer_id: str, address: str,
                          *, today: date | None = None,repository=None) -> dict:
    """Block unresearched general-mailbox AI generation BEFORE Provider use.

    Only NEW autonomous first touch is gated here. Existing sent RFC
    follow-ups and human-authored owner-approved contact remain untouched.
    A real customer/recipient ledger makes the research deadline durable
    without first creating and holding a wasted AI-generated EML.
    """
    if repository is not None:
        from postgres_recovery_draft_preflight import RecoveryDraftPort
        from postgres_recovery_draft_preflight import GenericPrewritePort,RecoveryClaimPort,RecoverySwapPort
        if type(repository) not in (RecoveryDraftPort,GenericPrewritePort,RecoveryClaimPort,RecoverySwapPort) or repository.conn is not conn:
            raise PermissionError("Isolated recipient admission port required")
    if mailbox_kind_for_customer(conn,customer_id,address,repository=repository)=="sales":
        return {"allowed":False,"decision":"sales_referral_prohibited",
                "kind":"sales","reason":"outbound_product_sales_not_buying_route"}
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    if PROCUREMENT_STAGE.enabled() and PROCUREMENT_STAGE.assessment(conn,customer_id,repository=repository.procurement if repository else None,evidence=repository.identity if repository else None)["scoped"]:
        contact=repository.recipient(customer_id,address) if repository else conn.execute("SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=? ORDER BY id LIMIT 1",
                             (customer_id,str(address or "").strip().lower())).fetchone()
        gate=PROCUREMENT_STAGE.admission(conn,customer_id,dict(contact) if contact else {},repository=repository.procurement if repository else None,evidence=repository.identity if repository else None)
        return {**gate,"decision":"procurement_first_ready" if gate["allowed"] else "prewrite_contact_research",
                "kind":mailbox_kind_for_customer(conn,customer_id,address,repository=repository),
                "human_approval_required":True,"provider_called":False}
    day=today or _beijing_today()
    result = evaluate(conn, customer_id, address, today=day,repository=repository)
    if result["decision"] in ("review_named_replacement", "review_info_replacement"):
        return {"allowed": False, **result}
    # 4193 native employee production gets the new research-first rule.
    # Historical synthetic/legacy writers keep their separate contract;
    # never introduce persistent prewrite state in a legacy database.
    import multi_sales_email_policy as SENDER
    if result["kind"]=="info" and SENDER.native_employee_drafts_enabled():
        if repository is None:ensure_schema(conn)
        addr=str(address or "").strip().lower()
        from db import now_str
        stamp=now_str()
        if repository is not None:
            row=repository.prewrite_review(customer_id,addr,day.isoformat(),_deadline(day).isoformat(),stamp)
        else:
            import database_access as DB_ACCESS
            conn.execute(
                DB_ACCESS.sql_for(
                    conn,
                    sqlite="""INSERT OR IGNORE INTO lanjing_generic_prewrite_reviews
                       (customer_id,recipient,started_at,deadline_date,
                        base_research_attempts,state,updated_at)
                       VALUES (?,?,?,?,?,'research',?)""",
                    pg="""INSERT INTO lanjing_generic_prewrite_reviews
                       (customer_id,recipient,started_at,deadline_date,
                        base_research_attempts,state,updated_at)
                       VALUES (?,?,?,?,?,'research',?)
                       ON CONFLICT DO NOTHING""",
                ),
                (customer_id,addr,day.isoformat(),_deadline(day).isoformat(),
                 _research_count(conn,customer_id),stamp))
            row=conn.execute(
                """SELECT * FROM lanjing_generic_prewrite_reviews
                   WHERE customer_id=? AND recipient=?""",
                (customer_id,addr)).fetchone()
        attempts=(repository.completed_research(customer_id,row["started_at"])
                  if repository is not None else _completed_ai_research_count(conn,customer_id,row["started_at"]))
        decision=evaluate(conn,customer_id,addr,today=day,
                          created_at=row["started_at"],
                          research_attempts=attempts,repository=repository)
        if decision["decision"]=="review_named_replacement":
            return {"allowed":False,**decision,"provider_called":False}
        limit_met=(attempts>=RESEARCH_ATTEMPT_LIMIT or
                   (attempts>0 and day.isoformat()>=row["deadline_date"]))
        if not limit_met or _procurement_state(conn,customer_id,repository=repository)[1]!="done_no_buyer":
            return {"allowed":False,"decision":"prewrite_contact_research",
                    "kind":"info","started_at":row["started_at"],
                    "deadline_date":row["deadline_date"],
                    "attempts":attempts,"provider_called":False,
                    "reason":"generic_recipient_research_before_copy"}
        if row["state"]=="research" and repository is not None:
            repository.prewrite_ready(customer_id,addr,stamp)
        elif row["state"]=="research":
            conn.execute(
                """UPDATE lanjing_generic_prewrite_reviews
                   SET state='fallback_ready',updated_at=?
                   WHERE customer_id=? AND recipient=? AND state='research'""",
                (stamp,customer_id,addr))
        return {"allowed":True,**decision,"kind":"info",
                "reason":"bounded_research_finished_fallback_only",
                "human_approval_required":True}
    return {"allowed": True, **result}


def _unapproved_untouched(mail: dict) -> bool:
    if (mail.get("status") != "awaiting_approval"
            or mail.get("approval_status") != "awaiting_approval"):
        return False
    return not any(mail.get(key) for key in (
        "approved_at","approved_content_hash","scheduled_at","sent_at",
        "smtp_message_id","email_mcp_msgid","crm_event_id",
        "reply_to_inbound_id","in_reply_to",
    )) and str(mail.get("references_json") or "[]") in ("[]","null","") and (
        not str(mail.get("cc") or "").strip()
        and str(mail.get("attachments_json") or "[]").strip() in ("","[]"))


def _eligible_cold_review(conn, mail: dict) -> bool:
    """Never hijack a human-edited draft, real follow-up or separate hold."""
    import lanjing_held_review_policy as HELD
    if HELD.recipient_replacement_active(conn,mail["id"]):return False
    latest=conn.execute("""SELECT actor,reason FROM change_log WHERE entity='email_outbox'
       AND entity_id=? AND field='review_held_at' AND new_value IS NOT NULL
       ORDER BY id DESC LIMIT 1""",(mail["id"],)).fetchone()
    if mail.get("review_held_at") and latest and latest["actor"]=="lanjing_intake_trial_worker" and latest["reason"]=="Original recipient priority: replacement verification in progress":return False
    task=conn.execute("SELECT task_type FROM tasks WHERE id=? AND customer_id=?",
                      (mail.get("task_id"),mail["customer_id"])).fetchone()
    if not task or task["task_type"]!="first_touch":
        return False
    return not conn.execute(
        """SELECT 1 FROM change_log
           WHERE entity='email_outbox' AND entity_id=?
             AND field IN ('subject','body_text','body_html','to_addr',
                           'cc','attachments_json')
             AND actor NOT IN ('agent','system',
                 'lanjing_generic_review_worker',
                 'lanjing_research_activation',
                 'lanjing_development_activation')
           LIMIT 1""",(mail["id"],)).fetchone()


def _is_procurement_first_v3_finalized_info(conn, mail: dict) -> bool:
    """Return True when prospect_procurement_first_v3 ALREADY completed pre-write
    procurement research and finalized this exact info@ contact as referral_ready,
    so reconcile_pending never puts the newly written draft through a redundant
    second 3-day hold (`已挂起`). Never exempts sales@ mailboxes.
    """
    try:
        import prospect_procurement_first_v3 as PF
        if not PF.enabled():
            return False
        a = PF.assessment(conn, mail["customer_id"])
        if not (
            a.get("scoped")
            and a.get("ready")
            and a.get("state") == "referral_ready"
            and a.get("coverage_basis") == "completed_research_with_sources"
        ):
            return False
        sel_cid = a.get("selected_contact_id")
        if not sel_cid:
            return False
        if mail.get("contact_id") and str(mail.get("contact_id")) == str(sel_cid):
            return True
        ct = conn.execute(
            "SELECT email FROM contacts WHERE id=? AND customer_id=?",
            (sel_cid, mail["customer_id"]),
        ).fetchone()
        return bool(
            ct
            and str(ct["email"] or "").strip().casefold()
            == str(mail.get("to_addr") or "").strip().casefold()
        )
    except Exception as exc:
        import logging
        logging.getLogger("crm.generic_review").warning(
            "procurement_first_v3 prewrite check failed for %s (%s); keeping conservative hold",
            mail.get("id"), type(exc).__name__,
        )
        return False


def reconcile_pending(conn, *, today: date | None = None,
                      limit: int = 50) -> dict:
    """Durably hold/release only safe generic review drafts.

    A finite 3-workday window is independent of research throughput and
    never resets because a scanner ran. Research counts come exclusively
    from the actual procurement worker, using an immutable baseline.
    """
    import email_outbox_service as EOS
    import services as SV
    from db import now_str
    today = today or _beijing_today()
    ensure_schema(conn)
    import sales_recipient_policy as SALES_ROUTE
    sales_audit=SALES_ROUTE.reconcile_proactive_pending(conn)
    closed=_close_terminal_original_reviews(conn)
    corrected_released=_correct_legacy_released_ai_counts(conn)
    rows = [dict(x) for x in conn.execute(
        """SELECT * FROM email_outbox
           WHERE status='awaiting_approval' AND approval_status='awaiting_approval'
           ORDER BY created_at,id LIMIT ?""",(max(1,min(int(limit),200)),))]
    held = []
    released = []
    ready = []
    protected = []
    for mail in rows:
        # An owner explicitly paused an ALREADY-SENT generic thread to
        # investigate a NEW recipient. This is not the automatic timeboxed
        # pre-first-touch hold. Never release, retarget or cancel its old
        # unapproved D7/D15 draft on a generic-review deadline.
        import database_access as DB_ACCESS
        if DB_ACCESS.table_exists(conn, "lanjing_manual_info_followup_requests"):
            if conn.execute(
                    """SELECT 1 FROM lanjing_manual_info_followup_requests
                       WHERE email_id=? AND mode IN ('pause','parallel')""",
                    (mail["id"],)).fetchone():
                protected.append(mail["id"])
                continue
        kind=mailbox_kind_for_customer(conn,mail["customer_id"],mail["to_addr"])
        if kind=="other":
            continue
        if conn.execute(
                "SELECT 1 FROM lanjing_generic_draft_reviews WHERE replacement_email_id=? AND state='replaced'",
                (mail["id"],)).fetchone():
            protected.append(mail["id"])
            continue
        # A newly-created 4193 draft may be the END of the pre-AI research
        # window (either legacy prewrite_reviews OR prospect_procurement_first_v3).
        # Do not immediately put that paid-for fallback draft through a SECOND
        # three-day hold. It remains unapproved until owner review.
        if kind=="info" and not mail.get("review_held_at"):
            prewrite=conn.execute(
                """SELECT state FROM lanjing_generic_prewrite_reviews
                   WHERE customer_id=? AND recipient=?""",
                (mail["customer_id"],
                 str(mail["to_addr"] or "").strip().lower())).fetchone()
            if prewrite and prewrite["state"]=="fallback_ready":
                protected.append(mail["id"])
                continue
            if _is_procurement_first_v3_finalized_info(conn, mail):
                protected.append(mail["id"])
                continue
        existing=conn.execute(
            "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
            (mail["id"],)).fetchone()
        state=dict(existing) if existing else None
        # An unrelated hold is owned by its own safety policy. Never clear it.
        if not _unapproved_untouched(mail) or not _eligible_cold_review(conn,mail):
            protected.append(mail["id"])
            continue
        if (mail.get("review_held_at") and
                (not state or state.get("held_at")!=mail["review_held_at"])):
            protected.append(mail["id"])
            continue
        if (state and state.get("state") not in
                ("released","replaced","protected") and
                state.get("held_at") and
                not mail.get("review_held_at")):
            # The old worker itself released some held sales drafts, and a
            # later scanner mistook that release for a *human* resumption.
            # Use the authoritative change-log actor, never a state label.
            if kind=="sales" and _last_hold_release_was_our_worker(
                    conn,mail["id"]):
                conn.execute(
                    """UPDATE lanjing_generic_draft_reviews
                       SET state='research',held_at=NULL,
                           reason='sales_referral_prohibited',
                           updated_at=? WHERE email_id=?""",
                    (now_str(),mail["id"]))
                state=dict(conn.execute(
                    "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
                    (mail["id"],)).fetchone())
            else:
                # Genuine human intervention or a different policy hold must
                # remain intact. Approval-time independent policy still
                # prohibits a NEW cold sales recipient.
                conn.execute(
                    """UPDATE lanjing_generic_draft_reviews
                       SET state='released',reason='human_manual_resume',
                           updated_at=? WHERE email_id=?""",
                    (now_str(),mail["id"]))
                protected.append(mail["id"])
                continue
        if mail.get("content_hash") and EOS.compute_content_hash(mail)!=mail["content_hash"]:
            protected.append(mail["id"])
            continue
        # Repair the documented deadline-release incident through the normal
        # worker, never by touching approved/scheduled/human-edited drafts.
        if (kind=="info" and state and state["state"]=="released"
                and state.get("reason") in ("research_deadline_or_attempt_limit",
                                           "released_legacy_non_ai_attempts_corrected")
                and not state.get("replacement_email_id")
                and not mail.get("review_held_at")
                and _last_hold_release_was_our_worker(conn,mail["id"])
                and conn.execute(
                    """SELECT 1 FROM change_log WHERE entity='email_outbox'
                       AND entity_id=? AND field='review_held_at'
                       AND actor='lanjing_generic_review_worker'
                       AND new_value IS NULL AND changed_at=?""",
                    (mail["id"],INCIDENT_RELEASE_AT)).fetchone()
                and not conn.execute(
                    """SELECT 1 FROM change_log WHERE entity='email_outbox'
                       AND entity_id=? AND changed_at>=?
                       AND actor NOT IN ('agent','system','lanjing_generic_review_worker')
                       LIMIT 1""",(mail["id"],INCIDENT_RELEASE_AT)).fetchone()):
            conn.execute("""UPDATE lanjing_generic_draft_reviews
                SET state='research',held_at=NULL,reason='deadline_release_incident_recheck',
                    updated_at=? WHERE email_id=? AND state='released'""",
                (now_str(),mail["id"]))
            SV.log_change(conn,"lanjing_generic_draft_reviews",mail["id"],"state",
                          "released","research",actor="lanjing_generic_review_worker",
                          reason="2026-11-30 deadline release incident; fresh decision required")
            state=dict(conn.execute(
                "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
                (mail["id"],)).fetchone())
        # 2026-11-23 cohort: earlier code mistakenly counted research runs
        # deferred by the daily Provider budget as finished investigations.
        # Reinstate only those prematurely released rows, never ordinary
        # manual releases, completed research, or records past their deadline.
        current_count,current_status=_procurement_state(conn,mail["customer_id"])
        if (state and state["state"]=="released"
                and state.get("reason") in (
                    "research_deadline_or_attempt_limit","human_manual_resume")
                and _last_hold_release_was_our_worker(conn,mail["id"])
                and current_status=="deferred"
                and today.isoformat()<state["deadline_date"]
                and state.get("replacement_email_id") is None):
            conn.execute(
                """UPDATE lanjing_generic_draft_reviews SET
                   state='research',reason='budget_deferred_research_retry',
                   research_attempts=0,base_research_attempts=?,
                   held_at=NULL,updated_at=? WHERE email_id=?
                   AND state='released'""",
                (current_count,now_str(),mail["id"]))
            state=dict(conn.execute(
                "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
                (mail["id"],)).fetchone())
        if (kind=="sales" and state and state["state"]=="released"
                and state.get("reason") in (
                    "research_deadline_or_attempt_limit",
                    "human_manual_resume",
                    "budget_deferred_research_retry")
                and _last_hold_release_was_our_worker(conn,mail["id"])
                and not mail.get("review_held_at")):
            # Re-hold an untouched sales draft mistakenly released by our own
            # earlier worker, even when it had been mislabeled human_manual.
            # Clear its OLD hold timestamp before setting a fresh matching
            # email_outbox + ledger hold; the old timestamp was released.
            conn.execute("""UPDATE lanjing_generic_draft_reviews
                    SET state='research',held_at=NULL,
                    reason='sales_referral_prohibited',
                    updated_at=? WHERE email_id=? AND state='released'""",
                    (now_str(),mail["id"]))
            state=dict(conn.execute(
                "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
                (mail["id"],)).fetchone())
        if state and state["state"] in ("released","replaced","protected"):
            continue
        stamp=now_str()
        if not state:
            started=max(POLICY_START,_source_date(mail.get("created_at"),today))
            baseline=_research_count(conn,mail["customer_id"])
            import database_access as DB_ACCESS
            conn.execute(
                DB_ACCESS.sql_for(
                    conn,
                    sqlite="""INSERT OR IGNORE INTO lanjing_generic_draft_reviews
                       (email_id,customer_id,started_at,deadline_date,
                        base_research_attempts,state,updated_at)
                       VALUES (?,?,?,? ,?,'research',?)""",
                    pg="""INSERT INTO lanjing_generic_draft_reviews
                       (email_id,customer_id,started_at,deadline_date,
                        base_research_attempts,state,updated_at)
                       VALUES (?,?,?,?,?,'research',?)
                       ON CONFLICT DO NOTHING""",
                ),
                (mail["id"],mail["customer_id"],started.isoformat(),
                 _deadline(started).isoformat(),baseline,stamp))
            state=dict(conn.execute(
                "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
                (mail["id"],)).fetchone())
        # The number of worker investigation passes is not the number of
        # successful AI investigations. Derive this exclusively from real
        # completed/new Provider receipts for the customer in this window.
        # Missing receipts (including quota deferrals) must never count.
        current_count,current_status=_procurement_state(conn,mail["customer_id"])
        attempts=_completed_ai_research_count(
            conn,mail["customer_id"],state["started_at"])
        if (attempts!=int(state["research_attempts"]) or
                current_count!=int(state["base_research_attempts"])):
            conn.execute(
                """UPDATE lanjing_generic_draft_reviews
                   SET base_research_attempts=?,research_attempts=?
                   WHERE email_id=?""",
                (current_count,attempts,mail["id"]))
        if (attempts==0 and today.isoformat()>=state["deadline_date"]
                and current_status=="done_no_buyer"
                and not str(state.get("reason") or "").startswith("deadline_no_completed_research:")):
            # One recovery of a misleading terminal result; do not reset
            # attempts or continuously override worker cooldown.
            stamp_retry=now_str()
            changed=conn.execute("""UPDATE crm_procurement_research
                SET status='retry',next_due_at=?,updated_at=?
                WHERE customer_id=? AND status='done_no_buyer'""",
                (stamp_retry,stamp_retry,mail["customer_id"])).rowcount
            if changed:
                SV.log_change(conn,"crm_procurement_research",mail["customer_id"],
                              "status","done_no_buyer","retry",
                              actor="lanjing_generic_review_worker",
                              reason="Deadline reached without completed new AI research receipt")
                current_status="retry"
        decision=evaluate(conn,mail["customer_id"],mail["to_addr"],
                          today=today,created_at=state["started_at"],
                          research_attempts=attempts)
        new_contact_id=decision.get("contact_id")
        if decision["decision"]=="review_named_replacement":
            contact=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                                 (new_contact_id,mail["customer_id"])).fetchone()
            if not contact or not _confirmed_current_named(dict(contact)):
                new_contact_id=None
        terminal=(today.isoformat()>=state["deadline_date"] or
                  attempts>=RESEARCH_ATTEMPT_LIMIT or
                  int(state["generation_attempts"])>=2)
        eligible_replacement=(
            decision["decision"]=="review_info_replacement" or
            (decision["decision"]=="review_named_replacement" and new_contact_id))
        if (kind=="sales" and
                (not eligible_replacement or
                     int(state["generation_attempts"])>=2)):
            # Shared outbound sales is NEVER a buyer referral. Hold promptly,
            # not only after wasting three workdays or two research attempts.
            # The normal procurement research lane may continue independently;
            # newly verified appropriate contacts are rechecked each scan.
            if not state.get("held_at"):
                stamp=now_str()
                changed=conn.execute("""UPDATE email_outbox
                    SET review_held_at=?,updated_at=?
                    WHERE id=? AND review_held_at IS NULL
                    AND status='awaiting_approval' AND approved_at IS NULL
                    AND scheduled_at IS NULL AND sent_at IS NULL
                    AND content_hash=?""",
                    (stamp,stamp,mail["id"],mail["content_hash"])).rowcount
                if changed:
                    SV.log_change(conn,"email_outbox",mail["id"],
                                  "review_held_at",None,stamp,
                                  actor="lanjing_generic_review_worker",
                                  reason="销售邮箱禁止作为冷开发转介；等待合适业务联系人")
                    conn.execute(
                        "UPDATE lanjing_generic_draft_reviews SET held_at=? WHERE email_id=?",
                        (stamp,mail["id"]))
                else:
                    protected.append(mail["id"])
                    continue
            if (state.get("state")!="waiting_qualified_contact"
                    or state.get("reason")!="sales_referral_prohibited"):
                conn.execute("""UPDATE lanjing_generic_draft_reviews SET
                    state='waiting_qualified_contact',
                    reason='sales_referral_prohibited',updated_at=?
                    WHERE email_id=?""",(now_str(),mail["id"]))
            held.append(mail["id"])
            continue
        # A deadline permits a fresh decision, never a release of old bytes.
        # A failed named replacement is NOT proof that the info route is best.
        fallback_ready=(kind=="info" and terminal and attempts>0
                        and decision["decision"]=="keep_info_fallback"
                        and current_status=="done_no_buyer")
        if fallback_ready:
            target=conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=? "
                "ORDER BY id LIMIT 1",
                (mail["customer_id"],str(mail["to_addr"]).strip().lower())).fetchone()
            if target and _verified(dict(target)):
                new_contact_id=target["id"]
            else:
                fallback_ready=False
        if not state.get("held_at"):
            change=conn.execute(
                """UPDATE email_outbox SET review_held_at=?,updated_at=?
                   WHERE id=? AND review_held_at IS NULL AND content_hash=?
                   AND status='awaiting_approval' AND approval_status='awaiting_approval'
                   AND approved_at IS NULL AND scheduled_at IS NULL
                   AND sent_at IS NULL AND smtp_message_id IS NULL""",
                (stamp,stamp,mail["id"],mail["content_hash"]))
            if change.rowcount!=1:
                protected.append(mail["id"])
                continue
            SV.log_change(conn,"email_outbox",mail["id"],"review_held_at",
                          None,stamp,
                          actor="lanjing_generic_review_worker",
                          reason="低优先级通用邮箱稿进入限时联系人复查，最长3工作日或2次真实背调；原稿仍在数据库，没有批准或发送")
            conn.execute(
                "UPDATE lanjing_generic_draft_reviews SET held_at=? WHERE email_id=?",
                (stamp,mail["id"]))
        else:
            stamp=state["held_at"]
        if (state.get("generation_attempts")==1
                and state.get("generation_last_date")==today.isoformat()
                and conn.execute("""SELECT 1 FROM change_log
                    WHERE entity='lanjing_generic_draft_reviews' AND entity_id=?
                      AND field='generation_result'
                      AND (new_value='ai_generation_failed_qev_uncertain'
                           OR new_value LIKE 'ai_generation_failed_procurement_first:%')
                      AND substr(changed_at,1,10)=?
                    LIMIT 1""",(mail["id"],today.isoformat())).fetchone()
                and not conn.execute("""SELECT 1 FROM change_log
                    WHERE entity='lanjing_generic_draft_reviews' AND entity_id=?
                      AND field='generation_attempts'
                      AND reason IN ('QEV rejected before Writer; correct false generation charge',
                                     'Pre-Writer admission rejected; correct false generation charge')
                    LIMIT 1""",(mail["id"],)).fetchone()):
            conn.execute("""UPDATE lanjing_generic_draft_reviews
                SET generation_attempts=0,generation_last_date=NULL,
                    reason='prewrite_dependency:admission_recheck'
                WHERE email_id=? AND generation_attempts=1""",(mail["id"],))
            SV.log_change(conn,"lanjing_generic_draft_reviews",mail["id"],
                          "generation_attempts",1,0,actor="lanjing_generic_review_worker",
                          reason="Pre-Writer admission rejected; correct false generation charge")
            state["generation_attempts"]=0
            state["generation_last_date"]=None
            state["reason"]="prewrite_dependency:admission_recheck"
        next_state=("ready_for_replacement" if eligible_replacement else
                    "ready_for_fallback_rewrite" if fallback_ready else "research")
        conn.execute(
            """UPDATE lanjing_generic_draft_reviews
               SET state=?,research_attempts=?,proposed_contact_id=?,
                   reason=?,updated_at=? WHERE email_id=?""",
            (next_state,attempts,new_contact_id,
             decision["decision"] if eligible_replacement else
             (state["reason"] if str(state.get("reason") or "").startswith("prewrite_dependency:")
              and state.get("proposed_contact_id")==new_contact_id else
              "fallback_rewrite_required") if fallback_ready else
             ("named_affiliation_not_verified" if decision["decision"]==
              "review_named_replacement" else
              "deadline_no_completed_research:"+ (current_status or "not_executed") if terminal and attempts==0 else
              (state["reason"] if str(state.get("reason") or "").startswith("prewrite_dependency:") else
              "research_outcome_pending:"+ (current_status or "not_executed")) if terminal else
              "bounded_contact_research"),
             now_str(),mail["id"]))
        held.append(mail["id"])
        if (eligible_replacement or fallback_ready) and int(state["generation_attempts"])<2 and state["generation_last_date"]!=today.isoformat():
            ready.append({"old_id":mail["id"],"contact_id":new_contact_id,
                          "kind":kind})
    conn.commit()
    return {"ok":True,"reviewed":len(rows),"held":held,"released":released,
            "closed_terminal_originals":closed,
            "corrected_legacy_ai_counts":corrected_released,
            "replacement_ready":ready,"protected":protected,
            "sales_proactive_audit":sales_audit,
            "sent":False,"approved":False}


def _record_prewrite_dependency(conn,review,reason,day,*,risk_reason=None):
    import services as SV
    from db import now_str
    marker="prewrite_dependency:"+reason
    conn.execute("""UPDATE lanjing_generic_draft_reviews
        SET reason=?,updated_at=? WHERE email_id=?
        AND state IN ('ready_for_replacement','ready_for_fallback_rewrite')""",
        (marker,now_str(),review["email_id"]))
    if review.get("reason")!=marker:
        SV.log_change(conn,"lanjing_generic_draft_reviews",review["email_id"],
                      "prewrite_dependency",review.get("reason"),marker,
                      actor="lanjing_generic_review_worker",
                      evidence={"risk_reason":risk_reason,"provider_called":False})
    if reason in ("procurement_first:coverage_or_contact_review","qev_uncertain"):
        # A terminal result without enough coverage, or a route with missing
        # exact-address proof, needs fresh contact evidence rather than copy.
        # Reopen once per held draft; never reset research or paid QEV counts.
        count=_completed_ai_research_count(conn,review["customer_id"],review["started_at"])
        if count<RESEARCH_ATTEMPT_LIMIT and not conn.execute(
                """SELECT 1 FROM change_log WHERE entity='lanjing_generic_draft_reviews'
                   AND entity_id=? AND field='dependency_research_reopened' LIMIT 1""",
                (review["email_id"],)).fetchone():
            stamp=now_str()
            changed=conn.execute("""UPDATE crm_procurement_research SET
                status=CASE WHEN attempt_count<3 THEN 'retry' ELSE 'deferred' END,
                next_due_at=?,updated_at=?
                WHERE customer_id=? AND status='done_no_buyer'""",
                (stamp,stamp,review["customer_id"])).rowcount
            if changed:
                SV.log_change(conn,"lanjing_generic_draft_reviews",review["email_id"],
                              "dependency_research_reopened",None,reason,
                              actor="lanjing_generic_review_worker",
                              evidence={"completed_receipts":count,"paid_qev_recheck":False})
    conn.commit()


def replace_one(conn, old_id: str, *, author=None, day: date | None = None) -> dict:
    """Generate before writing, then replace old and new in ONE transaction.

    author is a synthetic test seam returning (subject, body, 'ai_provider').
    The real implementation uses the standard first-touch Provider and normal
    employee sender snapshot. No deterministic customer mail fallback.
    """
    import email_outbox_service as EOS
    import email_ai_provider as AIP
    import lanjing_verified_research_outreach_service as FIRST_COPY
    import lanjing_initial_outreach_service as FIRST
    import agent_work_service as AWS
    import multi_sales_email_policy as PERSONAL
    import services as SV
    from db import now_str
    day=day or _beijing_today()
    review=conn.execute(
        "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
        (old_id,)).fetchone()
    review=dict(review) if review else None
    if not review or review["state"] not in ("ready_for_replacement","ready_for_fallback_rewrite"):
        return {"created":False,"reason":"not_ready"}
    fallback=review["state"]=="ready_for_fallback_rewrite"
    if (int(review["generation_attempts"])>=2 or
            review["generation_last_date"]==day.isoformat()):
        return {"created":False,"reason":"generation_cooldown_or_limit"}
    oldrow=conn.execute("SELECT * FROM email_outbox WHERE id=?",(old_id,)).fetchone()
    old=dict(oldrow) if oldrow else None
    if (not old or not _unapproved_untouched(old) or
            not _eligible_cold_review(conn,old) or
            old.get("review_held_at")!=review["held_at"] or
            EOS.compute_content_hash(old)!=old["content_hash"]):
        return {"created":False,"reason":"original_changed"}
    customer_row=conn.execute(
        "SELECT * FROM customers WHERE id=?",(old["customer_id"],)).fetchone()
    contact_row=conn.execute(
        "SELECT * FROM contacts WHERE id=? AND customer_id=?",
        (review["proposed_contact_id"],old["customer_id"])).fetchone()
    if not customer_row or not contact_row:
        return {"created":False,"reason":"customer_or_contact_missing"}
    customer,contact=dict(customer_row),dict(contact_row)
    def current_decision():
        count=_completed_ai_research_count(conn,old["customer_id"],review["started_at"])
        return evaluate(conn,old["customer_id"],old["to_addr"],today=day,
                        created_at=review["started_at"],research_attempts=count)
    def fallback_valid(d):
        return (fallback and d["decision"]=="keep_info_fallback"
                and _procurement_state(conn,old["customer_id"])[1]=="done_no_buyer"
                and str(contact.get("email") or "").casefold()==str(old["to_addr"]).casefold())
    decision=current_decision()
    if not fallback_valid(decision) and decision.get("contact_id")!=contact["id"]:
        return {"created":False,"reason":"recipient_priority_changed"}
    if (decision["decision"]=="review_named_replacement"
            and not _confirmed_current_named(contact)):
        return {"created":False,"reason":"named_affiliation_unverified"}
    if ((not fallback_valid(decision) and decision["decision"] not in
            ("review_named_replacement","review_info_replacement"))
            or not _verified(contact)):
        return {"created":False,"reason":"replacement_not_verified"}
    if customer.get("excluded") or customer.get("merged_into"):
        return {"created":False,"reason":"customer_excluded_or_merged"}
    if customer.get("source_primary")=="Prospect Discovery":
        import prospect_discovery_service as DISCOVERY
        quality=DISCOVERY.company_identity_quality(customer.get("name"),customer.get("domain"))
        if quality["suspicious"]:
            return {"created":False,"reason":"customer_identity_research_required",
                    "provider_called":False,"original_unchanged":True}
        import prospect_post_promotion_v3 as POST
        if POST.blocks_business(conn,customer["id"]):
            return {"created":False,"reason":"business_evidence_review",
                    "original_unchanged":True}

    if not old.get("task_id"):
        return {"created":False,"reason":"no_original_task"}
    task=conn.execute(
        "SELECT * FROM tasks WHERE id=? AND customer_id=?",
        (old["task_id"],old["customer_id"])).fetchone()
    if not task or task["status"]!="open":
        return {"created":False,"reason":"task_no_longer_open"}
    if conn.execute(
        """SELECT 1 FROM email_outbox
           WHERE customer_id=? AND lower(trim(to_addr))=? AND id<>?
             AND status IN ('draft','awaiting_approval','approved',
                            'scheduled','sending','sent','sent_archive_failed')
           LIMIT 1""",(old["customer_id"],contact["email"].strip().lower(),old_id)).fetchone():
        return {"created":False,"reason":"recipient_already_contacted_or_pending"}
    original_stamp=(old["content_hash"],old["updated_at"],review["held_at"],
                    contact.get("verified_at"),contact.get("verify_result"))
    sender=PERSONAL.ai_sender_context(conn,old["customer_id"])
    if not sender or (old.get("mailbox_account_id") and
                      sender["mailbox_account_id"]!=old["mailbox_account_id"]) or (
                      old.get("sales_owner_user_id") and
                      sender["user_id"]!=old["sales_owner_user_id"]):
        return {"created":False,"reason":"sender_owner_not_verified"}
    import approval_budget_service as BUDGET
    capacity=BUDGET.check(conn,"email",customer_id=old["customer_id"],
                          owner_user_id=old.get("sales_owner_user_id"))
    if not capacity["allowed"]:
        return {"created":False,"reason":capacity["block_reason"],"provider_called":False,"original_unchanged":True}
    import quickemailverification_service as QEV
    gate=QEV.gate(conn,contact["email"],customer_id=customer["id"],
                  contact_id=contact["id"],lane="generic_review_recovery")
    if not gate["allowed"]:
        reason=str(gate.get("reason") or "qev_verification_pending")
        _record_prewrite_dependency(conn,review,reason,day,
                                    risk_reason=gate.get("risk_reason"))
        return {"created":False,"reason":reason,"provider_called":False,
                "original_unchanged":True}
    # Preserve the authoritative procurement-first admission, including
    # source coverage and optimal route, without spending a Writer slot.
    if fallback:
        import prospect_procurement_first_v3 as STAGE
        admission=STAGE.admission(conn,customer["id"],contact)
        if not admission["allowed"]:
            reason=str(admission.get("reason") or "procurement_first:review")
            _record_prewrite_dependency(conn,review,reason,day)
            return {"created":False,"reason":reason,"provider_called":False,
                    "original_unchanged":True}
    diagnostics={}
    # The existing AI copy service does its own historical-context and product
    # truth checks. A callback is provided only for synthetic test fixtures.
    if conn.in_transaction:
        conn.commit()
    try:
        subject,body,origin=(
            author(conn,customer,contact) if author else
            FIRST_COPY._ai_first_touch_copy(
                conn,customer,contact,parallel_recipient=not fallback,
                rejection_info=diagnostics))
    except Exception as exc:
        subject=body=None
        origin="provider_exception_"+type(exc).__name__
    if str(origin or "").startswith(("qev_","procurement_first:","pre_provider_")) or origin in ("business_evidence_review","provider_quota_wait","provider_unavailable"):
        _record_prewrite_dependency(conn,review,str(origin),day)
        return {"created":False,"reason":origin,"provider_called":False,
                "original_unchanged":True}
    if origin!="ai_provider" or not subject or not body or FIRST.copy_errors(subject,body):
        # Don't erase the useful failure diagnosis and leave the operator
        # guessing why a verified contact never reached review. These are
        # internal reason codes only, not user-visible email claims.
        reason=("ai_generation_failed_"+str(origin or "missing_origin")[:75]
                if origin!="ai_provider"
                else "ai_generation_missing_subject_or_body"
                if not subject or not body else "ai_copy_validation_failed")
        # A failure consumes a generation attempt, never a research attempt.
        # Do not cancel, edit or approve the old draft.
        conn.execute(
            """UPDATE lanjing_generic_draft_reviews SET
               generation_attempts=generation_attempts+1,
               generation_last_date=?,reason=?,updated_at=?
               WHERE email_id=? AND state IN ('ready_for_replacement','ready_for_fallback_rewrite')""",
            (day.isoformat(),reason,now_str(),old_id))
        SV.log_change(conn,"lanjing_generic_draft_reviews",old_id,"generation_result",None,reason,
                      actor="lanjing_generic_review_worker")
        conn.commit()
        return {"created":False,"reason":reason,"original_unchanged":True}
    try:
        # AI copy generation may write provider audit records. Release its
        # transaction before acquiring the atomic old/new replacement lock.
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        freshrow=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                             (old_id,)).fetchone()
        fresh=dict(freshrow) if freshrow else {}
        latest=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (contact["id"],old["customer_id"])).fetchone()
        latest=dict(latest) if latest else {}
        current_review=conn.execute(
            "SELECT * FROM lanjing_generic_draft_reviews WHERE email_id=?",
            (old_id,)).fetchone()
        current_review=dict(current_review) if current_review else {}
        fresh_sender=PERSONAL.ai_sender_context(conn,old["customer_id"])
        if (not _unapproved_untouched(fresh)
                or not _eligible_cold_review(conn,fresh)
                or (fresh.get("content_hash"),fresh.get("updated_at"),
                    fresh.get("review_held_at"),
                    latest.get("verified_at"),latest.get("verify_result"))!=original_stamp
                or current_review.get("state")!=review["state"]
                or current_review.get("proposed_contact_id")!=contact["id"]
                or fresh_sender is None or
                fresh_sender["mailbox_account_id"]!=sender["mailbox_account_id"]
                or fresh_sender.get("signature_hash")!=sender.get("signature_hash")
                or (fresh.get("sales_owner_user_id") and
                    fresh_sender["user_id"]!=fresh["sales_owner_user_id"])
                or (decision["decision"]=="review_named_replacement"
                    and not _confirmed_current_named(latest))):
            raise RuntimeError("original_or_sender_changed")
        latest_decision=current_decision()
        if ((fallback and not fallback_valid(latest_decision))
                or (not fallback and latest_decision.get("contact_id")!=contact["id"])
                or not _verified(latest)
                or str(latest.get("email") or "").casefold()!=str(contact["email"]).casefold()):
            raise RuntimeError("recipient_priority_changed")
        if fallback:
            # Coverage/first-party proof may have changed while Writer ran.
            # Recheck under the original-row lock before cancelling anything.
            admission=STAGE.admission(conn,customer["id"],latest)
            if not admission["allowed"]:
                raise RuntimeError("procurement_admission_changed")
        BUDGET.require_slot(conn,"email",customer_id=old["customer_id"],
                            owner_user_id=old.get("sales_owner_user_id"))
        stamp=now_str()
        cancelled=conn.execute(
            """UPDATE email_outbox SET status='cancelled',
               approval_status='revoked',approved_content_hash=NULL,
               approved_at=NULL,approved_by=NULL,review_held_at=NULL,
               updated_at=?
               WHERE id=? AND content_hash=? AND updated_at=?
                 AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND scheduled_at IS NULL
                 AND sent_at IS NULL AND smtp_message_id IS NULL
                 AND review_held_at=?""",
            (stamp,old_id,old["content_hash"],old["updated_at"],
             review["held_at"])).rowcount
        if cancelled!=1:
            raise RuntimeError("original_concurrent_change")
        provider=AIP.provider_status()
        proposal={"subject":subject,"body":body,
                  "sender_binding":diagnostics.get("sender_binding") or {
                      "user_id":sender["user_id"],
                      "mailbox_account_id":sender["mailbox_account_id"],
                      "signature_hash":sender["signature_hash"]},
                  "provider":{"mode":provider.get("mode") if not author else "codex",
                              "effective_model":provider.get("effective_model")},
                  "prompt_version":"generic-recipient-upgrade-v1",
                  "audit_reason":"限时通用邮箱复查找到更优联系人；仅生成新待审稿",
                  "metadata":{"company_id":"LANJING",
                              "generic_recipient_replacement":{
                                  "source_email_id":old_id,
                                  "source_recipient":old["to_addr"],
                                  "target_contact_id":contact["id"],
                                  "same_recipient_fallback":fallback,
                                  "research_attempts":review["research_attempts"],
                                  "research_started_at":review["started_at"],
                                  "research_outcome":_procurement_state(conn,old["customer_id"])[1],
                                  "coverage_basis":admission.get("coverage_basis") if fallback else None,
                                  "previous_content_hash":old["content_hash"],
                                  "previous_send_at_beijing":old.get("send_at_beijing")},
                              "human_approval_required":True,
                              "new_recipient_new_thread":True,
                              "copy_origin":"ai_provider"}}
        created=AWS._create_email_draft(
            conn,customer,latest,old["task_id"],latest["id"],
            "new_recipient",proposal,actor="lanjing_generic_review_worker")
        if not created.get("created"):
            raise RuntimeError("draft_gate_"+str(created.get("blocked") or "unknown"))
        new_id=created["outbox_id"]
        new=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                              (new_id,)).fetchone())
        errors=(FIRST.approval_errors(conn,new)+
                EOS.outbound_closing_errors(new,conn=conn)+
                EOS.mandatory_ai_source_errors(new,conn))
        if (errors or EOS.compute_content_hash(new)!=new["content_hash"] or
                new.get("in_reply_to") or new.get("sent_at") or
                new.get("scheduled_at") or new.get("approved_at")):
            raise RuntimeError("new_draft_policy_failure")
        conn.execute(
            """UPDATE lanjing_generic_draft_reviews
               SET state='replaced',replacement_email_id=?,
                   generation_attempts=generation_attempts+1,
                   generation_last_date=?,reason='atomic_replacement',
                   updated_at=? WHERE email_id=?""",
            (new_id,day.isoformat(),stamp,old_id))
        SV.log_change(conn,"email_outbox",old_id,"status",
                      "awaiting_approval","cancelled",
                      actor="lanjing_generic_review_worker",
                      reason="新收件人 AI 草稿 "+new_id+
                             " 原子创建成功；旧邮件原文留档，不继承批准/发送")
        SV.log_change(conn,"email_outbox",new_id,"created",None,
                      "awaiting_approval",
                      actor="lanjing_generic_review_worker",
                      reason="替换旧通用邮箱稿 "+old_id+
                             "；重新人工审批，绝不自动发送",
                      evidence={"source_email_id":old_id,"same_recipient_fallback":fallback,
                                "research_attempts":review["research_attempts"],
                                "research_status":_procurement_state(conn,old["customer_id"])[1],
                                "coverage_basis":admission.get("coverage_basis") if fallback else None,
                                "research_started_at":review["started_at"],
                                "completed_receipt_ids":_completed_ai_research_receipts(conn,old["customer_id"],review["started_at"]),
                                "old_subject":old["subject"],"new_subject":new["subject"],
                                "old_content_hash":old["content_hash"],"new_content_hash":new["content_hash"],
                                "old_send_at_beijing":old.get("send_at_beijing"),
                                "new_send_at_beijing":new.get("send_at_beijing")})
        conn.commit()
        return {"created":True,"old_id":old_id,"new_id":new_id,
                "approved":False,"sent":False}
    except Exception as exc:
        conn.rollback()
        if isinstance(exc,BUDGET.ApprovalBudgetExceeded):
            SV.log_change(conn,"lanjing_generic_draft_reviews",old_id,"generation_result",None,
                          "approval_capacity_changed",actor="lanjing_generic_review_worker")
            conn.execute("""UPDATE lanjing_generic_draft_reviews SET generation_last_date=?,
                reason='approval_capacity_changed',updated_at=? WHERE email_id=?
                AND state IN ('ready_for_replacement','ready_for_fallback_rewrite')""",
                (day.isoformat(),now_str(),old_id))
            conn.commit()
            return {"created":False,"reason":"approval_capacity_changed","original_unchanged":True}
        # Do not retry expensive failed replacement on every 3-minute tick.
        # This counter is NOT the procurement research attempt counter.
        stage=(str(exc)[:90] if isinstance(exc,RuntimeError)
               else type(exc).__name__)
        conn.execute(
            """UPDATE lanjing_generic_draft_reviews SET
               generation_attempts=generation_attempts+1,
               generation_last_date=?,reason=?,updated_at=?
               WHERE email_id=? AND state IN ('ready_for_replacement','ready_for_fallback_rewrite')""",
            (day.isoformat(),"replacement_transaction_rolled_back_"+stage,
             now_str(),old_id))
        SV.log_change(conn,"lanjing_generic_draft_reviews",old_id,"generation_result",None,
                      "atomic_rollback_"+stage,actor="lanjing_generic_review_worker")
        conn.commit()
        return {"created":False,"reason":"atomic_rollback_"+stage,
                "original_unchanged":True}


def run_background(*, limit: int = 1) -> dict:
    """Existing orchestrator runs this autonomously; no engineering live-run."""
    from db import get_conn, _running_test_process
    conn=get_conn()
    try:
        result=reconcile_pending(conn,limit=120)
        # Synthetic tests explicitly inject an author into replace_one.
        # Never spend a real AI Provider call from a unit-test process.
        if _running_test_process():
            result["replacement_generation_skipped"]="test_process"
            return result
        converted=[]
        writer_slots=max(0,min(int(limit),2))
        for item in result["replacement_ready"][:12] if writer_slots else []:
            outcome=replace_one(conn,item["old_id"])
            converted.append(outcome)
            if outcome.get("provider_called") is not False:
                writer_slots-=1
            if writer_slots<=0:break
        result["replacements"]=converted
        return result
    finally:
        conn.close()
