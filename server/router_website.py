"""Internal operational endpoints for luokechem.com website inquiry sync."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from urllib.parse import quote

from db import get_conn

import website_inquiry_sync as WIS


router = APIRouter(prefix="/api", tags=["website-inquiries"])


@router.get("/website-inquiries/status")
def website_inquiry_status():
    return WIS.status()


@router.post("/website-inquiries/sync")
def website_inquiry_sync():
    result = WIS.sync_once()
    if not result.get("ok"):
        raise HTTPException(503, result.get("error") or "Website inquiry sync failed")
    return result


@router.get("/website-inquiries/quarantine")
def website_inquiry_quarantine(request: Request, limit: int = 50, offset: int = 0):
    if not getattr(request.state, 'crm_native_signed_admin', False):
        raise HTTPException(403, 'Administrator access required')
    conn = get_conn()
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM website_inbound WHERE status='spam_quarantined'"
        ).fetchone()[0]
        rows = [dict(row) for row in conn.execute(
            """SELECT remote_message_id,company,contact_name,email,phone,content,
                      error,remote_created_at,updated_at
                 FROM website_inbound WHERE status='spam_quarantined'
                ORDER BY remote_message_id DESC LIMIT ? OFFSET ?""",
            (max(1, min(int(limit), 100)), max(0, int(offset))),
        )]
        return {'total': total, 'items': rows}
    finally:
        conn.close()


@router.post("/website-inquiries/quarantine/{message_id}/release")
def release_website_inquiry(message_id: int, request: Request):
    if not getattr(request.state, 'crm_native_signed_admin', False):
        raise HTTPException(403, 'Administrator access required')
    try:
        return WIS.release_quarantined(message_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@router.get('/employee-workspace/website-inquiries/{message_id}/attachment')
def download_website_attachment(message_id: int, request: Request):
    # The signed CRM employee middleware controls access to this route.
    if not getattr(request.state, 'crm_user_id', None):
        raise HTTPException(401, 'CRM employee login required')
    if message_id <= 0:
        raise HTTPException(404, 'Inquiry attachment not found')
    conn = get_conn()
    try:
        row = conn.execute(
            """SELECT w.content,c.owner_user_id
               FROM website_inbound w
               LEFT JOIN customers c ON c.id=w.customer_id
               WHERE w.remote_message_id=? AND w.status=?""",
            (message_id, 'applied')).fetchone()
    finally:
        conn.close()
    # M718: a valid signed employee ID alone does not authorize another
    # person's private quotation/sample attachment. Alex's signed native
    # admin view retains company-wide access; sales sees only own customers.
    if (row and not getattr(request.state,'crm_native_signed_admin',False)
            and row['owner_user_id'] != request.state.crm_user_id):
        raise HTTPException(404, 'Inquiry attachment not found')
    info = WIS.attachment_details(row['content']) if row else None
    if not info:
        raise HTTPException(404, 'Inquiry attachment not found')
    try:
        blob = WIS.fetch_private_attachment(info['token'])
    except WIS.WebsiteInquirySyncError:
        raise HTTPException(503, 'Private attachment retrieval unavailable')
    name = info['label'].split(' (', 1)[0].strip()[:120] or 'attachment'
    return Response(blob, media_type='application/octet-stream', headers={
        'Content-Disposition': "attachment; filename=attachment; filename*=UTF-8''" + quote(name),
        'Cache-Control': 'no-store, private',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': 'sandbox',
    })
