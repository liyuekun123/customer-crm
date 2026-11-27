"""Path-bound synthetic 4193 HTTP authentication; no credential reads."""
import hashlib,hmac,re,time
import multi_sales_mail_hub_m658 as HUB
DOMAIN=b'lanjing.mailhub.4193.synthetic-imap.m19.v1'
SUFFIX='/vault-imap-synthetic'
def target(account):
 if not isinstance(account,str) or not HUB.IDS.fullmatch(account):
  raise HUB.MailHubAuthError('Invalid account')
 return HUB.PREFIX+account+SUFFIX
def _signature(path,actor,stamp,key):
 if not HUB.USERS.fullmatch(actor or ''):raise HUB.MailHubAuthError('Invalid actor')
 material='\n'.join(('GET',path,actor,str(stamp))).encode('ascii')
 secret=hmac.new(HUB._key(key),DOMAIN,hashlib.sha256).digest()
 return hmac.new(secret,material,hashlib.sha256).hexdigest()
def signed_headers(account,actor,*,timestamp=None,key=None):
 path=target(account);stamp=int(time.time() if timestamp is None else timestamp)
 return {'x-lanjing-hub-actor':actor,'x-lanjing-hub-time':str(stamp),'x-lanjing-hub-mac':_signature(path,actor,stamp,key)}
def verify_headers(method,path,headers,*,now=None,key=None):
 if method!='GET' or not path.startswith(HUB.PREFIX) or not path.endswith(SUFFIX):
  raise HUB.MailHubAuthError('Wrong route')
 account=path[len(HUB.PREFIX):-len(SUFFIX)]
 if target(account)!=path:raise HUB.MailHubAuthError('Invalid path')
 stamp_str=str(headers.get('x-lanjing-hub-time') or '')
 if not re.fullmatch(r'[0-9]{10,12}',stamp_str):raise HUB.MailHubAuthError('Invalid timestamp')
 stamp=int(stamp_str)
 if abs(int(time.time() if now is None else now)-stamp)>HUB.ALLOWED_SKEW:
  raise HUB.MailHubAuthError('Expired request')
 actor=str(headers.get('x-lanjing-hub-actor') or '')
 expected=_signature(path,actor,stamp,key)
 if not hmac.compare_digest(expected,str(headers.get('x-lanjing-hub-mac') or '')):
  raise HUB.MailHubAuthError('Invalid signature')
 return actor,account
