"""M6-03 independent mailbox-signature settings, with zero credential storage.

Only a *verified session* with an active owner binding may edit the signature.
Historical/queued/sent email bytes are never overwritten. Previously approved
but still unsent drafts are sent back to review when signature changes.
"""
from __future__ import annotations

import sqlite3

import email_signature_service as LEGACY_SIGNATURES
import multi_sales_mailbox as MAIL
from db import now_str


class PersonalSignatureError(ValueError):
    pass


def _owned(conn: sqlite3.Connection, actor_user_id: str, account_id: str):
    row = conn.execute(
        """SELECT c.id,c.address_normalized,c.company_id,c.channel,u.status,b.active,
                  b.permission
           FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id
           JOIN crm_users u ON u.id=b.user_id
           WHERE c.id=? AND b.user_id=?""",
        (account_id,actor_user_id),
    ).fetchone()
    if (not row or row[2]!="LANJING" or row[3]!="email"
            or row[4]!="active" or not row[5] or row[6]!="owner"):
        raise PersonalSignatureError("Only this mailbox's active owner can edit its signature")
    return row


def get(conn: sqlite3.Connection, actor_user_id: str, account_id: str) -> dict:
    _owned(conn,actor_user_id,account_id)
    row = conn.execute("SELECT * FROM email_account_signatures WHERE account_id=?",
                       (account_id,)).fetchone()
    if not row:
        return {"account_id":account_id,"configured":False,"signature_text":"",
                "signature_html":"","show_logo":True,"version":0}
    return {**dict(row),"configured":True,
            "show_logo":True, "logo_layout_locked":True}


def preview(conn: sqlite3.Connection, actor_user_id: str, account_id: str,
            *, signature_text: str, show_logo: bool) -> dict:
    """Render an UNSAVED personal preview using the SAME SMTP HTML builder.

    This is read-only, account-owner scoped and never changes drafts, their
    approved content hashes, or the configured signature version.
    """
    _owned(conn,actor_user_id,account_id)
    text=str(signature_text or "").strip()
    if not text or len(text)>5000:
        raise PersonalSignatureError("Email signature required (maximum 5000 characters)")
    if not show_logo:
        raise PersonalSignatureError("Company logo and layout are centrally managed")
    return {"signature_text":text,"show_logo":True,
            "preview_html":LEGACY_SIGNATURES.render_signature_html(
                text,True,
                logo_url=LEGACY_SIGNATURES.LANJING_LOGO_URL),
            "saved":False}


def _restyle_unsent_drafts(conn, account_id: str, previous: dict,
                          new_text: str, new_html: str,
                          new_hash: str) -> tuple[int,int]:
    """Synchronize old, PROVEN signature suffixes, not buyer-authored text.

    This also repairs a previous signature-version drift: if a staff member
    changed the wording instead of just its CSS, all 11 otherwise safe,
    unapproved drafts were previously left at version N-1. Historical version
    candidates are reconstructed from the account-scoped signature change
    audit, but only accepted when their computed exact HTML+version snapshot
    hash matches the draft. Unknown, edited, held, or handed-off drafts are
    NEVER automatically rewritten or approved.
    """
    import email_outbox_service as EOS
    import hashlib
    import json
    def snapshot_hash(text,html,version,show):
        payload={"signature_text":text,"signature_html":html,
                 "version":int(version),"show_logo":int(show)}
        return hashlib.sha256(json.dumps(
            payload,sort_keys=True,ensure_ascii=False).encode("utf-8")).hexdigest()
    candidates={}
    old_text=str(previous["signature_text"] or "")
    old_html=str(previous["signature_html"] or "")
    if old_text and old_html:
        digest=snapshot_hash(old_text,old_html,previous["version"],previous["show_logo"])
        candidates[digest]=(old_text,old_html)
    # The log records only this mailbox's old and new signature text.
    # Walking backwards keeps version numbers unambiguous; a broken audit
    # chain is discarded rather than guessing which text was approved.
    cursor_text=old_text
    cursor_version=int(previous["version"])
    history=conn.execute("""SELECT old_value,new_value FROM change_log
       WHERE entity='email_account_signatures' AND entity_id=?
         AND field='signature_text' ORDER BY id DESC""",(account_id,)).fetchall()
    for entry in history:
        if entry["new_value"]!=cursor_text or cursor_version<=1:
            break
        cursor_text=str(entry["old_value"] or "")
        cursor_version-=1
        if not cursor_text:break
        for show in (0,1):
            candidate_html=LEGACY_SIGNATURES.render_signature_html(
                cursor_text,bool(show),
                logo_url=LEGACY_SIGNATURES.LANJING_LOGO_URL)
            candidates[snapshot_hash(cursor_text,candidate_html,cursor_version,show)]=(
                cursor_text,candidate_html)
    updated=invalidated=0
    for raw in conn.execute(
        """SELECT * FROM email_outbox WHERE mailbox_account_id=?
           AND status IN ('draft','awaiting_approval','approved')
           ORDER BY id""",(account_id,)).fetchall():
        row=dict(raw)
        if row.get("signature_snapshot_hash")==new_hash:
            continue  # already current; a repeat Save must be side-effect free
        original=candidates.get(row.get("signature_snapshot_hash"))
        if not original:continue
        old_text,old_html=original
        plain=str(row.get("body_text") or "")
        rendered=str(row.get("body_html") or "")
        if (not old_text or not old_html
            or not plain.endswith("\n\n"+old_text)
            or not rendered.endswith(old_html)
            or rendered.count(old_html)!=1
            or row.get("content_hash")!=EOS.compute_content_hash(row)
            or row.get("review_held_at") or row.get("scheduled_at")
            or any(row.get(k) for k in
                   ("sent_at","email_mcp_msgid","smtp_message_id","crm_event_id",
                    "transport_job_account_id"))):
            continue
        if row["status"]=="approved" and not EOS.approval_valid(row):
            continue
        rewritten_plain=plain[:-len(old_text)]+new_text
        styled=rendered[:-len(old_html)]+new_html
        after={**row,"body_text":rewritten_plain,
               "body_html":styled,"signature_snapshot_hash":new_hash}
        digest=EOS.compute_content_hash(after)
        altered=conn.execute(
            """UPDATE email_outbox SET body_text=?,body_html=?,signature_snapshot_hash=?,
                 content_hash=?,status=CASE WHEN status='approved'
                     THEN 'awaiting_approval' ELSE status END,
                 approval_status='awaiting_approval',
                 approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                 approved_by_user_id=NULL,updated_at=?
               WHERE id=? AND mailbox_account_id=? AND status=?
                 AND content_hash=? AND signature_snapshot_hash=?
                 AND scheduled_at IS NULL AND email_mcp_msgid IS NULL
                 AND smtp_message_id IS NULL AND sent_at IS NULL""",
            (rewritten_plain,styled,new_hash,digest,now_str(),row["id"],account_id,
             row["status"],row["content_hash"],row["signature_snapshot_hash"]),
        ).rowcount
        if altered!=1:
            raise RuntimeError("邮件签名同步时检测到并发编辑，事务必须回滚")
        updated+=1
        invalidated+=int(row["approval_status"]=="approved")
    return updated,invalidated


def save(conn: sqlite3.Connection, actor_user_id: str, account_id: str,
         *, signature_text: str, show_logo: bool,
         audit_actor: str | None = None) -> dict:
    _owned(conn,actor_user_id,account_id)
    if not show_logo:
        raise PersonalSignatureError("Company logo and layout are centrally managed")
    text = str(signature_text or "").strip()
    if not text or len(text)>5000:
        raise PersonalSignatureError("Email signature required (maximum 5000 characters)")
    existing=conn.execute("SELECT * FROM email_account_signatures WHERE account_id=?",
                          (account_id,)).fetchone()
    previous=dict(existing) if existing else None
    html=LEGACY_SIGNATURES.render_signature_html(
        text,True,logo_url=LEGACY_SIGNATURES.LANJING_LOGO_URL)
    if previous and (previous["signature_text"],previous["signature_html"],bool(previous["show_logo"])) == (text,html,True):
        # Saving an unchanged signature also repairs older, provably matching
        # never-dispatched drafts. Users should not have to alter their saved
        # signature just to make older awaiting_approval messages current.
        actual=MAIL.signature_snapshot(conn,account_id)
        synced,invalidated=_restyle_unsent_drafts(
            conn,account_id,previous,text,html,actual["snapshot_hash"])
        if synced:
            import services as SV
            SV.log_change(conn,"email_account_signatures",account_id,
                "pending_drafts_signature_sync",None,str(synced),
                reason="Signed owner re-applied existing signature only to exactly "
                       "matched, never-dispatched drafts; no send or approval",
                actor=audit_actor or actor_user_id)
        return {"changed":False,"account_id":account_id,"version":previous["version"],
                "drafts_restyled":synced,"approvals_revoked":invalidated}
    version=int(previous["version"] if previous else 0)+1
    conn.execute(
        """INSERT INTO email_account_signatures(
            account_id,signature_text,signature_html,show_logo,version,
            updated_by_user_id,updated_at) VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(account_id) DO UPDATE SET
            signature_text=excluded.signature_text,
            signature_html=excluded.signature_html,show_logo=excluded.show_logo,
            version=excluded.version,updated_by_user_id=excluded.updated_by_user_id,
            updated_at=excluded.updated_at""",
        (account_id,text,html,1,version,actor_user_id,now_str()),
    )
    # A change to either signature styling or words can sync a draft only if
    # its entire older signature suffix, version snapshot, and content hash
    # are byte-proven; approval is always revoked for changed content.
    drafts_restyled=0
    style_approvals_revoked=0
    if previous:
        snapshot=MAIL.signature_snapshot(conn,account_id)
        drafts_restyled,style_approvals_revoked=_restyle_unsent_drafts(
            conn,account_id,previous,text,html,snapshot["snapshot_hash"])
    # Explicitly revoke approval only for *not yet dispatched* drafts.
    # Historical, scheduled and uncertain emails retain immutable payloads.
    revoked=conn.execute(
        """UPDATE email_outbox SET status='awaiting_approval',
           approval_status='awaiting_approval',approved_content_hash=NULL,
           approved_at=NULL,approved_by=NULL,approved_by_user_id=NULL,
           updated_at=?
           WHERE mailbox_account_id=?
             AND status IN ('draft','awaiting_approval','approved')
             AND approval_status='approved'
             AND email_mcp_msgid IS NULL AND smtp_message_id IS NULL
             AND sent_at IS NULL AND crm_event_id IS NULL
             AND scheduled_at IS NULL AND review_held_at IS NULL
             AND transport_job_account_id IS NULL""",
        (now_str(),account_id),
    ).rowcount
    import services as SV
    SV.log_change(
        conn,"email_account_signatures",account_id,"signature_text",
        previous["signature_text"] if previous else None,text,
        reason=("Personal mailbox signature change; pending approvals revoked, "
                "scheduled/sending/sent messages preserved"),
        actor=audit_actor or actor_user_id,
    )
    return {"changed":True,"account_id":account_id,"version":version,
            "drafts_restyled":drafts_restyled,
            "approvals_revoked":revoked+style_approvals_revoked}
