#!/usr/bin/env python3
"""LJ-01 safe initializer: one empty Lanjing business DB + evidence-only knowledge index.

Source must be the SHA256-verified immutable Luoke FZ-01 snapshot. It never
copies legacy business progress or creates customer accounts in Lanjing.
Only an explicit --init creates final files; --verify and --status are read-only.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SERVER=ROOT/'server'
sys.path.insert(0,str(SERVER))
import db
import legacy_archive_guard as ARCH

ARCHIVE=ROOT/'backups/luoke_archive'
LEGACY=ARCHIVE/'luoke_crm.db'
WORK=SERVER/'data/lanjing_crm.db'
KNOWLEDGE=SERVER/'data/lanjing_customer_knowledge.db'
KEY_COUNTS=('customers','contacts','events','tasks','email_outbox',
            'email_inbound','whatsapp_outbox','whatsapp_inbound','sales_opportunities',
            'quotes','opportunity_samples','prospect_candidates')
VALID_VERIFY_RESULTS={'退信','无MX','语法非法','封禁','invalid','bounce','hard_bounce','do_not_send'}

def hash_file(path):
    h=hashlib.sha256()
    with open(path,'rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):
            h.update(block)
    return h.hexdigest()

def read_archive():
    if not ARCH.is_frozen():
        raise RuntimeError('FZ-01 Luoke permanent freeze is required')
    manifest=json.loads((ARCHIVE/'manifest.json').read_text(encoding='utf8'))
    expected=manifest['snapshots']['luoke_crm']['sha256']
    if not LEGACY.is_file() or hash_file(LEGACY)!=expected:
        raise RuntimeError('FZ-01 history checksum mismatch, abort')
    c=sqlite3.connect(LEGACY.as_uri()+'?mode=ro',uri=True,timeout=30)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA query_only=ON')
    return c,expected

def _text(x,max_chars=500):
    return str(x or '').strip()[:max_chars]

def _norm_domain(value):
    x=str(value or '').strip().lower()
    x=re.sub(r'^https?://','',x).removeprefix('www.')
    return x.split('/',1)[0].split(':',1)[0].strip('.')

def _norm_company(value):
    return re.sub(r'[^a-z0-9\u4e00-\u9fff]+','',str(value or '').lower())

def _create_work(conn):
    db.init_db(conn)
    conn.executescript("""
    CREATE TABLE lanjing_company_configuration (
        company_id TEXT PRIMARY KEY CHECK(company_id='LANJING'),
        legal_name TEXT NOT NULL,
        display_name TEXT NOT NULL,
        sender_email TEXT NOT NULL,
        signature_brand TEXT NOT NULL,
        old_history_company TEXT NOT NULL CHECK(old_history_company='LUOKE'),
        operational_status TEXT NOT NULL CHECK(operational_status IN
            ('setup_locked','ready_for_manual_approval','active')),
        email_authenticated INTEGER NOT NULL DEFAULT 0 CHECK(email_authenticated IN (0,1)),
        outbound_enabled INTEGER NOT NULL DEFAULT 0 CHECK(outbound_enabled IN (0,1)),
        created_at TEXT NOT NULL
    );
    CREATE TABLE lanjing_history_links (
        lanjing_customer_id TEXT PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
        legacy_customer_id TEXT NOT NULL UNIQUE,
        shared_identity_id TEXT NOT NULL UNIQUE,
        verified_at TEXT,
        verified_by TEXT NOT NULL,
        linked_at TEXT NOT NULL
    );
    CREATE TABLE lanjing_first_touch_receipts (
        id TEXT PRIMARY KEY,
        lanjing_customer_id TEXT NOT NULL REFERENCES customers(id),
        channel TEXT NOT NULL CHECK(channel IN ('email','whatsapp','linkedin')),
        transport_event_id TEXT NOT NULL,
        sending_identity TEXT NOT NULL,
        proof_state TEXT NOT NULL CHECK(proof_state IN ('sent','delivered','confirmed_manual')),
        sent_at TEXT NOT NULL,
        UNIQUE(channel,transport_event_id)
    );
    CREATE TABLE lanjing_knowledge_usage_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id TEXT REFERENCES customers(id),
        shared_identity_id TEXT,
        legacy_evidence_ref TEXT,
        action TEXT NOT NULL,
        used_at TEXT NOT NULL,
        reviewer TEXT
    );
    """)
    timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute("""
       INSERT INTO lanjing_company_configuration
       (company_id,legal_name,display_name,sender_email,signature_brand,
        old_history_company,operational_status,email_authenticated,outbound_enabled,created_at)
       VALUES(?,?,?,?,?,?,?,0,0,?)
    """,('LANJING','Qingdao Lanjing Chemical Co., Ltd.',
          '澜晶化学','alex@lanjingchemical.com',
          'lanjingchemical.com','LUOKE','setup_locked',timestamp))
    conn.commit()

def _create_knowledge(dest,src,archive_checksum):
    dest.executescript("""
    PRAGMA foreign_keys=ON;
    CREATE TABLE source_provenance (
        source_id TEXT PRIMARY KEY,
        path_basename TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        from_company TEXT NOT NULL CHECK(from_company='LUOKE'),
        import_mode TEXT NOT NULL CHECK(import_mode='read_only_projection'),
        generated_at TEXT NOT NULL
    );
    CREATE TABLE company_workspaces (
        company_id TEXT PRIMARY KEY,
        legal_name TEXT NOT NULL,
        operational_mode TEXT NOT NULL CHECK(operational_mode IN ('archived','setup_locked','active')),
        customer_development_allowed INTEGER NOT NULL CHECK(customer_development_allowed IN (0,1))
    );
    CREATE TABLE shared_customer_identity (
        shared_id TEXT PRIMARY KEY,
        legacy_customer_id TEXT NOT NULL UNIQUE,
        company_name TEXT NOT NULL,
        name_norm TEXT,
        domain TEXT,
        aliases TEXT,
        country TEXT,
        timezone TEXT,
        customer_type TEXT,
        old_status_readonly TEXT,
        old_first_touch_readonly TEXT,
        old_last_touch_readonly TEXT,
        old_excluded INTEGER NOT NULL DEFAULT 0 CHECK(old_excluded IN (0,1)),
        old_exclude_reason TEXT,
        identity_validation TEXT NOT NULL DEFAULT 'requires_company_verification'
    );
    CREATE INDEX idx_shared_company_norm ON shared_customer_identity(name_norm);
    CREATE INDEX idx_shared_company_domain ON shared_customer_identity(domain);
    CREATE TABLE shared_contact_reference (
        legacy_contact_id TEXT PRIMARY KEY,
        shared_id TEXT NOT NULL REFERENCES shared_customer_identity(shared_id),
        name TEXT,
        role TEXT,
        role_class TEXT,
        email TEXT,
        phone TEXT,
        whatsapp TEXT,
        source TEXT,
        last_verified_at TEXT,
        verify_result TEXT,
        do_not_send INTEGER NOT NULL DEFAULT 0 CHECK(do_not_send IN (0,1))
    );
    CREATE INDEX idx_shared_contacts_customer ON shared_contact_reference(shared_id);
    CREATE INDEX idx_shared_contacts_email ON shared_contact_reference(email);
    CREATE TABLE luoke_evidence_pointer (
        evidence_id TEXT PRIMARY KEY,
        shared_id TEXT NOT NULL REFERENCES shared_customer_identity(shared_id),
        source_table TEXT NOT NULL,
        source_record_id TEXT NOT NULL,
        evidence_kind TEXT NOT NULL,
        channel TEXT,
        direction TEXT,
        occurred_at TEXT,
        product_mentions TEXT,
        summary_excerpt TEXT,
        source_company TEXT NOT NULL DEFAULT 'LUOKE' CHECK(source_company='LUOKE'),
        verified_as_lanjing_activity INTEGER NOT NULL DEFAULT 0 CHECK(verified_as_lanjing_activity=0),
        UNIQUE(source_table,source_record_id)
    );
    CREATE INDEX idx_legacy_evidence_customer ON luoke_evidence_pointer(shared_id,occurred_at);
    CREATE TABLE contact_restrictions (
        restriction_id TEXT PRIMARY KEY,
        shared_id TEXT NOT NULL REFERENCES shared_customer_identity(shared_id),
        legacy_contact_id TEXT,
        address_or_phone TEXT,
        type TEXT NOT NULL,
        severity TEXT NOT NULL CHECK(severity IN ('blocked','manual_review')),
        source_field TEXT NOT NULL,
        source_record_id TEXT NOT NULL,
        reason_excerpt TEXT
    );
    CREATE INDEX idx_lanjing_dnc_customer ON contact_restrictions(shared_id,severity);
    CREATE TABLE migration_meta (
        key TEXT PRIMARY KEY, value TEXT NOT NULL
    );
    """)
    timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat()
    dest.executemany(
        "INSERT INTO company_workspaces VALUES(?,?,?,?)",
        [('LUOKE','Qingdao Luoke Chemical Co., Ltd.','archived',0),
         ('LANJING','Qingdao Lanjing Chemical Co., Ltd.','setup_locked',0)]
    )
    dest.execute("INSERT INTO source_provenance VALUES(?,?,?,?,?,?)",
                 ('LUOKE-20261019','luoke_crm.db',archive_checksum,'LUOKE',
                  'read_only_projection',timestamp))
    customers=src.execute("""
      SELECT id,name,norm_name,domain,aliases,country,tz,customer_type,status,
             first_touch_at,last_touch_at,excluded,exclude_reason
      FROM customers ORDER BY id
    """).fetchall()
    for cust in customers:
        ident='LUK-'+cust['id']
        dest.execute("""
          INSERT INTO shared_customer_identity
          (shared_id,legacy_customer_id,company_name,name_norm,domain,aliases,
           country,timezone,customer_type,old_status_readonly,old_first_touch_readonly,
           old_last_touch_readonly,old_excluded,old_exclude_reason)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,(ident,cust['id'],cust['name'],
             _norm_company(cust['norm_name'] or cust['name']),
             _norm_domain(cust['domain']),
             _text(cust['aliases'],1200),cust['country'],cust['tz'],
             cust['customer_type'],cust['status'],cust['first_touch_at'],
             cust['last_touch_at'],int(bool(cust['excluded'])),
             _text(cust['exclude_reason'],900)))
        if cust['excluded']:
            dest.execute("""
              INSERT INTO contact_restrictions
              (restriction_id,shared_id,legacy_contact_id,address_or_phone,type,
               severity,source_field,source_record_id,reason_excerpt)
              VALUES(?,?,?,?,?,?,?,?,?)
            """,('LUOKE-EXCLUDED:'+cust['id'],ident,None,None,
                 'old_company_excluded','manual_review','customers.excluded',
                 cust['id'],_text(cust['exclude_reason'],700)))
    contacts=src.execute("""
        SELECT id,customer_id,name,role,role_class,email,phone,whatsapp,source,
               verified_at,verify_result,is_do_not_send
        FROM contacts ORDER BY id
    """).fetchall()
    for c in contacts:
        ident='LUK-'+c['customer_id']
        dest.execute("""
            INSERT INTO shared_contact_reference VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,(c['id'],ident,c['name'],c['role'],c['role_class'],
             c['email'],c['phone'],c['whatsapp'],c['source'],
             c['verified_at'],c['verify_result'],int(bool(c['is_do_not_send']))))
        if c['is_do_not_send']:
            dest.execute("""
             INSERT INTO contact_restrictions VALUES(?,?,?,?,?,?,?,?,?)
            """,('LUOKE-DNC:'+c['id'],ident,c['id'],c['email'] or c['whatsapp'],
                 'contact_do_not_send','blocked','contacts.is_do_not_send',
                 c['id'],_text(c['verify_result'],140)))
        if str(c['verify_result'] or '').strip() in VALID_VERIFY_RESULTS:
            dest.execute("INSERT INTO contact_restrictions VALUES(?,?,?,?,?,?,?,?,?)",
                ('LUOKE-INVALID:'+c['id'],ident,c['id'],c['email'] or c['whatsapp'],
                 'contact_invalid_or_bounced','blocked','contacts.verify_result',
                 c['id'],_text(c['verify_result'],180)))
    evidence_sources=(
        ("events","id","customer_id","event_history",
         "channel","direction","occurred_at_bj","related_products","summary"),
        ("email_inbound","id","customer_id","customer_inbound_email",
         "NULL","'inbound'","received_at_bj","NULL","subject"),
        ("quotes","id","customer_id","quote_history_only",
         "NULL","'outbound'","created_at","product_code","product_name"),
        ("opportunity_samples","id","customer_id","sample_history_only",
         "NULL","'outbound'","created_at","product_code","status"),
        ("whatsapp_inbound","id","customer_id","customer_whatsapp_inbound",
         "NULL","'inbound'","created_at","NULL","NULL"),
    )
    for table,pk,customer_id,kind,channel,direction,occurred,products,summ in evidence_sources:
        q=(f"SELECT {pk} AS sid,{customer_id} AS cid,{channel} AS channel,"
           f"{direction} AS direction,{occurred} AS dt,{products} AS products,"
           f"{summ} AS short_summary FROM {table} WHERE {customer_id} IS NOT NULL")
        for row in src.execute(q):
            ident='LUK-'+row['cid']
            dest.execute("""
             INSERT INTO luoke_evidence_pointer
             (evidence_id,shared_id,source_table,source_record_id,evidence_kind,channel,
              direction,occurred_at,product_mentions,summary_excerpt)
             VALUES(?,?,?,?,?,?,?,?,?,?)
            """,(f'LUOKE:{table}:{row["sid"]}',ident,table,row['sid'],kind,
                 row['channel'],row['direction'],row['dt'],
                 _text(row['products'],240),_text(row['short_summary'],480)))
    dest.executemany("INSERT INTO migration_meta VALUES(?,?)",[
        ('migration_version','lj01-v1-20261019'),
        ('source_archive_sha256',archive_checksum),
        ('knowledge_policy','historical_fact_only_not_sending_authority'),
        ('lanjing_customer_default_stage','not_contacted'),
        ('generated_at',timestamp),
    ])
    dest.commit()

def counts(conn, tables):
    return {table:conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            for table in tables}

def verify(*, work=WORK,knowledge=KNOWLEDGE):
    with sqlite3.connect(work.as_uri()+'?mode=ro',uri=True) as crm:
        if crm.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
            raise RuntimeError('Lanjing business DB integrity failed')
        business=counts(crm,KEY_COUNTS)
        if any(business.values()):
            raise RuntimeError('Lanjing must start with all historical business rows zero')
        for table in ('lanjing_history_links','lanjing_first_touch_receipts',
                      'lanjing_knowledge_usage_log'):
            if crm.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]!=0:
                raise RuntimeError('Lanjing relationship evidence is not empty')
        identity=crm.execute("SELECT company_id,operational_status,email_authenticated,outbound_enabled FROM lanjing_company_configuration").fetchone()
        if tuple(identity)!=('LANJING','setup_locked',0,0):
            raise RuntimeError('Lanjing outbound safety is not locked')
    with sqlite3.connect(knowledge.as_uri()+'?mode=ro',uri=True) as info:
        info.execute('PRAGMA query_only=ON')
        if info.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
            raise RuntimeError('Knowledge DB integrity failed')
        source=info.execute("SELECT value FROM migration_meta WHERE key='source_archive_sha256'").fetchone()[0]
        archive_manifest=json.loads((ARCHIVE/'manifest.json').read_text())
        if source!=archive_manifest['snapshots']['luoke_crm']['sha256']:
            raise RuntimeError('Knowledge provenance mismatch')
        history=counts(info,('shared_customer_identity','shared_contact_reference',
                             'luoke_evidence_pointer','contact_restrictions'))
        with sqlite3.connect(LEGACY.as_uri()+'?mode=ro',uri=True) as legacy:
            if history['shared_customer_identity']!=legacy.execute('SELECT count(*) FROM customers').fetchone()[0]:
                raise RuntimeError('Not all historic customer identities imported')
            if history['shared_contact_reference']!=legacy.execute('SELECT count(*) FROM contacts').fetchone()[0]:
                raise RuntimeError('Not all historic contacts mapped')
        company_rows=info.execute("SELECT company_id,operational_mode,customer_development_allowed FROM company_workspaces ORDER BY company_id").fetchall()
        if company_rows!=[('LANJING','setup_locked',0),('LUOKE','archived',0)]:
            raise RuntimeError('Company state must not allow automatic development yet')
    return {'verification':'passed','lanjing_business_rows':business,
            'knowledge':history,'sender':'alex@lanjingchemical.com',
            'lanjing_outbound_enabled':False,'luoke_archived':ARCH.is_frozen()}

def initialize():
    if WORK.exists() or KNOWLEDGE.exists():
        raise FileExistsError('LJ-01 databases already exist, refusing overwrite')
    src,checksum=read_archive()
    previous_umask=os.umask(0o077)
    paths=[]
    try:
        for stem in ('lanjing-crm-work-','lanjing-knowledge-'):
            fd,path=tempfile.mkstemp(prefix=stem,suffix='.db',dir=SERVER/'data')
            os.close(fd)
            paths.append(Path(path))
        with sqlite3.connect(paths[0]) as target:
            target.execute('PRAGMA foreign_keys=ON')
            _create_work(target)
        with sqlite3.connect(paths[1]) as index:
            index.execute('PRAGMA foreign_keys=ON')
            _create_knowledge(index,src,checksum)
        proof=verify(work=paths[0],knowledge=paths[1])
        os.chmod(paths[0],0o600)
        os.chmod(paths[1],0o600)
        os.replace(paths[0],WORK)
        try:
            os.replace(paths[1],KNOWLEDGE)
        except BaseException:
            WORK.unlink()
            raise
        return proof
    finally:
        src.close()
        os.umask(previous_umask)
        for file in paths:
            file.unlink(missing_ok=True)

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    modes=ap.add_mutually_exclusive_group(required=True)
    modes.add_argument('--init',action='store_true')
    modes.add_argument('--verify',action='store_true')
    args=ap.parse_args()
    result=initialize() if args.init else verify()
    print(json.dumps({'ok':True,'phase':'LJ-01','work_database':str(WORK),
           'knowledge_database':str(KNOWLEDGE),**result},ensure_ascii=False,indent=2))

if __name__=='__main__':
    main()
