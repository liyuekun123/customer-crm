#!/usr/bin/env python3
"""Start the dedicated unified hub only on a chosen loopback port.

Normal 4193 startup must be controlled by the audited Step5 stop/freeze
procedure. Safe 4195 diagnostic is read-only and never permits SMTP.
"""
from __future__ import annotations

import os
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'server'))


def main():
    port=int(os.environ.get('LANJING_UNIFIED_HUB_PORT','4195'))
    if port not in (4193,4195):
        raise SystemExit('Only the approved loopback 4193 or isolated 4195 canary is supported')
    if os.environ.get('CRM_TEST_MODE')=='1':
        raise SystemExit('Do not start production unified service in test mode')
    if port==4193 and os.environ.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')!='1':
        raise SystemExit('Port 4193 requires explicit single-writer cutover release')
    if port==4193:
        # The original Hostinger SMTP engine defaults to a 10-second socket
        # timeout. On 2026-11-24 a real message reached SMTP DATA 354 and
        # failed while waiting for the final reply after ~11 seconds, while
        # Hostinger's own outbound log showed delivered at the same second.
        # Give the final SMTP DATA acceptance reply a realistic bounded
        # window; this does NOT permit retry, resend, or a second SMTP claim.
        # The original per-account child inherits this environment BEFORE
        # importing the legacy config.py (SMTP_TIMEOUT_SECONDS).
        # Under its 120-second parent transport watchdog, 45 seconds stays
        # bounded, safe for a single physical attempt, and is independent of
        # the CRM API worker or the read-only 4195 canary.
        os.environ.setdefault('SMTP_TIMEOUT_SECONDS','45')
        # A launchd environment flag is not permission to displace the old
        # Iris writer. Confirm its actual STOP, drained queues and signed
        # account proofs before binding the official listener.
        import multi_sales_step5_writer_stop as STOP
        import multi_sales_step5_imap_pins as PINS
        import multi_sales_step3_outbound as OUT
        import multi_sales_employee_transport_protocol as CONTROL
        runtime=ROOT/'runtime'
        marker=runtime/'step5_transition_hold.active'
        try:held=(not marker.is_symlink() and marker.read_bytes()==
            b'lanjing-step5-legacy-scanners-held-v1\n')
        except OSError:held=False
        if (not held or not STOP.host_stop_verified()
                or not STOP.post_cutover_drained(runtime,allow_active_leases=True)
                or not PINS.verify(ROOT/'server/data/lanjing_crm.db',runtime)):
            raise SystemExit('4193 startup denied: frozen cutover/legacy STOP/pins not verified')
        import sqlite3
        with closing(sqlite3.connect((ROOT/'server/data/lanjing_crm.db').as_uri()+'?mode=ro',
                                     uri=True,timeout=6)) as conn:
            conn.execute('PRAGMA query_only=ON')
            owners=conn.execute('''SELECT b.user_id,a.id,a.address_normalized
              FROM channel_accounts a JOIN user_channel_bindings b
                ON b.account_id=a.id
              WHERE a.company_id='LANJING' AND a.channel='email'
                AND b.active=1 AND b.permission='owner'
                AND a.address_normalized IN
                ('alex@lanjingchemical.com','iris@lanjingchemical.com')''').fetchall()
        if len(owners)!=2 or {x[2] for x in owners}!={
                'alex@lanjingchemical.com','iris@lanjingchemical.com'}:
            raise SystemExit('4193 startup denied: ambiguous dual mailbox ownership')
        for actor,account,sender in owners:
            if not OUT._writer_stopped(runtime,CONTROL.Identity(
                    actor,account,sender,'http://127.0.0.1:4193')):
                raise SystemExit('4193 startup denied: an account lacks signed old-writer STOP')
    if port==4195:
        # Canary has no IMAP message content read or physical SMTP. This
        # override is local to this process, not any running legacy service.
        for flag in ('LANJING_4193_STEP3_SMTP_RELEASE_ENABLED',
                     'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED',
                     'LANJING_4193_STEP3_IMAP_READ_ENABLED'):
            os.environ.pop(flag,None)
    os.environ.setdefault('CRM_DB',str(ROOT/'server/data/lanjing_crm.db'))
    import uvicorn
    import multi_sales_step5_unified_app as NEW
    uvicorn.run(NEW.app,host='127.0.0.1',port=port,
                log_level='warning',access_log=False,
                timeout_graceful_shutdown=5)


if __name__=='__main__':main()
