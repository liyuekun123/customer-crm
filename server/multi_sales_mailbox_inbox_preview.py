"""Bounded, read-only mailbox header intake for 4193 owner workers.

Never mutate IMAP flags, CRM cursors, SMTP state or customer records.
The caller authorizes the current owner and loads Vault credentials.
UIDVALIDITY is returned; the durable CRM consumer must pin this generation.
"""
from __future__ import annotations
import imaplib
import re
from multi_sales_mailbox_timeline_projection import (
    project_headers, TimelineProjectionDenied, MAX_HEADER,
)

MAX_UID=2**63
MAX_SEARCH=65536
class InboxPreviewDenied(ValueError):pass

def _generation(client):
    typ,data=client.status('INBOX','(UIDVALIDITY UIDNEXT)')
    if typ!='OK' or not isinstance(data,list):
        raise InboxPreviewDenied('IMAP generation unavailable')
    raw=b' '.join(x for x in data if isinstance(x,bytes))
    if len(raw)>4096:
        raise InboxPreviewDenied('IMAP generation response oversized')
    uv=re.search(rb'\bUIDVALIDITY\s+([0-9]+)\b',raw,re.I)
    un=re.search(rb'\bUIDNEXT\s+([0-9]+)\b',raw,re.I)
    if not uv or not un:
        raise InboxPreviewDenied('IMAP generation unavailable')
    generation=uv.group(1).decode('ascii')
    uidnext=int(un.group(1))
    if not 0<int(generation)<MAX_UID or not 0<uidnext<MAX_UID:
        raise InboxPreviewDenied('Invalid IMAP generation')
    return generation,uidnext

def preview(spec,password,*,factory,limit=10,after_uid=None,
            expected_uidvalidity=None):
    """Return newest N headers, or oldest N unseen headers with cursor set.

    Returned next_uid is a suggestion, never a committed cursor. The existing
    CRM inbound service commits verified UIDs with business effects atomically.
    """
    if (type(limit)!=int or not 1<=limit<=25 or
        (after_uid is not None and
         (type(after_uid)!=int or not 0<=after_uid<MAX_UID-1)) or
        not isinstance(password,str) or not password or factory is None):
        raise InboxPreviewDenied('Inbox preview unavailable')
    if (expected_uidvalidity is not None and
        (not isinstance(expected_uidvalidity,str) or
         not re.fullmatch(r'[0-9]{1,19}',expected_uidvalidity))):
        raise InboxPreviewDenied('Invalid generation pin')
    client=None
    try:
        client=factory('imap.hostinger.com',993,timeout=10)
        if client.login(spec.sender,password)[0]!='OK':
            raise InboxPreviewDenied('Inbox auth failed')
        if client.select('INBOX',readonly=True)[0]!='OK':
            raise InboxPreviewDenied('Read-only inbox select failed')
        generation,uidnext=_generation(client)
        if expected_uidvalidity is not None and generation!=expected_uidvalidity:
            raise InboxPreviewDenied('IMAP UIDVALIDITY changed: manual rebase required')
        query='ALL' if after_uid is None else f'UID {after_uid+1}:*'
        status,ids=client.uid('SEARCH',None,query)
        if status!='OK' or not isinstance(ids,list) or len(ids)!=1 or not isinstance(ids[0],bytes):
            raise InboxPreviewDenied('IMAP UID search unavailable')
        if len(ids[0])>MAX_SEARCH:
            raise InboxPreviewDenied('IMAP UID search response oversized')
        fragments=ids[0].split()
        if any(not value.isdigit() for value in fragments):
            raise InboxPreviewDenied('Invalid IMAP UID list')
        numbers=[int(value) for value in fragments]
        if (len(set(numbers))!=len(numbers) or
            any(number<=0 or number>=MAX_UID for number in numbers)):
            raise InboxPreviewDenied('Invalid IMAP UID list')
        filtered=sorted(number for number in numbers
                        if (after_uid is None or number>after_uid)
                        and number<uidnext)
        selected=filtered[-limit:] if after_uid is None else filtered[:limit]
        output=[]
        for uid in selected:
            typ,parts=client.uid('FETCH',str(uid),'(BODY.PEEK[HEADER])')
            if typ!='OK' or not isinstance(parts,list):
                raise InboxPreviewDenied('IMAP header fetch unavailable')
            headers=[part[1] for part in parts if isinstance(part,tuple)
                     and len(part)==2 and isinstance(part[1],bytes)]
            if len(headers)!=1 or not 0<len(headers[0])<=MAX_HEADER:
                raise InboxPreviewDenied('IMAP header size or identity ambiguous')
            entry=project_headers(headers[0],owner=spec.owner_user_id,
                                  account=spec.account_id,sender=spec.sender,uid=uid)
            entry['uidvalidity']=generation
            output.append(entry)
        return {'account_id':spec.account_id,'owner_user_id':spec.owner_user_id,
                'mailbox':spec.sender,'uidvalidity':generation,
                'uidnext':uidnext,'after_uid':after_uid,
                'next_uid':output[-1]['uid'] if output else after_uid,
                'more_available':len(filtered)>len(selected),
                'items':output,'read_only':True,
                'persisted':False,'send_enabled':False}
    except (OSError,imaplib.IMAP4.error,ValueError,TypeError,
            TimelineProjectionDenied,AttributeError):
        raise InboxPreviewDenied('Inbox preview unavailable') from None
    finally:
        if client is not None:
            try:client.logout()
            except Exception:pass
