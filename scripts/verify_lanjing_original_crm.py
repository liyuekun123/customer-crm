#!/usr/bin/env python3
"""Non-mutating end-to-end contract for original CRM operating as Lanjing.

Must run with the same scoped env as launchd_crm.sh. No live send or job
creation occurs. Does not invoke production startup or use external networks.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from fastapi.testclient import TestClient

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'server'))
import app
import db
import company_runtime_scope as SCOPE
import legacy_archive_guard as ARCHIVE
import luoke_business_context as BRAND

SCOPE.assert_scoped_runtime()
assert SCOPE.workspace_status()['active_company']=='LANJING'
assert SCOPE.selected_db()==SCOPE.LANJING_DB
assert ARCHIVE.is_frozen(SCOPE.LUOKE_DB)
assert not ARCHIVE.is_frozen(SCOPE.LANJING_DB)
assert BRAND.COMPANY['sender_email']=='alex@lanjingchemical.com'

client=TestClient(app.app,client=('127.0.0.1',31020))
home=client.get('/')
assert home.status_code==200
html=home.text
assert '澜晶客户开发 CRM' in html
assert '洛可历史档案 · 客户跟进系统' not in html
assert 'href="/lanjing"' not in html
tabs=['today','approvals','customers','prospects','tools','notifications',
      'attention','wa-inbox','board','search','knowledge']
for tab in tabs:
    assert 'data-view="'+tab+'"' in html,tab
assert client.get('/lanjing',follow_redirects=False).status_code==307
assert client.get('/lanjing.html',follow_redirects=False).status_code==307

api_paths=[
    '/api/health','/api/stats','/api/workbench','/api/customers',
    '/api/email-approvals','/api/whatsapp-approvals','/api/prospects',
    '/api/notifications','/api/attention-center','/api/runtime-control',
    '/api/workspaces','/api/shared-knowledge/status','/api/lanjing/status',
    '/api/lanjing/accounts','/api/workspaces/knowledge/search?q=plexchem.com.sg'
]
for path in api_paths:
    result=client.get(path)
    assert result.status_code==200,(path,result.status_code,result.text[:200])
scope=client.get('/api/runtime-control').json()
assert scope['workspace']['active_company']=='LANJING'
assert scope['workspace']['operational_db_is_lanjing']
assert scope['workspace']['safe_mode']
assert scope['archive']['frozen']
expected_targets=client.get('/api/shared-knowledge/status').json()['counts']['customer_identity']
active_customers=client.get('/api/stats').json()['customers']
assert active_customers>=expected_targets
with db.get_conn(str(SCOPE.LANJING_DB)) as conn:
    assert conn.execute('SELECT count(*) FROM lanjing_history_links').fetchone()[0]==expected_targets
# Genuine new inbound inquiries may now create additional accounts and drafts.
# Human approval is allowed; any scheduled/sending activity remains forbidden.
with db.get_conn(str(SCOPE.LANJING_DB)) as conn:
    assert conn.execute("SELECT count(*) FROM email_outbox WHERE status IN ('scheduled','sending','sent','sent_archive_failed')").fetchone()[0]==0
assert client.get('/api/customers/CUS-0001').status_code==200

historical=client.get('/api/lanjing/accounts/CUS-0001/historical-context')
assert historical.status_code==200,historical.text[:300]
history=historical.json()
assert history['legacy_customer_id']=='CUS-0104'
assert history['company_id']=='LANJING'
assert history['historical_company_id']=='LUOKE'
assert history['legacy_status_reference_only']=='样品/报价中'
assert history['legacy_interests'] or history['evidence']
assert client.get('/api/customers/CUS-0001/timeline').json()['events']==[]
for route in ['/api/runtime-control',
              '/api/email-outbox/FAKE/send-now',
              '/api/email-outbox/FAKE/send-now-expired',
              '/api/email-outbox/FAKE/schedule',
              '/api/email-outbox/FAKE/reschedule',
              '/api/whatsapp-outbox/FAKE/schedule',
              '/api/whatsapp-outbox/FAKE/reschedule',
              '/api/whatsapp-outbox/FAKE/prepare-retry']:
    response=client.post(route,json={'automation_enabled':True})
    assert response.status_code==423,(route,response.status_code,response.text[:100])

# The real frozen Luoke DB remains unwritable even if an internal module
# accidentally supplies its old path explicitly.
with db.get_conn(str(SCOPE.LUOKE_DB)) as conn:
    import sqlite3
    try:
        conn.execute("UPDATE customers SET status='SHOULD_NOT_WRITE' WHERE id='CUS-0104'")
        raise AssertionError("Luoke historical database unexpectedly writable")
    except sqlite3.OperationalError:
        pass

result={
    "pass":True,"company":"LANJING","original_full_ui":True,"tab_count":len(tabs),
    "active_customers":active_customers,"historical_targets":expected_targets,"legacy_history_in_original_customer_detail":True,
    "old_luoke_db_frozen":True,"real_email_whatsapp_and_automation_blocked":True,
    "modules_tested":len(api_paths),"mail_sent":False,
}
print(json.dumps(result,ensure_ascii=False,indent=2))
