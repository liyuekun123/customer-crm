"""Pure owner-scoped email metadata projection for future 4193 CRM timeline.

No IMAP, SMTP, database writes or message body retention.
"""
from __future__ import annotations
from datetime import datetime,timezone
from email.utils import getaddresses,parsedate_to_datetime
from email.header import decode_header,make_header
from email.parser import BytesHeaderParser
import hashlib,re

class TimelineProjectionDenied(ValueError):pass
MAX_HEADER=16384
ADDRESS=re.compile(r'^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$')

def _decode(value):
 try:return str(make_header(decode_header(value or '')))[:500]
 except (UnicodeError,ValueError,LookupError):return ''

def project_headers(raw:bytes,*,owner:str,account:str,sender:str,uid:int)->dict:
 if not isinstance(raw,bytes) or not 0<len(raw)<=MAX_HEADER:
  raise TimelineProjectionDenied('Invalid bounded headers')
 if not isinstance(uid,int) or isinstance(uid,bool) or uid<1 or uid>=2**63:
  raise TimelineProjectionDenied('Invalid UID')
 if not all(isinstance(x,str) and 1<=len(x)<=256 for x in (owner,account,sender)):
  raise TimelineProjectionDenied('Invalid owner scope')
 if not ADDRESS.fullmatch(sender):raise TimelineProjectionDenied('Invalid mailbox sender')
 try:headers=BytesHeaderParser().parsebytes(raw,headersonly=True)
 except (ValueError,UnicodeError):raise TimelineProjectionDenied('Invalid message headers') from None
 def addresses(name):
  return sorted({address.lower() for _,address in getaddresses(headers.get_all(name,[]))
                 if ADDRESS.fullmatch(address)})
 try:
  dt=parsedate_to_datetime(headers.get('Date',''))
  timestamp=dt.astimezone(timezone.utc).isoformat() if dt and dt.tzinfo else None
 except (ValueError,TypeError,OverflowError):timestamp=None
 message_id=str(headers.get('Message-ID','')).strip()[:256]
 references=str(headers.get('References','')).strip()[:1024]
 in_reply_to=str(headers.get('In-Reply-To','')).strip()[:256]
 return {'owner_user_id':owner,'account_id':account,'mailbox':sender.lower(),
         'uid':uid,'source':'imap_header_only','subject':_decode(headers.get('Subject')),
         'from':addresses('From'),'to':addresses('To'),'cc':addresses('Cc'),
         'sent_at_utc':timestamp,'message_id':message_id,
         'in_reply_to':in_reply_to,'references':references,
         'dedupe_key':hashlib.sha256(f'{owner}\0{account}\0{uid}'.encode()).hexdigest(),
         'body_loaded':False,'attachments_loaded':False,'send_enabled':False}
