"""KD-01: deterministic shared customer knowledge projection from immutable Luoke archive.

Reads only the FZ-01 archive. Writes a separate replaceable index; it does
NOT modify the old CRM nor create Lanjing commercial progress.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "backups/luoke_archive"
SOURCE_FILE = SOURCE_DIR / "luoke_crm.db"
MANIFEST_FILE = SOURCE_DIR / "manifest.json"
TARGET_FILE = ROOT / "server/data/customer_knowledge.db"
PRODUCT_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:AO[- ]?(?:1010|1076|168|1330|626|1520|1035)|"
    r"HALS[- ]?(?:770|944|622|123|783)|UV[- ]?(?:531|328|329|P|234)|"
    r"BDP|DBDPE|BDDP|BPS|ADP|FR[- ]?[0-9]{2,6}[A-Z]?|KV10)(?![A-Za-z0-9])",
    re.I,
)
EMAIL_PATTERN = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
EXPLICIT_STOP_PATTERN = re.compile(
    r"\b(?:unsubscribe|stop\s+(?:contacting|emailing|sending)|"
    r"do\s+not\s+(?:contact|email|message)|remove\s+me\s+from\s+your\s+list|"
    r"please\s+never\s+contact)\b|"
    r"不要再联系|不要再发|拒绝接收|退订邮件|请勿联系",
    re.I,
)
REJECTION_PATTERN = re.compile(
    r"已有固定供应商|仅本地采购|本地采购|not interested|"
    r"local\s+suppli|existing\s+supplier|not\s+looking",
    re.I,
)
BAD_MAIL_PATTERN = re.compile(
    r"\b(?:bounce|undeliverable|invalid\s+email|nonexistent|hard\s+bounce)\b|"
    r"退信|无MX|语法非法|邮箱不存在|永久禁发|账号不存在|帳號不存在",
    re.I,
)
SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE metadata(
 key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE organizations(
 company_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, business_mode TEXT NOT NULL
);
CREATE TABLE customer_identity(
 identity_id TEXT PRIMARY KEY,
 legacy_customer_id TEXT NOT NULL UNIQUE,
 name TEXT NOT NULL,
 normalized_name TEXT NOT NULL,
 domain TEXT,
 country TEXT,
 customer_type TEXT,
 alias_text TEXT,
 source_company_id TEXT NOT NULL DEFAULT 'LUOKE',
 legacy_status TEXT,
 legacy_last_touch_at TEXT,
 legacy_excluded INTEGER NOT NULL DEFAULT 0,
 legacy_exclude_reason TEXT
);
CREATE INDEX customer_identity_domain_idx ON customer_identity(domain);
CREATE INDEX customer_identity_name_idx ON customer_identity(normalized_name);
CREATE TABLE contact_identity(
 identity_id TEXT PRIMARY KEY,
 customer_identity_id TEXT NOT NULL REFERENCES customer_identity(identity_id),
 legacy_contact_id TEXT NOT NULL UNIQUE,
 name TEXT, role TEXT, role_class TEXT,
 business_email TEXT, phone TEXT, whatsapp TEXT,
 source_evidence TEXT, last_verified_at TEXT,
 legacy_is_do_not_send INTEGER NOT NULL DEFAULT 0,
 legacy_email_status TEXT,
 legacy_verify_result TEXT
);
CREATE INDEX contact_identity_customer_idx ON contact_identity(customer_identity_id);
CREATE TABLE knowledge_evidence(
 evidence_id TEXT PRIMARY KEY,
 customer_identity_id TEXT NOT NULL REFERENCES customer_identity(identity_id),
 legacy_record_type TEXT NOT NULL,
 legacy_record_id TEXT NOT NULL,
 evidence_kind TEXT NOT NULL,
 observed_at TEXT,
 channel TEXT,
 direction TEXT,
 summary TEXT NOT NULL,
 product_codes_json TEXT NOT NULL DEFAULT '[]',
 confidence TEXT NOT NULL DEFAULT 'historical_record',
 source_company_id TEXT NOT NULL DEFAULT 'LUOKE'
);
CREATE INDEX knowledge_evidence_customer_idx
 ON knowledge_evidence(customer_identity_id,observed_at DESC);
CREATE INDEX knowledge_evidence_kind_idx
 ON knowledge_evidence(customer_identity_id,evidence_kind);
CREATE TABLE contact_restrictions(
 restriction_id TEXT PRIMARY KEY,
 customer_identity_id TEXT NOT NULL REFERENCES customer_identity(identity_id),
 legacy_contact_id TEXT,
 channel TEXT NOT NULL,
 address TEXT,
 category TEXT NOT NULL,
 severity TEXT NOT NULL,
 reason TEXT,
 evidence_ref TEXT NOT NULL,
 observed_at TEXT,
 human_review_required INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX contact_restrictions_customer_idx
 ON contact_restrictions(customer_identity_id,severity);
CREATE TABLE knowledge_build_audit(
 archive_sha256 TEXT NOT NULL,
 built_at TEXT NOT NULL,
 customer_count INTEGER NOT NULL,
 contact_count INTEGER NOT NULL,
 evidence_count INTEGER NOT NULL,
 restriction_count INTEGER NOT NULL
);
"""


class KnowledgeProjectionError(RuntimeError):
    pass


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_text(text: Any, limit: int = 1000) -> str:
    return str(text or "").strip()[:limit]


def _tokens(value: Any) -> list[str]:
    tokens = {}
    for match in PRODUCT_PATTERN.finditer(str(value or "")[:5000]):
        token = re.sub(r"\s+", "-", match.group(0)).upper()
        if token.startswith("AO") and "-" not in token:token="AO-"+token[2:]
        if token.startswith("HALS") and "-" not in token:token="HALS-"+token[4:]
        if token.startswith("UV") and "-" not in token and token!="UVP":
            token="UV-"+token[2:]
        tokens[token] = True
    return list(tokens)[:20]


def _name_key(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").casefold())


def _domain_key(text: Any) -> str:
    v = str(text or "").strip().lower()
    v = re.sub(r"^https?://", "", v)
    return v.removeprefix("www.").split("/", 1)[0].split(":", 1)[0].strip(".")


def _add_evidence(dest: sqlite3.Connection, *, identity_id: str,
                  source_type: str, record_id: str, kind: str,
                  summary: Any, observed_at: Any = None,
                  channel: Any = None, direction: Any = None,
                  products: Any = None, confidence: str = "historical_record") -> None:
    excerpt = _safe_text(summary, 1300)
    if not excerpt:
        return
    key = f"LUOKE:{source_type}:{record_id}:{kind}"
    dest.execute(
        "INSERT OR IGNORE INTO knowledge_evidence "
        "(evidence_id,customer_identity_id,legacy_record_type,legacy_record_id,"
        "evidence_kind,observed_at,channel,direction,summary,product_codes_json,confidence) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (key,identity_id,source_type,str(record_id),kind,
         _safe_text(observed_at,64),_safe_text(channel,32),
         _safe_text(direction,32),excerpt,
         json.dumps(_tokens(str(products or "")+" "+excerpt),ensure_ascii=False),
         confidence),
    )


def _restriction(conn: sqlite3.Connection, *, customer: str, ref: str,
                 contact: str | None = None, channel: str = "all",
                 address: str | None = None, category: str,
                 severity: str, reason: Any = None,
                 observed_at: Any = None) -> None:
    key = "RESTRICT:"+ref+":"+channel+":"+(address or "")
    conn.execute(
        "INSERT OR IGNORE INTO contact_restrictions "
        "(restriction_id,customer_identity_id,legacy_contact_id,channel,address,"
        "category,severity,reason,evidence_ref,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (key,customer,contact,channel,address,category,severity,
         _safe_text(reason,650),ref,_safe_text(observed_at,64)),
    )


def _validate_archive() -> tuple[str, dict]:
    if not SOURCE_FILE.is_file() or not MANIFEST_FILE.is_file():
        raise KnowledgeProjectionError("FZ-01 final archive missing")
    manifest = json.loads(MANIFEST_FILE.read_text(encoding="utf8"))
    info = manifest.get("snapshots", {}).get("luoke_crm") or {}
    actual = _hash(SOURCE_FILE)
    if manifest.get("final_archive") is not True or actual != info.get("sha256"):
        raise KnowledgeProjectionError("immutable archive SHA-256 mismatch; refuse projection")
    if SOURCE_FILE.resolve() == (ROOT / "server/data/luoke_crm.db").resolve():
        raise KnowledgeProjectionError("would read live legacy CRM DB")
    return actual, manifest


def project(*, destination: Path | None = None) -> dict:
    """Atomic deterministic projection; interrupted build never replaces index."""
    sha, manifest = _validate_archive()
    destination = (destination or TARGET_FILE).resolve()
    if destination == SOURCE_FILE.resolve():
        raise KnowledgeProjectionError("cannot write archive")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        # Safe to rebuild without touching live CRM or old archive.
        if not destination.is_file():
            raise KnowledgeProjectionError("projection target is not a file")
    fd, tmp_name = tempfile.mkstemp(prefix=".kd01_build_",suffix=".db",dir=destination.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    os.chmod(tmp,0o600)
    try:
        conn = sqlite3.connect("file:"+str(SOURCE_FILE.resolve())+"?mode=ro",uri=True,timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        dest = sqlite3.connect(tmp)
        try:
            dest.executescript(SCHEMA)
            dest.execute("BEGIN")
            dest.executemany(
                "INSERT INTO organizations VALUES(?,?,?)",
                [("LUOKE","Qingdao Luoke Chemical Co., Ltd.","archived"),
                 ("LANJING","Qingdao Lanjing Chemical Co., Ltd.","active")],
            )
            dest.execute("INSERT INTO metadata VALUES('source_snapshot_sha256',?)",(sha,))
            dest.execute("INSERT INTO metadata VALUES('source_company','LUOKE')")
            dest.execute("INSERT INTO metadata VALUES('lanjing_new_relation_default','not_contacted')")
            now=datetime.now(timezone.utc).isoformat()
            dest.execute("INSERT INTO metadata VALUES('built_at',?)",(now,))
            valid_customers=set()
            for row in conn.execute(
                "SELECT id,name,norm_name,domain,country,customer_type,aliases,status,"
                "last_touch_at,excluded,exclude_reason,notes,profile_md FROM customers"
            ):
                x=dict(row); ident="KID:"+str(x["id"])
                dest.execute(
                    "INSERT INTO customer_identity VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ident,x["id"],_safe_text(x["name"],420),
                     _name_key(x.get("norm_name") or x["name"]),
                     _domain_key(x.get("domain")),x.get("country"),
                     _safe_text(x.get("customer_type"),250),
                     _safe_text(x.get("aliases"),800),"LUOKE",
                     x.get("status"),x.get("last_touch_at"),
                     int(bool(x.get("excluded"))),
                     _safe_text(x.get("exclude_reason"),850)),
                )
                valid_customers.add(x["id"])
                if x.get("profile_md"):
                    _add_evidence(dest,identity_id=ident,source_type="customer",
                                  record_id=x["id"],kind="company_profile",
                                  summary=x["profile_md"],confidence="legacy_profile_needs_validation")
                if x.get("notes"):
                    _add_evidence(dest,identity_id=ident,source_type="customer",
                                  record_id=x["id"],kind="legacy_customer_notes",
                                  summary=x["notes"],confidence="legacy_notes_not_verified")
                if x.get("excluded") or x.get("status") in {"不再开发","无效联系人"}:
                    reason = str(x.get("exclude_reason") or "")
                    # Import/source exclusions and merged duplicates are NOT evidence
                    # that the customer opted out. They require manual policy review.
                    explicit=bool(EXPLICIT_STOP_PATTERN.search(reason))
                    _restriction(
                        dest,customer=ident,ref="LUOKE:customer:"+x["id"],
                        category="explicit_opt_out" if explicit else "legacy_exclusion_needs_review",
                        severity="hard_block" if explicit else "manual_review_hold",
                        reason=reason or x.get("status"),
                    )
            for row in conn.execute(
                "SELECT id,customer_id,name,role,role_class,email,phone,whatsapp,"
                "source,verified_at,is_do_not_send,email_status,verify_result "
                "FROM contacts"
            ):
                x=dict(row)
                if x["customer_id"] not in valid_customers:continue
                ident="KID:"+x["customer_id"]
                dest.execute(
                    "INSERT INTO contact_identity VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("KC:"+x["id"],ident,x["id"],
                     _safe_text(x.get("name"),200),_safe_text(x.get("role"),220),
                     _safe_text(x.get("role_class"),100),_safe_text(x.get("email"),350),
                     _safe_text(x.get("phone"),120),_safe_text(x.get("whatsapp"),120),
                     _safe_text(x.get("source"),250),_safe_text(x.get("verified_at"),64),
                     int(bool(x.get("is_do_not_send"))),
                     _safe_text(x.get("email_status"),450),
                     _safe_text(x.get("verify_result"),150)),
                )
                bad_status=bool(BAD_MAIL_PATTERN.search(
                    " ".join(str(x.get(k) or "") for k in ("email_status","verify_result"))
                ))
                if x.get("is_do_not_send") or bad_status:
                    mails=EMAIL_PATTERN.findall(str(x.get("email") or ""))
                    # No address => still enforce contact-level block.
                    for addr in mails or [None]:
                        _restriction(
                            dest,customer=ident,contact=x["id"],channel="email",
                            address=addr.lower() if addr else None,
                            ref="LUOKE:contact:"+x["id"],
                            category="legacy_do_not_send" if x.get("is_do_not_send")
                                     else "historical_undeliverable",
                            severity="hard_block",reason=
                            x.get("email_status") or x.get("verify_result") or "Legacy DNC",
                            observed_at=x.get("verified_at"),
                        )
            for row in conn.execute(
                "SELECT id,customer_id,channel,direction,event_type,occurred_at_bj,"
                "subject,summary,body,related_products,outcome FROM events"
            ):
                x=dict(row)
                if x.get("customer_id") not in valid_customers:continue
                ident="KID:"+x["customer_id"]
                summary=" | ".join(filter(None,[
                    _safe_text(x.get("event_type"),70),
                    _safe_text(x.get("subject"),220),
                    _safe_text(x.get("summary"),680),
                    _safe_text(x.get("outcome"),220),
                    _safe_text(x.get("body") if x.get("direction")=="in" else None,450)
                ]))
                _add_evidence(dest,identity_id=ident,source_type="event",
                              record_id=x["id"],kind="customer_reply" if x.get("direction")=="in"
                              else "luoke_sales_event",summary=summary,
                              observed_at=x.get("occurred_at_bj"),channel=x.get("channel"),
                              direction=x.get("direction"),products=x.get("related_products"),
                              confidence="customer_message_evidence" if x.get("direction")=="in"
                              else "legacy_sales_record")
                if x.get("direction")=="in" and EXPLICIT_STOP_PATTERN.search(summary):
                    _restriction(dest,customer=ident,ref="LUOKE:event:"+x["id"],
                                 category="customer_explicit_stop",severity="hard_block",
                                 reason=summary,observed_at=x.get("occurred_at_bj"))
                elif x.get("direction")=="in" and REJECTION_PATTERN.search(summary):
                    _restriction(dest,customer=ident,ref="LUOKE:event:"+x["id"],
                                 category="customer_not_interested",
                                 severity="manual_review_hold",
                                 reason=summary,observed_at=x.get("occurred_at_bj"))
            for row in conn.execute(
                "SELECT id,customer_id,from_addr,subject,body_text,received_at_bj,kind "
                "FROM email_inbound"
            ):
                x=dict(row)
                if x.get("customer_id") not in valid_customers:continue
                ident="KID:"+x["customer_id"]
                summary=" | ".join(filter(None,[_safe_text(x.get("subject"),220),
                                              _safe_text(x.get("body_text"),900)]))
                _add_evidence(dest,identity_id=ident,source_type="inbound_email",
                              record_id=x["id"],kind="customer_reply",
                              summary=summary,observed_at=x.get("received_at_bj"),
                              channel="email",direction="in",
                              confidence="historical_customer_message")
                if EXPLICIT_STOP_PATTERN.search(summary):
                    _restriction(dest,customer=ident,ref="LUOKE:inbound_email:"+x["id"],
                                 category="customer_explicit_stop",severity="hard_block",
                                 reason=summary,observed_at=x.get("received_at_bj"))
                elif REJECTION_PATTERN.search(summary):
                    _restriction(dest,customer=ident,ref="LUOKE:inbound_email:"+x["id"],
                                 category="customer_not_interested",
                                 severity="manual_review_hold",
                                 reason=summary,observed_at=x.get("received_at_bj"))
            for row in conn.execute(
                "SELECT id,customer_id,direction,body,created_at FROM whatsapp_inbound"
            ):
                x=dict(row)
                if x.get("customer_id") not in valid_customers:continue
                ident="KID:"+x["customer_id"]
                content=_safe_text(x.get("body"),900)
                _add_evidence(dest,identity_id=ident,source_type="inbound_whatsapp",
                              record_id=x["id"],kind="customer_reply",summary=content,
                              observed_at=x.get("created_at"),channel="whatsapp",
                              direction=x.get("direction"),
                              confidence="historical_customer_message")
                if str(x.get("direction"))=="inbound" and EXPLICIT_STOP_PATTERN.search(content):
                    _restriction(dest,customer=ident,ref="LUOKE:inbound_whatsapp:"+x["id"],
                                 category="customer_explicit_stop",severity="hard_block",
                                 reason=content,observed_at=x.get("created_at"))
            for row in conn.execute(
                "SELECT id,customer_id,product_code,product_name,price,currency,"
                "incoterm,destination,created_at FROM quotes"
            ):
                x=dict(row)
                if x.get("customer_id") not in valid_customers:continue
                pieces=[str(x.get(k) or "") for k in ("product_code","product_name","incoterm","destination")]
                _add_evidence(dest,identity_id="KID:"+x["customer_id"],
                              source_type="quote",record_id=x["id"],
                              kind="luoke_quote_reference_only",
                              summary="Historical Luoke quote reference: "+" | ".join(pieces),
                              observed_at=x.get("created_at"),channel="internal",
                              direction="none",products=x.get("product_code"),
                              confidence="historical_price_not_validated_for_lanjing")
            counts = {}
            for table in ("customer_identity","contact_identity","knowledge_evidence",
                          "contact_restrictions"):
                counts[table]=dest.execute("SELECT count(*) FROM "+table).fetchone()[0]
            dest.execute("INSERT INTO knowledge_build_audit VALUES(?,?,?,?,?,?)",
                         (sha,now,counts["customer_identity"],counts["contact_identity"],
                          counts["knowledge_evidence"],counts["contact_restrictions"]))
            dest.commit()
            if dest.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
                raise KnowledgeProjectionError("generated index integrity check failed")
            integrity=dest.execute("PRAGMA foreign_key_check").fetchall()
            if integrity:
                raise KnowledgeProjectionError("generated index has orphan links")
        finally:
            dest.close()
            conn.close()
        os.replace(tmp,destination)
        os.chmod(destination,0o600)
        return {
            "ok":True,"status":"KD-01 projected",
            "output":str(destination),
            "source_sha256":sha,"source_immutable_archive":True,
            "counts":counts,
            "lanjing_sales_progress_imported":0,
            "luoke_source_modified":False,
        }
    finally:
        if tmp.exists():
            tmp.unlink()


if __name__=="__main__":
    print(json.dumps(project(),ensure_ascii=False,indent=2))
