"""M760 isolated signed SMTP phase evidence; never authorizes sending."""
import hashlib,hmac,json,os,sqlite3,tempfile,time
from pathlib import Path
class PhaseDenied(RuntimeError):pass
PHASES=("reserved","smtp_call_entered","smtp_returned","smtp_exception","archive_confirmed")
PREFIX=b"m760:fictional:phase:v1\0"
def canonical(body):
    return json.dumps(body,sort_keys=True,separators=(",",":")).encode()
def sign(key,body):
    return hmac.new(key,PREFIX+canonical(body),hashlib.sha256).hexdigest()
class PhaseJournal:
    def __init__(self,path,key):
        p=Path(path)
        if (os.environ.get("CRM_TEST_MODE")!="1" or not p.is_absolute()
            or Path(tempfile.gettempdir()).resolve() not in p.resolve().parents
            or p.suffix!=".sqlite" or p.is_symlink()
            or not isinstance(key,bytes) or len(key)!=32):
            raise PhaseDenied("Fictional temporary SQLite only")
        self.path=p;self.key=key
        with self.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS phase_events(
                identity TEXT NOT NULL,sequence INTEGER NOT NULL,
                phase TEXT NOT NULL, body TEXT NOT NULL, signature TEXT NOT NULL,
                PRIMARY KEY(identity,sequence))""")
    def db(self):
        c=sqlite3.connect(self.path,timeout=5,isolation_level=None)
        c.execute("PRAGMA busy_timeout=5000")
        return c
    def append(self,identity,account,message_id,payload_hash,phase):
        if (not identity.endswith("@example.test") or account not in
            ("alex@example.test","iris@example.test") or not message_id.endswith("@example.test>")
            or len(payload_hash)!=64 or phase not in PHASES):
            raise PhaseDenied("Invalid synthetic identity/phase")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                last=c.execute("SELECT sequence,phase FROM phase_events WHERE identity=? ORDER BY sequence DESC LIMIT 1",(identity,)).fetchone()
                allowed={None:("reserved",),"reserved":("smtp_call_entered",),
                    "smtp_call_entered":("smtp_returned","smtp_exception"),
                    "smtp_returned":("archive_confirmed",),
                    "smtp_exception":(),"archive_confirmed":()}
                if phase not in allowed[last[1] if last else None]:
                    raise PhaseDenied("Non-monotonic or replayed phase")
                seq=(last[0]+1) if last else 1
                body=dict(identity=identity,account=account,message_id=message_id,
                          payload_hash=payload_hash,phase=phase,sequence=seq)
                if last:
                    prior=json.loads(c.execute("SELECT body FROM phase_events WHERE identity=? AND sequence=1",(identity,)).fetchone()[0])
                    if any(body[k]!=prior[k] for k in ("account","message_id","payload_hash")):
                        raise PhaseDenied("Identity changed")
                c.execute("INSERT INTO phase_events VALUES(?,?,?,?,?)",
                          (identity,seq,phase,canonical(body).decode(),sign(self.key,body)))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK");raise
        return {"phase":phase,"smtp_acceptance_proven":False,"may_retry":False}
    def verify(self,identity):
        with self.db() as c:
            rows=c.execute("SELECT sequence,phase,body,signature FROM phase_events WHERE identity=? ORDER BY sequence",(identity,)).fetchall()
        if not rows:raise PhaseDenied("Missing evidence")
        for seq,phase,raw,sig in rows:
            body=json.loads(raw)
            if body["identity"]!=identity or body["sequence"]!=seq or body["phase"]!=phase or not hmac.compare_digest(sig,sign(self.key,body)):
                raise PhaseDenied("Tampered phase evidence")
        return {"last_phase":rows[-1][1],"count":len(rows),
                "smtp_acceptance_proven":False,"may_retry":False}
