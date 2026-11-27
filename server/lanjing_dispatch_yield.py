"""Read-only autonomous work supply and commercial-yield observation.

Observation windows use Asia/Shanghai DB timestamps. Counts are *not*
proof of attributable marketing conversions; distinguish stock, events,
and genuinely created approval emails from repeated worker heartbeats.
"""
from __future__ import annotations
import datetime as dt
from zoneinfo import ZoneInfo

VERSION="lanjing-dispatch-yield-v1"


def snapshot(conn, *, now=None):
    now=now or dt.datetime.now(ZoneInfo("Asia/Shanghai"))
    day=now.strftime("%Y-%m-%d")+" 00:00:00"
    end=now.strftime("%Y-%m-%d %H:%M:%S")

    def count(sql, args=()):
        return int(conn.execute(sql,args).fetchone()[0] or 0)

    where=" AND created_at>=? AND created_at<=?"
    contacts=count("""SELECT COUNT(DISTINCT customer_id) FROM contacts
                     WHERE verify_result='通过' AND email_mx=1
                       AND verified_at IS NOT NULL AND is_do_not_send=0""")
    newly_verified=count("""SELECT COUNT(DISTINCT customer_id) FROM contacts
                      WHERE verify_result='通过' AND email_mx=1
                        AND verified_at>=? AND verified_at<=?
                        AND is_do_not_send=0""",(day,end))
    new_profiles=(count("""SELECT COUNT(DISTINCT customer_id)
                        FROM lanjing_retained_company_page_evidence
                        WHERE observed_at>=? AND observed_at<=?""",(day,end))
                  if conn.execute("SELECT 1 FROM sqlite_master WHERE "
                    "type='table' AND name='lanjing_retained_company_page_evidence'"
                    ).fetchone() else 0)
    fit_reviews=(count("""SELECT COUNT(DISTINCT customer_id)
                       FROM lanjing_retained_ai_fit_audit
                       WHERE analyzed_at>=? AND analyzed_at<=?""",(day,end))
                 if conn.execute("SELECT 1 FROM sqlite_master WHERE "
                     "type='table' AND name='lanjing_retained_ai_fit_audit'"
                     ).fetchone() else 0)
    calls=count("""SELECT COUNT(*) FROM provider_call_audit
                    WHERE started_at>=? AND started_at<=?
                      AND task_name IN ('generate_initial_outreach_v1',
                                        'classify_prospect_relevance_v1')""",
                (day,end))
    # Source-specific first-touch workflow metadata differentiates actual
    # sales approval entities from other email draft types and status changes.
    workflow="""(ai_metadata_json LIKE '%lanjing-development-activation-%'
               OR ai_metadata_json LIKE '%lanjing-official-contact-activation-%'
               OR ai_metadata_json LIKE '%selected_legacy_first_touch_v1%')"""
    created=count(f"""SELECT COUNT(*) FROM email_outbox
            WHERE {workflow} AND created_at>=? AND created_at<=?""",(day,end))
    pending=count(f"""SELECT COUNT(*) FROM email_outbox
            WHERE {workflow} AND status='awaiting_approval'""")
    sent=count(f"""SELECT COUNT(*) FROM email_outbox
            WHERE {workflow} AND sent_at>=? AND sent_at<=?""",(day,end))
    return {"ok":True,"version":VERSION,
            "window_start":day,"window_end":end,"read_only":True,
            "verified_contacts_stock":contacts,
            "customers_with_new_verified_contacts":newly_verified,
            "customers_with_new_official_company_evidence":new_profiles,
            "customers_with_ai_fit_verdict_today":fit_reviews,
            "ai_relevance_or_first_touch_calls_today":calls,
            "real_first_touch_outboxes_created_today":created,
            "first_touch_currently_awaiting_approval":pending,
            "first_touch_sent_today":sent,
            "messages_sent_by_metric":False}


def cycle_feedback(*,fit=None,development=None,promoted=None,
                   replacement=None,cold=None,allocation=None):
    """Make no-progress reasons visible without treating checks as success."""
    fit=fit or {};development=development or {}
    promoted=promoted or {};replacement=replacement or {}
    cold=cold or {};allocation=allocation or {}
    blocks={}
    for item in list(promoted.get("items") or [])+list(replacement.get("items") or []):
        key=str(item.get("blocked") or "").strip()
        if key:blocks[key]=blocks.get(key,0)+1
    for reason,n in (fit.get("no_progress_reasons") or {}).items():
        blocks["buyer_fit:"+str(reason)]=int(n)
    drafts=cold.get("drafts") or {}
    return {"ok":True,"read_only_summary":True,
            "capacity_before":allocation,
            "new_warm_tasks":int(development.get("count") or 0),
            "warm_drafts_created":int(promoted.get("created") or 0)
                                 +int(replacement.get("created") or 0),
            "cold_drafts_created":int(drafts.get("created") or 0),
            "ai_fit_provider_calls":int(fit.get("provider_calls") or 0),
            "cold_ai_copy_attempts":int(drafts.get("ai_provider_attempted") or 0),
            "identical_rejects_skipped":int(
                drafts.get("identical_rejections_skipped") or 0),
            "no_progress_reasons":blocks,
            "worker_activity_is_not_buyer_engagement":True,
            "sent":False}
