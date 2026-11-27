"""M6-13 non-mutating release gate report, NOT an activation API.

This never reads credentials, touches MCP/SMTP/WhatsApp, or enables flags.
Separate employee login pilot, personal draft pilot, and actual outbound pilot.
Avoid falsely treating the existing Alex account as a second independent user.
"""
from __future__ import annotations

import sqlite3


def assess(conn:sqlite3.Connection)->dict:
    users=[dict(r) for r in conn.execute(
        """SELECT u.id,u.username,u.status,
                  c.id AS mailbox_id,c.enabled AS outbound_enabled,
                  c.verification_status AS mailbox_verification,
                  p.status AS transport_status,
                  b.active AS binding_active,
                  (SELECT COUNT(*) FROM email_account_signatures sig
                   WHERE sig.account_id=c.id) AS signature_configured
           FROM crm_users u
           LEFT JOIN user_channel_bindings b
             ON b.user_id=u.id AND b.permission='owner'
           LEFT JOIN channel_accounts c ON c.id=b.account_id AND c.channel='email'
           LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           WHERE u.id<>'usr_alex' ORDER BY u.username"""
    ).fetchall()]
    reasons=[]
    if not users:
        reasons.append("no_real_second_employee_registered")
    login_candidates=0;draft_candidates=0
    accounts=[]
    for user in users:
        blockers=[]
        if user["status"]!="active":
            blockers.append("individual_login_not_active")
        if not user["mailbox_id"]:
            blockers.append("independent_mailbox_not_registered")
        elif user["mailbox_verification"]!="verified" or user["transport_status"]!="ready":
            blockers.append("independent_mcp_identity_not_verified")
        if not user["binding_active"]:
            blockers.append("mailbox_binding_inactive")
        if not blockers:
            login_candidates+=1
        if not user["signature_configured"]:
            blockers.append("personal_signature_missing")
        if not user["outbound_enabled"]:
            blockers.append("personal_outbound_still_disabled")
        if not blockers:
            draft_candidates+=1
        accounts.append({"username":user["username"],"login_candidate":not any(
            b in blockers for b in ("individual_login_not_active",
                "independent_mailbox_not_registered","independent_mcp_identity_not_verified",
                "mailbox_binding_inactive")),
            "draft_candidate":not blockers,"blockers":blockers})
    # Code verification is distinct from a signed login session and E2E test.
    # Never declare a production-capable trial from schema status alone.
    return {
       "ok":True,"read_only":True,"employee_accounts":len(users),
       "login_preflight_candidates":login_candidates,
       "personal_draft_preflight_candidates":draft_candidates,
       "login_shadow_trial_status":"requires_real_employee_authorization_and_browser_E2E",
       "mailbox_sending_trial_status":"blocked_pending_independent_MCP_and_E2E",
       "full_autonomous_multiuser_status":"blocked_mixed_worker_lanes_not_migrated",
       "company_discovery_status":"separate_shared_lane_retained",
       "can_enable_global_multiuser_now":False,
       "recommended_first_trial":"independent_login_and_read_only_customer_scope",
       "staff":accounts,"blockers":reasons,
       "nothing_activated":True,
    }
