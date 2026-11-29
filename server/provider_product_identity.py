"""Small reviewed technical identity registry, separate from live seller rights.

Rows require exact canonical grade+CAS; source identity is not a batch
specification, current availability or evidence of buyer use. Extend through
reviewed documents, never via model-generated claims.
"""
from pathlib import Path
import json, hashlib, functools
PATH=Path(__file__).with_name("provider_product_identity.json")

@functools.lru_cache(maxsize=8)
def _load(mtime,size):
    return _parse(PATH.read_bytes())

def _parse(raw):
    data=json.loads(raw)
    return {(r["code"],r["cas"]):r for r in data["records"]},hashlib.sha256(raw).hexdigest()

def _current():
    from postgres_writer_source_versions import pinned_source
    pinned,raw=pinned_source(PATH)
    if pinned:
        if raw is None:raise FileNotFoundError(str(PATH))
        return _parse(raw)
    st=PATH.stat()
    return _load(st.st_mtime_ns,st.st_size)

def revision():
    return _current()[1]

def facts(code,cas):
    row=_current()[0].get((str(code or "").strip().upper(),str(cas or "").strip()))
    if not row:return {}
    return {k:row[k] for k in ("chemical_name","chemical_family","technical_identity_source")}
