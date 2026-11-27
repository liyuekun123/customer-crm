"""New single-port Lanjing mail hub (not the legacy Iris 4193 process).

One public loopback listener, one owner-bound original 4192 engine subprocess
per account. In contrast with iris_email_bridge, this module does not import
or initialize the legacy Iris-only SMTP scheduler, queue or Keychain secret.

Startup cannot send, access an inbox or create a queue. Actual send requires
the separately audited Step5 stop-writer proof and original CRM human approval.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
import asyncio
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import multi_sales_mail_hub_m658 as HUB
import multi_sales_smtp_vault_m737 as VAULT
import multi_sales_step3_http as IMAP
import multi_sales_step3_outbound as OUTBOUND
import multi_sales_step5_scheduler as SCHEDULER
from multi_sales_mailbox_runtime_pool import RuntimePool

ROOT=Path(__file__).resolve().parents[1]
LEGACY=ROOT.parent/'luoke-email-mcp'
SERVICE='lanjing-unified-email-hub'


def create_app(*,database:Path|None=None,runtime_root:Path|None=None,
               legacy_root:Path|None=None,pool=None,
               imap_key=None,outbound_key=None,synthetic=False,
               pin_file:Path|None=None):
    database=Path(database or os.environ.get('CRM_DB') or
                  ROOT/'server/data/lanjing_crm.db').resolve()
    runtime_root=Path(runtime_root or ROOT/'runtime').resolve()
    legacy_root=Path(legacy_root or LEGACY).resolve()
    if (synthetic or imap_key is not None or outbound_key is not None
            or pin_file is not None):
        import tempfile
        if (os.environ.get('CRM_TEST_MODE')!='1'
                or Path(tempfile.gettempdir()).resolve()
                not in database.parents):
            raise ValueError('Synthetic alternate signing/transport requires temp CRM')
    worker_pool=pool or RuntimePool(database,runtime_root,legacy_root)
    trusted=pin_file or runtime_root/'step5_imap_attestation_public_keys.json'

    @asynccontextmanager
    async def lifespan(app):
        import sqlite_performance_monitor as DB_METRICS
        DB_METRICS.start_reporter(database,role="hub")
        # Deliberately NO old Iris scheduler, email_service.init() or
        # automatic SMTP enable. The scheduler may only be separately started
        # after the per-account stop-writer proofs and release gate pass.
        scheduler=None
        archive_recovery=None
        if SCHEDULER.commissioned():
            scheduler=asyncio.create_task(
                SCHEDULER.run(database,runtime_root,worker_pool))
            archive_recovery=asyncio.create_task(
                SCHEDULER.run_archive_recovery(database,runtime_root))
        app.state.unified_scheduler=scheduler
        app.state.sent_archive_recovery=archive_recovery
        try:yield
        finally:
            for task in (scheduler,archive_recovery):
                if task is not None:
                    task.cancel()
                    try:await task
                    except asyncio.CancelledError:pass
            worker_pool.close_all()
            DB_METRICS.stop_reporter()

    async def health(request:Request):
        if request.client and request.client.host not in (
                '127.0.0.1','::1','testclient'):
            return JSONResponse({'ok':False,'status':'loopback_only'},
                                status_code=403,headers=HUB.NO_STORE)
        scheduler=getattr(app.state,'unified_scheduler',None)
        scheduler_active=bool(scheduler is not None and not scheduler.done())
        smtp_release=os.environ.get(OUTBOUND.RELEASE)=='1'
        # A listener can be alive but unable to open its owner-signing root
        # (e.g. EMFILE after leaked SQLite connections). Never report that
        # state as a healthy/commissioned mail handoff endpoint.
        signing_ready=True
        if not synthetic and os.environ.get('LANJING_UNIFIED_HUB_PORT')!='4195':
            try:VAULT.master_key(create=False)
            except VAULT.VaultUnavailable:signing_ready=False
        policy_current=SCHEDULER.runtime_policy_current()
        ready=signing_ready and policy_current
        return JSONResponse({
          'ok':ready,'company_id':'LANJING','service':SERVICE,
          'signed_control_ready':signing_ready,
          'account_isolated':True,
          'hub_port':(4195 if os.environ.get('LANJING_UNIFIED_HUB_PORT')=='4195'
                      else 4193),
          'original_4192_business_engine_reused':True,
          'legacy_iris_scheduler_running_here':False,
          'smtp_release_switch_enabled':smtp_release,
          # Nonsecret timeout observable on the authoritative 4193 health
          # endpoint. This is the socket timeout inherited by the original
          # per-owner SMTP engine child before its config.py import.
          'smtp_socket_timeout_seconds':int(float(
              os.environ.get('SMTP_TIMEOUT_SECONDS','10'))),
          'unified_scheduler_running':scheduler_active,
          'sent_archive_recovery_running':bool(
              getattr(app.state,'sent_archive_recovery',None) is not None
              and not app.state.sent_archive_recovery.done()),
          'sent_archive_recovery_interval_seconds':300,
          'smtp_mime_spool_before_transport':True,
          'runtime_policy_current':policy_current,
          'scheduler_paused_for_policy_reload':not policy_current,
          'old_writer_stopped_attested_here':False,
          # This flag reports scheduled dispatch mode, not a proof of
          # owner/grant or STOP; those are rechecked at physical send.
          'smtp_automatically_enabled':scheduler_active and smtp_release and policy_current,
          'health_never_grants_send_authority':True,
          'read_only_health':True},status_code=200 if ready else 503,
          headers=HUB.NO_STORE)

    async def account_status(request:Request):
        # Status is signed. Never expose a global list of other employees.
        try:
            actor,account=HUB.verify_headers('GET',request.url.path,
                 {k.lower():v for k,v in request.headers.items()},
                 key=VAULT.master_key(create=False))
            current=HUB.inspect_readonly(database,actor,account)
        except HUB.MailHubAuthError as exc:
            # Internal loopback only. Expose the fixed failure class, never
            # mailbox identities, credentials, signature material or HMACs.
            code=('time' if 'timestamp' in str(exc).lower()
                  or 'expired' in str(exc).lower() else 'mac')
            return JSONResponse({'ok':False,'status':'not_authorized'},
                                status_code=401,
                                headers={**HUB.NO_STORE,
                                         'x-lanjing-private-denial-stage':code})
        except HUB.MailHubRegistryError:
            return JSONResponse({'ok':False,'status':'not_authorized'},
                                status_code=401,
                                headers={**HUB.NO_STORE,
                                         'x-lanjing-private-denial-stage':'owner'})
        except VAULT.VaultUnavailable:
            return JSONResponse({'ok':False,'status':'not_authorized'},
                                status_code=401,
                                headers={**HUB.NO_STORE,
                                         'x-lanjing-private-denial-stage':'vault'})
        return JSONResponse({**current,'service':SERVICE,
                             'single_port':True,'send_permitted_by_status':False},
                            headers=HUB.NO_STORE)

    async def imap(request:Request):
        return await IMAP.handle(request,database=database,
            runtime_root=runtime_root,pool=worker_pool,
            pin_file=trusted,
            test_key=imap_key)

    async def outbound(request:Request):
        return await OUTBOUND.handle(request,database=database,
            root=runtime_root,pool=worker_pool,
            test_key=outbound_key,synthetic=synthetic)

    routes=[
      Route('/health',health,methods=['GET']),
      Route(HUB.PREFIX+'{account_id}'+HUB.SUFFIX,
            account_status,methods=['GET']),
      Route(IMAP.PREFIX+'{account_id}/step3/imap/{stream}',
            imap,methods=['POST']),
      Route(OUTBOUND.CONTROL.PREFIX+'{account_id}/{operation}/{email_id}',
            outbound,methods=['GET','POST']),
    ]
    app=Starlette(routes=routes,lifespan=lifespan)
    app.state.unified_pool=worker_pool
    from release_drain import BarrierASGI
    return BarrierASGI(app,"hub")


app=create_app()
