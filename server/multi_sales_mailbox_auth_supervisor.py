"""Single-use signed auth-only child runner. Production deliberately OFF."""
import json,os,secrets,select,subprocess,sys,tempfile,time,threading
from pathlib import Path
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mailbox_ipc_auth as IPC
import multi_sales_mailbox_auth_process_limit as PROCESS_LIMIT

CHILD=Path(__file__).with_name('multi_sales_mailbox_production_readonly_child.py')
class AuthSupervisorDenied(RuntimeError):pass
_LIMIT_LOCK=threading.Lock()
_ATTEMPTS={}
_ACTIVE=set()
WINDOW_SECONDS=600
MAX_ATTEMPTS=3

def _claim(owner,account):
 key=(owner,account)
 now=time.monotonic()
 with _LIMIT_LOCK:
  if key in _ACTIVE:raise AuthSupervisorDenied('IMAP auth already running')
  recent=[t for t in _ATTEMPTS.get(key,()) if now-t<WINDOW_SECONDS]
  if len(recent)>=MAX_ATTEMPTS:raise AuthSupervisorDenied('IMAP auth rate limited')
  _ATTEMPTS[key]=recent+[now]
  _ACTIVE.add(key)
 return key

def _release(key):
 with _LIMIT_LOCK:_ACTIVE.discard(key)

def auth_once(database,root,actor,account,*,synthetic=False,production=False,timeout=8):
 return _auth_once_limited(database,root,actor,account,synthetic=synthetic,production=production,timeout=timeout)

def _auth_once_limited(database,root,actor,account,*,synthetic=False,production=False,timeout=8):
 if not isinstance(timeout,(int,float)) or isinstance(timeout,bool) or not 0<timeout<=15:
  raise AuthSupervisorDenied('Invalid child timeout')
 if synthetic==production:
  raise AuthSupervisorDenied('Exactly one execution mode required')
 if synthetic:
  if os.environ.get('CRM_TEST_MODE')!='1':
   raise AuthSupervisorDenied('Synthetic worker disabled')
  tmp=Path(tempfile.gettempdir()).resolve()
  if any(tmp not in Path(p).resolve().parents for p in (database,root)):
   raise AuthSupervisorDenied('Only temp fixtures permitted')
 else:
  if (os.environ.get('CRM_TEST_MODE')=='1'
      or os.environ.get('CRM_EMPLOYEE_IMAP_AUTH_PROBE_ENABLED')!='1'
      or os.environ.get('LANJING_4193_IMAP_AUTH_COMMISSIONED')!='1'):
   raise AuthSupervisorDenied('Production auth worker not commissioned')
  from multi_sales_mailbox_production_readonly_child import assert_crm_vault_root
  assert_crm_vault_root(Path(root))
 info=HUB.inspect_readonly(database,actor,account)
 spec=RUNTIME.spec_for(info,root)
 if synthetic and not spec.sender.endswith('@example.test'):
  raise AuthSupervisorDenied('Real mailbox prohibited in synthetic mode')
 argv=[sys.executable,str(CHILD),'--synthetic' if synthetic else '--production','--crm-db',str(database),
       '--runtime-root',str(root),'--owner-user-id',actor,'--account-id',account]
 env={'PATH':'/usr/bin:/bin','PYTHONUNBUFFERED':'1',
      'LANJING_4193_PRODUCTION_READONLY_CHILD':'1','TMPDIR':tempfile.gettempdir()}
 if synthetic:env['CRM_TEST_MODE']='1'
 else:
  env['LANJING_4193_IMAP_AUTH_COMMISSIONED']='1'
  # M15 production TLS factory has an independent fail-closed gate.
  env['LANJING_4193_IMAP_SHADOW_ENABLED']='1'
 claim=None
 if production:
  try:claim=PROCESS_LIMIT.claim(Path(root)/'imap_auth_limits',actor,account)
  except PROCESS_LIMIT.ProcessLimitDenied:
   raise AuthSupervisorDenied('IMAP auth unavailable or rate limited') from None
 deadline=time.monotonic()+timeout
 try:process=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,text=True,bufsize=1,env=env)
 except BaseException:
  if claim is not None:PROCESS_LIMIT.release(claim)
  raise AuthSupervisorDenied('Child launch unavailable') from None
 try:
  key=secrets.token_bytes(32)
  process.stdin.write(json.dumps({'ipc_bootstrap_key':key.hex()})+'\n')
  process.stdin.flush()
  ready,_,_=select.select([process.stdout],[],[],max(0,deadline-time.monotonic()))
  if not ready:raise AuthSupervisorDenied('Child startup timed out')
  identity={'account_id':account,'owner':actor,'slot':spec.slot}
  status=IPC.verify(key,identity,json.loads(process.stdout.readline()),set())
  if status!={'phase':'ready','ok':True,'slot':spec.slot,
             'sender':spec.sender,'send_enabled':False}:
   raise AuthSupervisorDenied('Child startup authentication failed')
  request=IPC.sign(key,identity,{'action':'auth_only'})
  process.stdin.write(json.dumps(request)+'\n');process.stdin.flush()
  ready,_,_=select.select([process.stdout],[],[],max(0,deadline-time.monotonic()))
  if not ready:raise AuthSupervisorDenied('Child response timed out')
  receipt=IPC.verify(key,identity,json.loads(process.stdout.readline()),set())
  if receipt.get('request_nonce')!=request['nonce']:
   raise AuthSupervisorDenied('Wrong response nonce')
  result=receipt['result']
  if (set(result)!={'ok','account_id','slot','sender','authenticated',
                    'mail_read','readonly','send_enabled','real_network_used'}
      or result.get('ok') is not True
      or result.get('account_id')!=account or result.get('sender')!=spec.sender
      or result.get('slot')!=spec.slot or result.get('authenticated') is not True
      or result.get('mail_read') is not False or result.get('readonly') is not True
      or result.get('real_network_used') is not production
      or result.get('send_enabled') is not False):
   raise AuthSupervisorDenied('Unsafe child response')
  return result
 except (IPC.IPCDenied,OSError,ValueError,KeyError,TypeError) as exc:
  raise AuthSupervisorDenied('Child IPC unavailable') from None
 finally:
  if process.poll() is None:process.kill()
  process.wait(timeout=5)
  for stream in (process.stdin,process.stdout):
   if stream:stream.close()
  if claim is not None:PROCESS_LIMIT.release(claim)
