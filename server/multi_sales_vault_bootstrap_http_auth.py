"""Dedicated HMAC scope for owner-signed 4193 Vault bootstrap GET."""
import hashlib
import hmac
import re
import time
import multi_sales_mail_hub_m658 as HUB

DOMAIN=b'lanjing.4193.vault-worker-bootstrap.v1'
PREFIX='/_internal/mailboxes/'
SUFFIX='/vault-worker-bootstrap'
class BootstrapAuthDenied(ValueError):pass

def target(account_id):
    HUB.target(account_id)
    return PREFIX+account_id+SUFFIX

def _signature(path,actor,stamp,key):
    material='\n'.join(('GET',path,actor,str(stamp))).encode('utf8')
    derived=hmac.new(HUB._key(key),DOMAIN,hashlib.sha256).digest()
    return hmac.new(derived,material,hashlib.sha256).hexdigest()

def signed_headers(account_id,actor,*,timestamp=None,key=None):
    if not HUB.USERS.fullmatch(actor or ''):raise BootstrapAuthDenied('Invalid actor')
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    return {'x-lanjing-vault-actor':actor,'x-lanjing-vault-time':str(stamp),
            'x-lanjing-vault-mac':_signature(target(account_id),actor,stamp,key)}

def verify_headers(method,path,headers,*,now=None,key=None):
    if method!='GET' or not path.startswith(PREFIX) or not path.endswith(SUFFIX):
        raise BootstrapAuthDenied('Invalid method or path')
    account=path[len(PREFIX):-len(SUFFIX)]
    if target(account)!=path:raise BootstrapAuthDenied('Invalid account')
    actor=headers.get('x-lanjing-vault-actor','')
    raw=headers.get('x-lanjing-vault-time','')
    mac=headers.get('x-lanjing-vault-mac','')
    if (not HUB.USERS.fullmatch(actor) or not re.fullmatch(r'[0-9]{10,12}',raw)
        or not re.fullmatch(r'[a-f0-9]{64}',mac)):
        raise BootstrapAuthDenied('Malformed signature')
    stamp=int(raw)
    if abs((int(time.time()) if now is None else now)-stamp)>30:
        raise BootstrapAuthDenied('Expired signature')
    if not hmac.compare_digest(mac,_signature(path,actor,stamp,key)):
        raise BootstrapAuthDenied('Invalid signature')
    return actor,account
