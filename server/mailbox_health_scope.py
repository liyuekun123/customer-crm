"""Read-only owner-scoped admission evidence for the signed 4193 cutover.

This is a candidate scope, never a send grant or a replacement for transaction
boundary ownership/health checks. Shared dependencies fail closed. No live
network I/O or writes. Callers must obtain real fresh hub health themselves.
"""
from __future__ import annotations

from collections import Counter
import sqlite3

import multi_sales_signed_inbound_health_m716 as HEALTH
import multi_sales_mail_hub_m658 as HUB

STREAMS=("replies","bounces")
HUB_ENDPOINT="http://127.0.0.1:4193"


def hub_ready(health):
    """Shared safety readiness, not the SMTP release switch or send grant."""
    return bool(isinstance(health,dict)
        and health.get("ok") is True
        and health.get("runtime_policy_current") is True
        and health.get("scheduler_paused_for_policy_reload") is False
        and health.get("signed_control_ready") is True
        and health.get("account_isolated") is True
        and health.get("service")=="lanjing-unified-email-hub")


def plan(conn,*,accounts,commissioned,hub_health,key_file,activation_marker,
         alex_account_id,now=None):
    """Return exact account->owner candidates, or a shared failure.

    `accounts` is the trusted cutover configuration (not task/user input);
    `commissioned` is the native worker's current explicit allowlist.
    All scope decisions are ephemeral and must be re-evaluated before effects.
    """
    def blocked(reason):
        return {"global_ready":False,"reason":reason,"eligible":{},"blocked":{}}

    ids=list(accounts.values())
    if (not ids or len(set(ids))!=len(ids) or set(ids)!=set(commissioned)
            or not all(isinstance(x,str) and x for x in ids)):
        return blocked("commissioned_scope_mismatch")
    if not hub_ready(hub_health):
        return blocked("shared_hub_not_ready")
    try:
        # In the 4193 cutover, legacy handoff proof is retired; never use this
        # helper to grant access in the previous 4192 cutover.
        report=HEALTH.audit(conn,accounts=accounts,key_file=key_file,
            activation_marker=activation_marker,alex_account_id=alex_account_id,
            now=now,require_legacy_handoff=False)
        rows=conn.execute("""SELECT b.account_id,b.user_id FROM user_channel_bindings b
            JOIN crm_users u ON u.id=b.user_id
            WHERE b.permission='owner' AND b.active=1 AND u.status='active'
              AND u.role IN ('admin','sales')""").fetchall()
        by_account={a:[] for a in ids}
        for a,u in rows:
            if a in by_account:by_account[a].append(u)
        counts=Counter(u for owners in by_account.values() for u in owners)
        # Missing/corrupt shared signing policy cannot be downgraded into a
        # healthy isolated account. Per-account lack of proof blocks that account.
        reported=report["account_health"]
        if set(reported)!=set(accounts) or any(
            reported[label].get("account_id")!=account for label,account in accounts.items()
        ):
            return blocked("signed_report_scope_mismatch")
        if not all(x.get("mandatory_signed_scans") is True for x in reported.values()):
            return blocked("shared_signing_policy_unavailable")
        eligible={};denied={}
        for label,a in accounts.items():
            item=reported[label];owners=by_account[a]
            if len(owners)!=1 or counts[owners[0]]!=1:
                denied[a]="owner_missing_or_ambiguous";continue
            owner=owners[0]
            try:
                mailbox=HUB._mailbox(conn,owner,a)
            except HUB.MailHubRegistryError:
                denied[a]="mailbox_identity_invalid";continue
            if (mailbox.get("enabled")!=1 or mailbox.get("verification_status")!="verified"
                    or mailbox.get("transport_status")!="ready"
                    or mailbox.get("transport_key")!=HUB_ENDPOINT):
                denied[a]="mailbox_not_ready";continue
            streams=item.get("streams") or {}
            if (not item.get("verified_unique_owner") or not item.get("mandatory_signed_scans")
                    or set(streams)!=set(STREAMS)
                    or any(streams[s].get("healthy") is not True
                           or streams[s].get("last_scan_signed") is not True for s in STREAMS)):
                denied[a]="signed_inbound_not_healthy";continue
            eligible[a]=owner
        return {"global_ready":True,"reason":None,"eligible":eligible,"blocked":denied,
                "checked_at_utc":report["checked_at_utc"]}
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,AttributeError):
        return blocked("shared_evidence_unavailable")


class ScopeRevoked(RuntimeError):
    """No automatic retry or alternative mailbox after scope changes."""


def live_hub_health():
    """Fixed loopback health probe; no mail, credentials, or provider calls."""
    import httpx
    try:
        with httpx.Client(trust_env=False,follow_redirects=False,timeout=3) as client:
            response=client.get(HUB_ENDPOINT+"/health")
            if response.status_code!=200 or len(response.content)>16384:
                return {}
            data=response.json()
            return data if isinstance(data,dict) else {}
    except (httpx.HTTPError,ValueError):
        return {}


class ScopedDraft:
    """Ephemeral first-touch scope. No network I/O while holding DB write lock."""
    def __init__(self,*,owner,account,options,probe=live_hub_health):
        self.owner=owner
        self.account=account
        self.options=options
        self.probe=probe

    def observe(self):
        import time
        return (time.monotonic(),self.probe())

    def require(self,conn,customer_id,observation):
        import time
        import os
        import multi_sales_email_policy as PERSONAL
        import multi_sales_mailbox as MAIL
        import release_drain as DRAIN
        import multi_sales_inbound_worker as WORK
        import crm_runtime_control as CONTROL
        observed,health=observation
        if (not 0<=time.monotonic()-observed<=10 or DRAIN.holding("crm")
                or not CONTROL.automation_enabled()
                or os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED")!="1"
                or os.environ.get("LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED")!="1"
                or os.environ.get("EMAIL_MCP_HTTP_URL")!=HUB_ENDPOINT
                or not WORK.enabled()
                or WORK.native_account_allowlist()!=frozenset(self.options["commissioned"])
                or set(WORK.selected_streams())!=set(STREAMS)
                or not PERSONAL.native_employee_drafts_enabled()
                or not PERSONAL.legacy_alex_retired()):
            raise ScopeRevoked("mailbox_scope_expired_or_paused")
        current=plan(conn,hub_health=health,**self.options)
        if current["eligible"].get(self.account)!=self.owner:
            raise ScopeRevoked("mailbox_scope_revoked")
        row=conn.execute("SELECT owner_user_id FROM customers WHERE id=? AND excluded=0 AND COALESCE(merged_into,'')=''",(customer_id,)).fetchone()
        if not row or row[0]!=self.owner:
            raise ScopeRevoked("customer_scope_changed")
        try:
            identity=MAIL.bound_employee_identity_mailbox(conn,self.owner,self.account)
            if identity.get("id")!=self.account or identity.get("enabled")!=1:
                raise ScopeRevoked("sender_identity_not_ready")
            sender=PERSONAL.ai_sender_context(conn,customer_id)
        except MAIL.MailboxIdentityError as exc:
            raise ScopeRevoked("sender_scope_invalid") from exc
        if not sender or sender.get("user_id")!=self.owner or sender.get("mailbox_account_id")!=self.account:
            raise ScopeRevoked("sender_scope_changed")
        return sender
