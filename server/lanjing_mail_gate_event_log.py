"""Seven-day, append-only evidence for ACTUAL human approval/dispatch refusals.

No schema changes, SMTP or CRM customer mutations. The read path never writes.
The production writer is enabled ONLY against the canonical Lanjing CRM DB;
synthetic callers must explicitly provide a temporary root. An unclassified
legacy error is recorded as UNMAPPED, never falsely attributed to a rule.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]/'runtime'/'mail_gate_refusals'
PRODUCTION_DB=Path(__file__).resolve().parent/'data'/'lanjing_crm.db'
TZ=ZoneInfo('Asia/Shanghai')
ID=re.compile(r'[^A-Za-z0-9_-]')
EMAIL=re.compile(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b')


def production_enabled():
    return (os.environ.get('CRM_ACTIVE_COMPANY')=='LANJING'
        and os.environ.get('CRM_LANJING_PRODUCTION_READY')=='1'
        and Path(os.environ.get('CRM_DB') or '/nonexistent').resolve()==
            PRODUCTION_DB.resolve())


def record(findings, *, row, stage, root=None, at=None,
           evidence_revision=None):
    """Persist one bounded refusal attempt; never change the hard decision."""
    if root is None and not production_enabled():return False
    if not findings:return False
    path=Path(root) if root is not None else ROOT
    at=at or dt.datetime.now(TZ)
    day=at.strftime('%Y%m%d')
    entry={
      'timestamp':at.isoformat(timespec='seconds'),
      'email_id':ID.sub('',str(row.get('id') or ''))[:45],
      'customer_id':ID.sub('',str(row.get('customer_id') or ''))[:45],
      'stage':str(stage)[:70],
      'content_hash':str(row.get('content_hash') or '')[:64],
      'evidence_revision':str(evidence_revision or '')[:64],
      'findings':[{
        'rule_id':str(item.get('rule_id') or 'UNMAPPED')[:55],
        'decision':'hard_stop',
        'reason':EMAIL.sub('[redacted email]',str(item.get('reason') or ''))[:300],
        'evidence_ref':str(item.get('evidence_ref') or '')[:110],
        'recovery':str(item.get('recovery') or '')[:240],
        'version':str(item.get('version') or '')[:65],
      } for item in findings[:15]],
    }
    try:
        path.mkdir(mode=0o700,parents=True,exist_ok=True)
        flags=os.O_WRONLY|os.O_APPEND|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)
        fd=os.open(path/(day+'.jsonl'),flags,0o600)
        try:
            payload=(json.dumps(entry,ensure_ascii=False,separators=(',',':'))+'\n').encode()
            if len(payload)>16000:return False
            os.write(fd,payload)
        finally:
            os.close(fd)
        # Seven calendar days, including current day. Never remove an
        # unrelated runtime file, and never traverse symlinks.
        for previous in path.glob('????????.jsonl'):
            if (previous.is_symlink() or not re.fullmatch(r'\d{8}',previous.stem)):
                continue
            old=dt.datetime.strptime(previous.stem,'%Y%m%d').date()
            if old<at.date()-dt.timedelta(days=6):
                previous.unlink(missing_ok=True)
        return True
    except (OSError,ValueError):
        return False


def snapshot(*,days=7,page=1,page_size=25,search='',root=None,now=None):
    """Strictly read-only admin view, paginated by distinct refusal attempts."""
    path=Path(root) if root is not None else ROOT
    now=now or dt.datetime.now(TZ)
    days=max(1,min(int(days),7));page=max(1,min(int(page),100000))
    page_size=max(1,min(int(page_size),50))
    query=str(search or '').strip().casefold()[:100]
    rows=[]
    for offset in range(days):
        day=(now.date()-dt.timedelta(days=offset)).strftime('%Y%m%d')
        source=path/(day+'.jsonl')
        try:
            if source.is_symlink():continue
            with source.open(encoding='utf-8') as file:
                for line_no,line in enumerate(file):
                    if line_no>=20000:break
                    try:obj=json.loads(line)
                    except (ValueError,TypeError):continue
                    if (not isinstance(obj,dict) or not isinstance(obj.get('findings'),list)):
                        continue
                    searchable=(str(obj.get('email_id') or '')+' '+
                        str(obj.get('customer_id') or '')+' '+
                        str(obj.get('stage') or '')+' '+
                        ' '.join(str(f.get('rule_id') or '')+' '+
                        str(f.get('reason') or '') for f in obj['findings']
                        if isinstance(f,dict))).casefold()
                    if query and query not in searchable:continue
                    rows.append(obj)
        except (OSError,UnicodeError):
            continue
    rows.sort(key=lambda x:str(x.get('timestamp') or ''),reverse=True)
    total=len(rows)
    return {'ok':True,'read_only':True,'retention_days':7,'days':days,
        'page':page,'page_size':page_size,'total':total,
        'pages':max(1,math.ceil(total/page_size)),
        'rows':rows[(page-1)*page_size:page*page_size]}
