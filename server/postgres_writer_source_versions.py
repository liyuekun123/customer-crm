"""Versioned external evidence for the isolated recovery Writer.

No production publication is enabled here. The private publication lock is
shared by cooperating publishers and final transactions; arbitrary external
editors are detected by content rechecks, not assumed to honor the lock.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import fcntl
import hashlib
import json
import os
import stat

_PIN=ContextVar("recovery_writer_source_bundle",default=None)

def _key(path):
    return str(Path(path).absolute())

def pinned_source(path):
    bundle=_PIN.get()
    if bundle is None:return False,None
    key=_key(path)
    if key not in bundle.files:raise RuntimeError("recovery_writer_undeclared_source")
    return True,bundle.files[key]

def _root(root):
    root=Path(root).resolve()
    if (os.environ.get("CRM_TEST_MODE")!="1" or root.parent!=Path("/tmp").resolve()
        or not root.name.startswith("crm-pg-rehearsal-")
        or not (root/"REHEARSAL_ONLY").is_file()):
        raise PermissionError("Private source publication root required")
    return root

@contextmanager
def publication_lock(root,*,exclusive=False):
    root=_root(root)
    fd=os.open(root/".writer-source-publication.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"rb") as handle:
        fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)|fcntl.LOCK_NB)
        yield

def _read(path,*,retain):
    path=Path(path)
    try:
        with path.open("rb") as handle:
            before=os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):raise RuntimeError("recovery_writer_source_not_regular")
            digest=hashlib.sha256()
            chunks=[]
            while True:
                chunk=handle.read(1024*1024)
                if not chunk:break
                digest.update(chunk)
                if retain:chunks.append(chunk)
            after=os.fstat(handle.fileno())
        current=path.stat()
    except FileNotFoundError:
        if path.exists():raise RuntimeError("recovery_writer_context_changed")
        return None,None
    def identity(s):return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns
    if identity(before)!=identity(after) or identity(after)!=identity(current):
        raise RuntimeError("recovery_writer_context_changed")
    return (b"".join(chunks) if retain else None),digest.hexdigest()

def _archive_revision(path):
    # The existing KD projection publishes a closed SQLite file by rename.
    # Refuse a live WAL/journal source instead of hashing only its main file.
    for suffix in ("-wal","-journal"):
        if Path(str(path)+suffix).exists():raise RuntimeError("recovery_writer_archive_not_closed")
    _,digest=_read(path,retain=False)
    if digest is None:raise RuntimeError("recovery_writer_archive_missing")
    return digest

class SourceBundle:
    def __init__(self,knowledge):
        from postgres_recovery_history import IsolatedKnowledge
        import provider_product_identity as IDENTITY
        import provider_skill_retrieval as SKILLS
        import luoke_business_context as LBC
        if type(knowledge) is not IsolatedKnowledge:raise PermissionError("Explicit isolated archive required")
        self.archive=knowledge.path
        self.root=_root(self.archive.parent)
        self.identity=_key(IDENTITY.PATH)
        self.paths=dict(LBC.SKILL_PATHS)
        self.files={}
        self.hashes={}
        with publication_lock(self.root):
            for path in sorted({_key(p) for p in SKILLS.source_paths(self.paths)}|{self.identity}):
                self.files[path],self.hashes[path]=_read(path,retain=True)
            if self.files[self.identity] is None:raise RuntimeError("recovery_writer_identity_missing")
            self.archive_hash=_archive_revision(self.archive)
            self.check()
        self.revision=hashlib.sha256(json.dumps({"files":self.hashes,"archive":self.archive_hash,
            "skill_paths":self.paths},sort_keys=True).encode()).hexdigest()

    def check(self):
        import provider_product_identity as IDENTITY
        import luoke_business_context as LBC
        if _key(IDENTITY.PATH)!=self.identity or dict(LBC.SKILL_PATHS)!=self.paths:
            raise RuntimeError("recovery_writer_context_changed")
        if any(_read(path,retain=False)[1]!=digest for path,digest in self.hashes.items()):
            raise RuntimeError("recovery_writer_context_changed")
        if _archive_revision(self.archive)!=self.archive_hash:
            raise RuntimeError("recovery_writer_context_changed")

    @contextmanager
    def pin(self):
        if _PIN.get() is not None:raise RuntimeError("Nested writer source bundle")
        token=_PIN.set(self)
        try:yield self
        finally:_PIN.reset(token)

    @contextmanager
    def verify_current(self):
        with publication_lock(self.root):
            self.check()
            yield

def publish_private(root,source,destination):
    """Candidate atomic publisher for closed files in the private fixture root."""
    root=_root(root)
    source=Path(source).absolute()
    destination=Path(destination).absolute()
    if source.parent!=root or destination.parent!=root or source==destination:
        raise PermissionError("Private sibling publication only")
    if source.is_symlink() or destination.is_symlink() or not source.is_file():
        raise PermissionError("Regular source publication required")
    with publication_lock(root,exclusive=True):
        if source.is_symlink() or destination.is_symlink() or not source.is_file():
            raise PermissionError("Regular source publication required")
        with source.open("rb") as handle:os.fsync(handle.fileno())
        os.replace(source,destination)
        fd=os.open(root,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)
