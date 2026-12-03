"""Generic new-employee mailbox readiness for CRM review-only AI drafting.

Never copy Alex's signature or transport to another employee. All identities
come from active verified owner bindings. Never enable an explicitly disabled
account; no SMTP connection, approval or mail send occurs here.
"""
from __future__ import annotations

from db import get_conn,now_str
import email_signature_service as SIGNATURES
import services as SV


def reconcile(conn, *, limit=20) -> dict:
    rows=conn.execute(
        """SELECT u.id user_id,u.display_name,u.username,a.id account_id,
                  a.address_normalized,a.enabled,a.verification_status,
                  a.health_status,p.status transport_status
           FROM crm_users u JOIN user_channel_bindings b
             ON b.user_id=u.id AND b.active=1 AND b.permission='owner'
           JOIN channel_accounts a ON a.id=b.account_id
           LEFT JOIN mailbox_transport_profiles p
             ON p.mailbox_account_id=a.id
           WHERE u.status='active' AND u.role='sales'
             AND a.company_id='LANJING' AND a.channel='email'
             AND a.verification_status='verified'
             AND lower(trim(u.username))=lower(trim(a.address_normalized))
             AND b.is_default=1
           ORDER BY u.id LIMIT ?""",
        (max(1,min(int(limit),100)),)
    ).fetchall()
    created=[];enabled=[];not_ready=[]
    for r in rows:
        user=dict(r);uid=user["user_id"];account=user["account_id"]
        existing=conn.execute(
            "SELECT 1 FROM email_account_signatures WHERE account_id=?",
            (account,)).fetchone()
        if not existing:
            name=str(user.get("display_name") or "").strip() or uid
            if name.islower():
                name=name.title()
            email=str(user["address_normalized"])
            plain=(f"{name}\nQingdao Lanjing Chemical Co., Ltd.\n"
                   f"Email: {email}\nWeb: www.lanjingchemical.com")
            # Match the company signature layout used by Alex, while keeping
            # the employee's *own* saved name and contact details.
            html=SIGNATURES.render_signature_html(
                plain,show_logo=True,logo_url=SIGNATURES.LANJING_LOGO_URL)
            conn.execute(
                """INSERT INTO email_account_signatures
                   (account_id,signature_text,signature_html,show_logo,
                    version,updated_by_user_id,updated_at)
                   VALUES(?,?,?,?,1,?,?)
                   ON CONFLICT(account_id) DO NOTHING""",
                (account,plain,html,1,uid,now_str()))
            SV.log_change(conn,"email_account_signatures",account,
                          "created",None,"employee_owned_generic_signature",
                          reason="已验证员工独立签名初始化，不继承其他员工电话或个人身份",
                          actor="lanjing_employee_sender_provisioning")
            created.append(uid)
        if user["enabled"]:
            continue
        if user.get("transport_status")!="ready" or user.get("health_status")!="healthy":
            not_ready.append(uid);continue
        explicitly_disabled=conn.execute(
            """SELECT 1 FROM change_log WHERE entity='channel_accounts'
               AND entity_id=? AND field='enabled' AND new_value IN ('0','false')
               AND actor NOT IN ('system','lanjing_employee_sender_provisioning')
               LIMIT 1""",(account,)).fetchone()
        if explicitly_disabled:
            not_ready.append(uid);continue
        changed=conn.execute(
            """UPDATE channel_accounts SET enabled=1
               WHERE id=? AND enabled=0 AND verification_status='verified'
                 AND health_status='healthy'""",(account,)).rowcount
        if changed:
            SV.log_change(conn,"channel_accounts",account,"enabled","0","1",
                          reason="已核验本人账户且独立传输配置为ready；仅允许审批后发送",
                          actor="lanjing_employee_sender_provisioning")
            enabled.append(uid)
    return {"ok":True,"inspected":len(rows),"signatures_created":len(created),
            "verified_accounts_enabled":len(enabled),
            "not_ready":len(not_ready),"sent":False,
            "approved":False}


def run_once(*,limit=20):
    conn=get_conn()
    try:
        result=reconcile(conn,limit=limit)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
