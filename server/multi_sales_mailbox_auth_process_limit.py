"""Cross-process IMAP AUTH limiter, isolated from CRM production database."""
import fcntl,hashlib,json,os,stat,time
from pathlib import Path

class ProcessLimitDenied(ValueError):pass
WINDOW=600
MAX=3

def _secure_dir(root):
 root=Path(root)
 if root.is_symlink() or not root.is_dir():
  raise ProcessLimitDenied('Limiter directory unavailable')
 st=root.stat()
 if st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
  raise ProcessLimitDenied('Limiter directory unsafe')
 return root

def claim(root,owner,account):
 if not all(isinstance(x,str) and 1<=len(x)<=256 for x in (owner,account)):
  raise ProcessLimitDenied('Invalid mailbox identity')
 parent=_secure_dir(Path(root).parent)
 if Path(root).is_symlink():raise ProcessLimitDenied('Symlinked limiter forbidden')
 try:Path(root).mkdir(mode=0o700,exist_ok=True)
 except OSError:raise ProcessLimitDenied('Limiter directory unavailable') from None
 root=_secure_dir(root)
 name=hashlib.sha256((owner+'\0'+account).encode()).hexdigest()
 path=root/(name+'.json')
 fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
 try:
  st=os.fstat(fd)
  if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
   raise ProcessLimitDenied('Limiter state unsafe')
  try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:raise ProcessLimitDenied('IMAP auth already running') from None
  with os.fdopen(os.dup(fd),'r') as stream:
   try:record=json.load(stream)
   except json.JSONDecodeError:
    if st.st_size:raise ProcessLimitDenied('Limiter state invalid') from None
    record=[]
  if not isinstance(record,list) or len(record)>MAX or any(type(t) not in (int,float) for t in record):
   raise ProcessLimitDenied('Limiter state invalid')
  now=time.time()
  recent=[t for t in record if 0<=now-t<WINDOW]
  if len(recent)>=MAX:raise ProcessLimitDenied('IMAP auth rate limited')
  payload=json.dumps(recent+[now]).encode()
  os.lseek(fd,0,os.SEEK_SET);os.write(fd,payload);os.ftruncate(fd,len(payload));os.fsync(fd)
  return fd
 except BaseException:
  os.close(fd)
  raise

def release(fd):
 if fd is not None:
  fcntl.flock(fd,fcntl.LOCK_UN)
  os.close(fd)
