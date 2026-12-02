"""Persist and apply the CRM-owned outbound email signature.

The SMTP service does not add a webmail signature.  The exact text and HTML
stored in email_outbox are therefore the previewed and dispatched payload.
"""
from __future__ import annotations

import re
from html import escape
from typing import Any

import luoke_business_context as LBC
import services as SV
from db import now_str


COMPANY_ID = "LANJING" if LBC.PUBLIC_BRAND == "lanjing" else "LUOKE"
DEFAULT_SIGNATURE_TEXT = LBC.EMAIL_SIGNATURE_TEXT
DEFAULT_SIGNATURE_HTML = LBC.EMAIL_SIGNATURE_HTML
DEFAULT_SHOW_LOGO = 1
LANJING_LOGO_URL = "https://lanjingchemical.com/template/default/images/brand/lanjing-email-signature.png"
DEFAULT_LOGO_URL = (
    LANJING_LOGO_URL
    if LBC.PUBLIC_BRAND == "lanjing"
    else "https://luokechem.com/template/default/images/brand/luoke-email-signature.png"
)
_TOKEN_RE = re.compile(r"(https?://[^\s]+|www\.[^\s]+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def _ensure_table(conn) -> None:
    from database_access import db_dialect
    if db_dialect(conn) == "postgresql":
        return
    conn.execute(
        """CREATE TABLE IF NOT EXISTS email_signature_settings(
               company_id TEXT PRIMARY KEY,
               signature_text TEXT NOT NULL,
               signature_html TEXT NOT NULL,
               show_logo INTEGER NOT NULL DEFAULT 1 CHECK(show_logo IN (0,1)),
               version INTEGER NOT NULL DEFAULT 1,
               updated_at TEXT NOT NULL,
               updated_by TEXT
           )"""
    )


def _linked_line(value: str) -> str:
    parts: list[str] = []
    pos = 0
    for match in _TOKEN_RE.finditer(value):
        parts.append(escape(value[pos:match.start()]))
        token = match.group(0)
        if "@" in token and not token.lower().startswith(("http://", "https://")):
            href = "mailto:" + token
        else:
            href = token if token.lower().startswith(("http://", "https://")) else "https://" + token
        parts.append(
            f'<a href="{escape(href, quote=True)}" style="color:#08769d;text-decoration:none;">'
            f'{escape(token)}</a>'
        )
        pos = match.end()
    parts.append(escape(value[pos:]))
    return "".join(parts)


def render_signature_html(signature_text: str, show_logo: bool = True,
                          *, logo_url: str | None = None) -> str:
    text = str(signature_text or "").strip()
    lines = text.splitlines() or [""]
    rendered: list[str] = []
    for index, line in enumerate(lines):
        content = _linked_line(line)
        style = "font-size:14px;font-weight:600;color:#001D73;" if index == 0 else ""
        rendered.append(f'<div style="{style}">{content or "&nbsp;"}</div>')
    logo = ""
    if show_logo:
        logo = f"""<td bgcolor="#ffffff" style="vertical-align:middle;padding:8px 14px 8px 0;border-right:1px solid #d9e3e8;background-color:#ffffff !important;background-image:linear-gradient(#ffffff,#ffffff);">
      <a href="https://lanjingchemical.com/" style="text-decoration:none;">
        <img src="{escape(logo_url or DEFAULT_LOGO_URL, quote=True)}" width="184" height="58"
             alt="LANJING CHEMICAL"
             style="display:block;width:184px;height:58px;border:0;outline:none;text-decoration:none;">
      </a>
    </td>"""
    left_padding = "14px" if show_logo else "0"
    return f"""<table cellpadding="0" cellspacing="0" border="0" role="presentation" bgcolor="#ffffff"
       style="border-collapse:collapse;font-family:Arial,Helvetica,sans-serif;color:#22334a;background-color:#ffffff !important;">
  <tr>
    {logo}
    <td bgcolor="#ffffff" style="vertical-align:middle;padding:0 0 0 {left_padding};font-size:13px;line-height:20px;background-color:#ffffff !important;background-image:linear-gradient(#ffffff,#ffffff);">
      {''.join(rendered)}
    </td>
  </tr>
</table>"""


def seed_defaults(conn) -> None:
    from database_access import sql_for
    _ensure_table(conn)
    conn.execute(
        sql_for(
            conn,
            sqlite="""INSERT OR IGNORE INTO email_signature_settings(
                   company_id,signature_text,signature_html,show_logo,version,updated_at,updated_by
               ) VALUES(?,?,?,?,1,?,?)""",
            pg="""INSERT INTO email_signature_settings(
                   company_id,signature_text,signature_html,show_logo,version,updated_at,updated_by
               ) VALUES(%s,%s,%s,%s,1,%s,%s)
               ON CONFLICT (company_id) DO NOTHING""",
        ),
        (
            COMPANY_ID,
            DEFAULT_SIGNATURE_TEXT,
            DEFAULT_SIGNATURE_HTML,
            DEFAULT_SHOW_LOGO,
            now_str(),
            "system-default",
        ),
    )


def get_settings(conn) -> dict[str, Any]:
    seed_defaults(conn)
    row = conn.execute(
        "SELECT * FROM email_signature_settings WHERE company_id=?", (COMPANY_ID,)
    ).fetchone()
    out = dict(row)
    out["show_logo"] = bool(out.get("show_logo"))
    out["default_signature_text"] = DEFAULT_SIGNATURE_TEXT
    out["preview_html"] = out["signature_html"]
    out["active_pre_send_drafts"] = conn.execute(
        """SELECT COUNT(*) FROM email_outbox
           WHERE status IN ('draft','awaiting_approval','approved')"""
    ).fetchone()[0]
    return out


def load_runtime(conn) -> dict[str, Any]:
    settings = get_settings(conn)
    LBC.EMAIL_SIGNATURE_TEXT = settings["signature_text"]
    LBC.EMAIL_SIGNATURE_HTML = settings["signature_html"]
    return settings


def _remove_exact_suffix(value: str, signatures: list[str]) -> str:
    text = str(value or "").strip()
    for signature in sorted({str(x or "").strip() for x in signatures if str(x or "").strip()}, key=len, reverse=True):
        if text == signature:
            return ""
        suffix = "\n\n" + signature
        if text.endswith(suffix):
            return text[:-len(suffix)].rstrip()
    return LBC.strip_email_signature(text, signatures[0] if signatures else None)


def repair_known_stale_signature_drafts(conn, *, apply: bool = False) -> dict[str, Any]:
    """Repair only byte-identifiable old-default Lanjing drafts, without sending.

    A changed human-authored HTML body, reply thread, in-flight/sent message,
    unknown signature or stale content hash is never rewritten.  Previously
    approved drafts become awaiting_approval and require a fresh human review.
    Caller owns the transaction and must commit explicitly.
    """
    import email_outbox_service as EOS

    if LBC.PUBLIC_BRAND != "lanjing":
        raise ValueError("仅允许澜晶签名修复")
    setting = conn.execute(
        "SELECT signature_text,signature_html FROM email_signature_settings "
        "WHERE company_id='LANJING'"
    ).fetchone()
    if not setting:
        raise ValueError("缺少澜晶默认签名配置")
    current_text, current_html = setting["signature_text"], setting["signature_html"]
    rows = conn.execute(
        """SELECT * FROM email_outbox
           WHERE status IN ('draft','awaiting_approval','approved') ORDER BY id"""
    ).fetchall()
    eligible, skipped = [], []
    for raw in rows:
        row = dict(raw)
        if EOS.signature_payload_consistent(row, conn):
            continue
        if (row.get("reply_to_inbound_id")
                or row.get("smtp_message_id") or row.get("email_mcp_msgid")
                or row.get("crm_event_id") or row.get("sent_at")):
            skipped.append((row["id"], "thread_or_external_dispatch"))
            continue
        plain = str(row.get("body_text") or "").strip()
        if (not DEFAULT_SIGNATURE_TEXT.strip()
                or not plain.endswith("\n\n" + DEFAULT_SIGNATURE_TEXT.strip())):
            skipped.append((row["id"], "unknown_or_edited_text_signature"))
            continue
        expected_old_html = LBC.ensure_email_html_signature(
            plain, DEFAULT_SIGNATURE_TEXT, DEFAULT_SIGNATURE_HTML
        )
        if str(row.get("body_html") or "") != expected_old_html:
            skipped.append((row["id"], "edited_html"))
            continue
        if row.get("content_hash") != EOS.compute_content_hash(row):
            skipped.append((row["id"], "content_hash_drift"))
            continue
        if row.get("status") == "approved" and (
                row.get("approval_status") != "approved"
                or row.get("approved_content_hash") != row.get("content_hash")):
            skipped.append((row["id"], "approval_hash_drift"))
            continue
        authored = plain[:-(len(DEFAULT_SIGNATURE_TEXT.strip()) + 2)].rstrip()
        new_text = LBC.ensure_email_signature(authored, current_text)
        new_html = LBC.ensure_email_html_signature(authored, current_text, current_html)
        after = {**row, "body_text": new_text, "body_html": new_html}
        new_hash = EOS.compute_content_hash(after)
        eligible.append((row, new_text, new_html, new_hash))
    if apply:
        for old, new_text, new_html, new_hash in eligible:
            updated = conn.execute(
                """UPDATE email_outbox SET
                     body_text=?,body_html=?,content_hash=?,
                     status=CASE WHEN status='approved'
                          THEN 'awaiting_approval' ELSE status END,
                     approval_status='awaiting_approval',
                     approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                     updated_at=?
                   WHERE id=? AND status=? AND content_hash=?""",
                (new_text, new_html, new_hash, now_str(),
                 old["id"], old["status"], old["content_hash"]),
            ).rowcount
            if updated != 1:
                raise RuntimeError("草稿发生并发变化，停止并回滚签名修复")
            SV.log_change(
                conn, "email_outbox", old["id"], "signature",
                "old_lanjing_default", "current_lanjing_settings",
                reason="仅修复旧版签名，更新文本/HTML及审批哈希；原批准作废，禁止自动发送",
                actor="signature_repair",
            )
    return {
        "eligible": len(eligible), "updated": len(eligible) if apply else 0,
        "ids": [old["id"] for old, *_ in eligible],
        "skipped": [{"id": id, "reason": why} for id, why in skipped],
        "sent": False, "approved": False,
    }


def save_settings(conn, signature_text: str, show_logo: bool, actor: str = "web") -> dict[str, Any]:
    text = str(signature_text or "").strip()
    if not text:
        raise ValueError("邮件签名不能为空")
    if len(text) > 5000:
        raise ValueError("邮件签名最多 5000 个字符")
    old = get_settings(conn)
    next_show_logo = bool(show_logo)
    html = render_signature_html(text, next_show_logo)
    html_only = (text == old["signature_text"]
                 and next_show_logo == bool(old["show_logo"]))
    # An HTML-only design fix must be saveable without changing a user's
    # signature text or touching an already-approved/sent email payload.
    if html_only and html == old["signature_html"]:
        old.update(changed=0, drafts_updated=0, approvals_invalidated=0, html_only_skipped=0)
        return old
    version = int(old.get("version") or 1) + 1
    now = now_str()
    conn.execute(
        """UPDATE email_signature_settings
              SET signature_text=?,signature_html=?,show_logo=?,version=?,updated_at=?,updated_by=?
            WHERE company_id=?""",
        (text, html, int(next_show_logo), version, now, actor, COMPANY_ID),
    )
    SV.log_change(
        conn,
        "email_signature_settings",
        COMPANY_ID,
        "signature_html" if html_only else "signature_text",
        old.get("signature_html") if html_only else old.get("signature_text"),
        html if html_only else text,
        reason=("CRM 邮件签名 HTML 白底样式更新；不更改历史邮件"
                if html_only else "CRM 工具页更新默认邮件签名"),
        actor=actor,
    )
    # Signature settings are a template for FUTURE drafts, never an instruction
    # to rewrite an already-authored email. In particular, outbound follow-ups
    # contain a verifiable quoted parent after the signature; rebuilding them
    # as fresh mail destroys that quote and disables thread verification.
    # Existing reviewed/approved/scheduled payloads retain their own bytes,
    # hashes, thread headers and approval state.
    refresh = {"drafts_updated": 0, "approvals_invalidated": 0,
               "html_only_skipped": 0}
    LBC.EMAIL_SIGNATURE_TEXT = text
    LBC.EMAIL_SIGNATURE_HTML = html
    conn.commit()
    out = get_settings(conn)
    out.update(changed=1, **refresh)
    return out

