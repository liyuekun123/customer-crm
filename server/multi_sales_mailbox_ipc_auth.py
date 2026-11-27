"""Synthetic per-process signed IPC envelopes; no production authorization."""
from __future__ import annotations
import hashlib,hmac,json,secrets,time

class IPCDenied(ValueError):pass

def canonical(data):
    raw=json.dumps(data,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode('ascii')
    if len(raw)>4096:raise IPCDenied('Oversized IPC')
    return raw

def sign(key:bytes,identity:dict,payload:dict,*,nonce=None,issued_at=None):
    envelope={'identity':identity,'payload':payload,'nonce':nonce or secrets.token_hex(16),
              'issued_at':int(time.time()) if issued_at is None else issued_at}
    envelope['mac']=hmac.new(key,canonical(envelope),hashlib.sha256).hexdigest()
    return envelope

def verify(key:bytes,identity:dict,envelope:dict,seen:set,*,now=None):
    if not isinstance(envelope,dict) or set(envelope)!={'identity','payload','nonce','issued_at','mac'}:
        raise IPCDenied('Malformed IPC')
    if envelope['identity']!=identity or not isinstance(envelope['payload'],dict):
        raise IPCDenied('Wrong worker identity')
    nonce=envelope['nonce']; stamp=envelope['issued_at']
    if not isinstance(nonce,str) or len(nonce)!=32 or not isinstance(stamp,int) or isinstance(stamp,bool):
        raise IPCDenied('Invalid IPC nonce/time')
    if abs((int(time.time()) if now is None else now)-stamp)>30 or nonce in seen:
        raise IPCDenied('Expired or replayed IPC')
    signed={k:v for k,v in envelope.items() if k!='mac'}
    expected=hmac.new(key,canonical(signed),hashlib.sha256).hexdigest()
    if not isinstance(envelope['mac'],str) or not hmac.compare_digest(expected,envelope['mac']):
        raise IPCDenied('Bad IPC MAC')
    seen.add(nonce)
    return envelope['payload']
