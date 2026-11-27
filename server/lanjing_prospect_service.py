"""LJ-06 isolated prospect intake. Reuse legacy scoring logic, never legacy writes."""
from __future__ import annotations
import sqlite3
from datetime import datetime,timezone
from lanjing_workspace_service import _open,WorkspaceError
from prospect_discovery_service import NON_COMPANY_PLATFORM_DOMAINS
from importers.common import extract_domain

def _ensure(conn):
 conn.execute('''CREATE TABLE IF NOT EXISTS lanjing_prospects (
 id INTEGER PRIMARY KEY AUTOINCREMENT, company_name TEXT NOT NULL,
 domain TEXT NOT NULL UNIQUE, country TEXT, source TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'new', first_contact_at TEXT,
 created_at TEXT NOT NULL)''')

def list_prospects(*,dbfile=None):
 with _open(dbfile=dbfile) as c:
  if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lanjing_prospects'").fetchone():
   return {'ok':True,'company':'LANJING','count':0,'prospects':[]}
  rows=[dict(r) for r in c.execute('SELECT * FROM lanjing_prospects ORDER BY id DESC LIMIT 100')]
  return {'ok':True,'company':'LANJING','count':len(rows),'prospects':rows}

def intake(*,name,website,country='',source='manual',dbfile=None):
 name=str(name).strip();domain=extract_domain(str(website))
 if not name or len(name)>200 or not domain or '.' not in domain:
  raise WorkspaceError('企业名称和有效官网域名必填')
 if domain in NON_COMPANY_PLATFORM_DOMAINS:
  raise WorkspaceError('目录或平台不是目标企业官网')
 if not source or len(source)>100:raise WorkspaceError('无效线索来源')
 now=datetime.now(timezone.utc).isoformat()
 c=_open(writable=True,dbfile=dbfile)
 try:
  c.execute('BEGIN IMMEDIATE');_ensure(c)
  c.execute('INSERT OR IGNORE INTO lanjing_prospects(company_name,domain,country,source,created_at) VALUES(?,?,?,?,?)',(name,domain,country,source,now))
  row=dict(c.execute('SELECT * FROM lanjing_prospects WHERE domain=?',(domain,)).fetchone())
  c.commit()
  return {'ok':True,'company':'LANJING','prospect':row,'sent':False,'queued':False}
 except Exception:
  c.rollback();raise
 finally:c.close()

def evaluate(*,prospect_id,website_text,has_contact=False,exact=False,category=False,dbfile=None):
 """Operator-supplied evidence; deterministic legacy classification and scoring, no outbound."""
 from prospect_discovery_service import classify_company_type,classify_buyer_fit,simple_score
 text=str(website_text).strip()
 if not text or len(text)>30000:raise WorkspaceError('需要有效官网证据文本（不超过30000字）')
 c=_open(writable=True,dbfile=dbfile)
 try:
  c.execute('BEGIN IMMEDIATE');_ensure(c)
  row=c.execute('SELECT * FROM lanjing_prospects WHERE id=?',(prospect_id,)).fetchone()
  if not row:raise WorkspaceError('澜晶潜客不存在')
  company_type=classify_company_type(text)
  buyer=classify_buyer_fit(text,company_type,[])
  buyer_role=str(buyer.get('fit') or '')
  negative=buyer_role in ('excluded','non_buyer','not_target')
  score=simple_score(exact=bool(exact),category=bool(category),distributor=company_type=='distributor',compounder=company_type in ('compounder','masterbatch'),has_contact=bool(has_contact),negative=negative)
  c.execute('''CREATE TABLE IF NOT EXISTS lanjing_prospect_evaluations (
   id INTEGER PRIMARY KEY AUTOINCREMENT,prospect_id INTEGER NOT NULL,
   evidence_text TEXT NOT NULL,company_type TEXT,buyer_role TEXT,
   score INTEGER NOT NULL,score_details_json TEXT NOT NULL,created_at TEXT NOT NULL,
   FOREIGN KEY(prospect_id) REFERENCES lanjing_prospects(id))''')
  import json
  now=datetime.now(timezone.utc).isoformat()
  c.execute('INSERT INTO lanjing_prospect_evaluations(prospect_id,evidence_text,company_type,buyer_role,score,score_details_json,created_at) VALUES(?,?,?,?,?,?,?)',(prospect_id,text,company_type,buyer_role,score['total_score'],json.dumps({'score':score,'buyer':buyer},ensure_ascii=False),now))
  c.execute('UPDATE lanjing_prospects SET status=? WHERE id=?',('needs_review' if score['status']=='qualified' else 'researched',prospect_id))
  c.commit()
  return {'ok':True,'prospect_id':prospect_id,'company_type':company_type,'buyer':buyer,'score':score,'sent':False,'queued':False}
 except Exception:c.rollback();raise
 finally:c.close()
