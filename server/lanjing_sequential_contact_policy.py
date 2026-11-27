"""Sequential contact rotation: no simultaneous company outreach."""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

VERSION='lanjing-sequential-contact-v2'
WAIT_WORKDAYS=5



def _permanent_recipient_failure(b):
    status=str(b.get('status_code') or '').strip()
    diag=str(b.get('diagnostic') or '').lower()
    import email_bounce_service as B
    if B._sender_reputation_rejection(b):
        return False
    if status in {'5.1.1','5.1.10'}:
        return True
    return status.startswith('5.') and bool(re.search(
        r'\b(?:user unknown|unknown user|no such user|mailbox does not exist|recipient address rejected: user unknown)\b',diag))


def _business_days(start,end):
    day=start.date()
    count=0
    while day<end.date():
        day+=timedelta(days=1)
        if day.weekday()<5:count+=1
    return count


def decision(conn, customer_id, new_contact_id, *, current_email_id=None):
    """Allow recipient failure or sustained silence after a real follow-up."""
    previous=[dict(r) for r in conn.execute("""SELECT id,lower(trim(to_addr)) recipient,status,
       sent_at,smtp_message_id FROM email_outbox WHERE customer_id=? AND id<>?
       AND (sent_at IS NOT NULL OR smtp_message_id IS NOT NULL OR status IN
       ('sent','sent_archive_failed','approved','scheduled','awaiting_approval','sending'))
       ORDER BY id""",(customer_id,current_email_id or '')).fetchall()]
    if not previous:
        return {'allowed':False,'reason':'no_prior_contact'}
    contact=conn.execute('SELECT lower(trim(email)) email FROM contacts WHERE id=? AND customer_id=?',
                         (new_contact_id,customer_id)).fetchone()
    if not contact or not contact['email']:
        return {'allowed':False,'reason':'missing_verified_replacement'}
    replacement=contact['email']
    for old in previous:
        if old['status'] in ('approved','scheduled','awaiting_approval','sending'):
            return {'allowed':False,'reason':'prior_mail_pending','prior_id':old['id']}
        recipient=old['recipient']
        if recipient==replacement:
            return {'allowed':False,'reason':'same_recipient','prior_id':old['id']}
        if not recipient or ',' in recipient or ';' in recipient:
            return {'allowed':False,'reason':'ambiguous_previous_recipients','prior_id':old['id']}
    verified=[]
    for old in previous:
        bounces=[dict(r) for r in conn.execute("""SELECT recipient,status_code,diagnostic,match_status
            FROM email_bounces WHERE outbox_id=? AND lower(trim(recipient))=?""",
            (old['id'],old['recipient'])).fetchall()]
        if any(b['match_status']=='applied' and _permanent_recipient_failure(b) for b in bounces):
            verified.append(old['id'])
    if verified:
        return {'allowed':True,'reason':'verified_recipient_failure','prior_ids':verified,
                'replacement_contact_id':new_contact_id}
    sent=[r for r in previous if r['sent_at'] or r['smtp_message_id']]
    if len(sent)<2:return {'allowed':False,'reason':'followup_required_before_rotation'}
    try:
        times=[datetime.fromisoformat(str(r['sent_at']).replace('Z','+00:00')) for r in sent]
        zone=ZoneInfo('Asia/Shanghai')
        times=[t.replace(tzinfo=zone) if t.tzinfo is None else t.astimezone(zone) for t in times]
        elapsed=_business_days(max(times),datetime.now(zone))
    except (ValueError,TypeError):
        return {'allowed':False,'reason':'missing_send_timestamp'}
    if elapsed<WAIT_WORKDAYS:
        return {'allowed':False,'reason':'waiting_after_followup','elapsed_workdays':elapsed}
    return {'allowed':True,'reason':'no_reply_after_followup',
            'elapsed_workdays':elapsed,'prior_ids':[r['id'] for r in sent],
            'replacement_contact_id':new_contact_id}
