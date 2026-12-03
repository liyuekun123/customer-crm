"""Lanjing-only, offline first-touch draft review. No transport integration."""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from lanjing_workspace_service import WORK, WorkspaceError
from customer_knowledge_service import history, KnowledgeQueryError
from lanjing_initial_outreach_service import _restriction_errors
from lanjing_country_release_service import has_owner_release
import re


def _db(path=None):
    from database_engine_config import selected_engine
    if selected_engine() == "postgresql" and path is None:
        from database_runtime_factory import open_pg_connection
        from lanjing_workspace_service import _ClosingPGConn
        return _ClosingPGConn(open_pg_connection(read_only=False))
    from database_engine_config import require_legacy_sqlite
    require_legacy_sqlite()
    p=Path(path or WORK).resolve()
    if p.name!='lanjing_crm.db':
        raise WorkspaceError('Only the Lanjing database may contain these drafts')
    c=sqlite3.connect(p)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('''CREATE TABLE IF NOT EXISTS lanjing_first_touch_drafts (
      id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(id),
      recipient TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL, body TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','reviewed')),
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
    return c


def _check_contact(c, customer_id, recipient, *, knowledge_file=None):
    row=c.execute('SELECT * FROM customers WHERE id=?',(customer_id,)).fetchone()
    if not row:raise WorkspaceError('Lanjing customer not found')
    if row['excluded']:raise WorkspaceError('Customer excluded; manual review required')
    link=c.execute('SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?',(customer_id,)).fetchone()
    if not link:raise WorkspaceError('Verified historical customer link required')
    try:
        facts=history(link['legacy_customer_id'],contact_email=recipient,database=knowledge_file)
    except (KnowledgeQueryError, OSError) as e:
        raise WorkspaceError('Historical contact checks unavailable; blocked') from e
    customer=dict(row)
    customer["owner_country_release_approved"]=has_owner_release(c,customer_id)
    errors=_restriction_errors(customer,facts,recipient)
    if errors:
        raise WorkspaceError('；'.join(errors))


def save(customer_id, recipient, subject, body, *, path=None, draft_id=None, knowledge_file=None):
    if not subject.strip() or not body.strip() or len(body)>12000:
        raise WorkspaceError('Subject and body required; body maximum 12000 characters')
    if 'Qingdao Lanjing Chemical' not in body or 'luokechem.com' in body.lower():
        raise WorkspaceError('Lanjing identity required; Luoke identity forbidden')
    recipient=recipient.strip().lower()
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',recipient):
        raise WorkspaceError('Valid recipient required')
    with _db(path) as c:
        _check_contact(c,customer_id,recipient,knowledge_file=knowledge_file)
        now=datetime.now(timezone.utc).isoformat()
        if draft_id:
            cur=c.execute("UPDATE lanjing_first_touch_drafts SET recipient=?,subject=?,body=?,status='draft',updated_at=? WHERE id=? AND customer_id=?",(recipient,subject.strip(),body.strip(),now,draft_id,customer_id))
            if not cur.rowcount:raise WorkspaceError('Draft not found')
        else:
            draft_id='LJD-'+uuid4().hex[:16]
            c.execute('INSERT INTO lanjing_first_touch_drafts(id,customer_id,recipient,subject,body,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',(draft_id,customer_id,recipient,subject.strip(),body.strip(),now,now))
        return {'id':draft_id,'status':'draft','queued':False,'sent':False}


def review(draft_id, *, path=None, knowledge_file=None):
    with _db(path) as c:
        row=c.execute('SELECT d.customer_id,d.recipient,c.excluded FROM lanjing_first_touch_drafts d JOIN customers c ON c.id=d.customer_id WHERE d.id=?',(draft_id,)).fetchone()
        if not row:raise WorkspaceError('Draft not found')
        _check_contact(c,row['customer_id'],row['recipient'],knowledge_file=knowledge_file)
        c.execute("UPDATE lanjing_first_touch_drafts SET status='reviewed',updated_at=? WHERE id=?",(datetime.now(timezone.utc).isoformat(),draft_id))
        return {'id':draft_id,'status':'reviewed','queued':False,'sent':False,'transport_enabled':False}
