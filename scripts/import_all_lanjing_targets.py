"""User-authorized complete target pool; default plan, --apply after backup.

Copies only company identity + immutable knowledge links. No contacts, events,
tasks, quotes, drafts, approvals or transport jobs are inherited.
"""
import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'server'))
sys.path.insert(0, str(ROOT / 'scripts'))
import company_runtime_scope as SCOPE
import lanjing_batch_import as B
import lj01_init_workspace as INIT


def run(apply=False):
    SCOPE.assert_scoped_runtime()
    if SCOPE.active_company() != 'LANJING' or not SCOPE.cutover_safe_mode():
        raise RuntimeError('Expected locked Lanjing preparation scope')
    source, checksum = INIT.read_archive()
    try:
        expected = {r[0] for r in source.execute('SELECT id FROM customers')}
    finally:
        source.close()
    candidates = B.all_target_candidates()
    found = {facts['company']['legacy_customer_id'] for _,facts in candidates}
    if found != expected or len(candidates) != len(found):
        raise RuntimeError('Knowledge population does not exactly match frozen archive')
    with closing(B._open()) as conn:
        existing = conn.execute('SELECT count(*) FROM lanjing_history_links').fetchone()[0]
    summary = {'company': 'LANJING', 'apply': apply, 'historical_targets': len(candidates),
               'existing_links': existing, 'review_holds': sum(B._hold(f) for _,f in candidates),
               'archive_sha256': checksum, 'sent': False, 'queued': False}
    if not apply:
        return summary
    timestamp = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d_%H%M%S')
    backup = ROOT / 'backups' / ('lanjing_all_targets_' + timestamp)
    backup.mkdir(mode=0o700)
    with closing(B._open()) as current, closing(sqlite3.connect(backup / 'before.db')) as snapshot:
        current.backup(snapshot)
    result = B._import_candidates(candidates, operator='human_user_all_targets_20261021')
    summary.update({k:v for k,v in result.items() if k != 'results'})
    summary['backup'] = str(backup)
    with closing(B._open()) as conn:
        links = {r[0] for r in conn.execute('SELECT legacy_customer_id FROM lanjing_history_links')}
        if links != expected:
            raise RuntimeError('Post-import target coverage failed; backup retained')
        summary['customers'] = conn.execute('SELECT count(*) FROM customers').fetchone()[0]
        summary['statuses'] = dict(conn.execute('SELECT status,count(*) FROM customers GROUP BY status'))
        summary['touched'] = conn.execute('SELECT count(*) FROM customers WHERE first_touch_at IS NOT NULL').fetchone()[0]
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    print(json.dumps(run(parser.parse_args().apply), ensure_ascii=False, indent=2))
