"""Single-use isolated IMAP auth-only child; no HTTP, queue or SMTP.

The supervisor must independently authorize owner, account, execution and
runtime. This executable defaults to disabled, accepts no secrets in argv.
"""
from __future__ import annotations
import argparse,json,os,sys,tempfile
import multi_sales_mailbox_ipc_auth as IPC
from pathlib import Path
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mailbox_readonly_pipeline as PIPE

class ProductionReadonlyDenied(ValueError):pass

def assert_crm_vault_root(root:Path,*,project_root:Path|None=None)->Path:
    """M736 owner SMTP settings use <project>/runtime, not a worker slot."""
    project=(project_root or Path(__file__).resolve().parents[1]).resolve()
    expected=project/'runtime'
    if Path(root).is_symlink() or Path(root).resolve()!=expected:
        raise ProductionReadonlyDenied('CRM Vault root differs from owner settings')
    if expected.is_symlink():
        raise ProductionReadonlyDenied('Symlinked CRM Vault root')
    return expected

def run_auth(database:Path,root:Path,actor:str,account:str,*,enabled=False,
             credential_reader=None,imap_factory=None):
    if not enabled or os.environ.get('LANJING_4193_PRODUCTION_READONLY_CHILD')!='1':
        raise ProductionReadonlyDenied('Production child not commissioned')
    if os.environ.get('CRM_TEST_MODE')=='1' and (credential_reader is None or imap_factory is None):
        raise ProductionReadonlyDenied('Test must inject both transports')
    if credential_reader is None and imap_factory is None:
        assert_crm_vault_root(root)
    try:
        info=HUB.inspect_readonly(database,actor,account)
        spec=RUNTIME.spec_for(info,root)
        # No implicit sender change or cross-owner worker reuse.
        if spec.account_id!=account or spec.owner_user_id!=actor:
            raise ProductionReadonlyDenied('Worker owner mismatch')
        return PIPE.execute(database,root,actor,account,spec,enabled=True,
                            credential_reader=credential_reader,imap_factory=imap_factory)
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
            PIPE.ReadonlyPipelineDenied):
        raise ProductionReadonlyDenied('Account IMAP auth unavailable') from None

def synthetic_serve(database:Path,root:Path,actor:str,account:str):
    """One signed command per real OS child; synthetic fake I/O only."""
    tmp=Path(tempfile.gettempdir()).resolve()
    if os.environ.get('CRM_TEST_MODE')!='1' or any(
        tmp not in Path(p).resolve().parents for p in (database,root)):
        raise ProductionReadonlyDenied('Synthetic child requires temporary fixtures')
    info=HUB.inspect_readonly(database,actor,account)
    spec=RUNTIME.spec_for(info,root)
    if not spec.sender.endswith('@example.test'):
        raise ProductionReadonlyDenied('Real mailbox forbidden in synthetic child')
    bootstrap=json.loads(sys.stdin.readline())
    if set(bootstrap)!={'ipc_bootstrap_key'}:
        raise ProductionReadonlyDenied('Missing private bootstrap')
    key=bytes.fromhex(bootstrap['ipc_bootstrap_key'])
    if len(key)!=32:raise ProductionReadonlyDenied('Invalid key')
    identity={'account_id':account,'owner':actor,'slot':spec.slot}
    startup=IPC.sign(key,identity,{'phase':'ready','ok':True,
                 'slot':spec.slot,'sender':spec.sender,'send_enabled':False})
    print(json.dumps(startup,separators=(',',':')),flush=True)
    line=sys.stdin.readline()
    if not line or len(line)>8192:raise ProductionReadonlyDenied('Missing IPC')
    envelope=json.loads(line)
    request=IPC.verify(key,identity,envelope,set())
    if request!={'action':'auth_only'}:
        raise ProductionReadonlyDenied('Forbidden command')
    class FakeIMAP:
        def login(self,user,password):
            if user!=spec.sender or password!='synthetic-server-vault-secret':
                raise ProductionReadonlyDenied('Synthetic identity mismatch')
            return ('OK',[])
        def logout(self):pass
        def select(self,*a,**k):raise ProductionReadonlyDenied('No SELECT')
        def search(self,*a,**k):raise ProductionReadonlyDenied('No SEARCH')
    from unittest.mock import patch
    import multi_sales_mailbox_server_vault as VAULT
    with patch.object(VAULT.SETTINGS,'resolve_owner_spec',return_value=spec),\
         patch.object(VAULT.SETTINGS,'_load',return_value={'fake':True}),\
         patch.object(VAULT.SETTINGS,'_aad',return_value=b'fake-aad'):
        result=run_auth(database,root,actor,account,enabled=True,
                        credential_reader=lambda record,aad:'synthetic-server-vault-secret',
                        imap_factory=lambda *a,**k:FakeIMAP())
    result['real_network_used']=False
    receipt=IPC.sign(key,identity,{'request_nonce':envelope['nonce'],'result':result})
    print(json.dumps(receipt,separators=(',',':')),flush=True)


def production_serve(database:Path,root:Path,actor:str,account:str):
    """Production one-shot signed IPC. Never invoked without owner commissioning."""
    if (os.environ.get('CRM_TEST_MODE')=='1'
            or os.environ.get('LANJING_4193_IMAP_AUTH_COMMISSIONED')!='1'
            or os.environ.get('LANJING_4193_PRODUCTION_READONLY_CHILD')!='1'):
        raise ProductionReadonlyDenied('Production child disabled')
    assert_crm_vault_root(root)
    info=HUB.inspect_readonly(database,actor,account)
    spec=RUNTIME.spec_for(info,root)
    if spec.owner_user_id!=actor or spec.account_id!=account:
        raise ProductionReadonlyDenied('Owner mismatch')
    bootstrap=json.loads(sys.stdin.readline())
    if not isinstance(bootstrap,dict) or set(bootstrap)!={'ipc_bootstrap_key'}:
        raise ProductionReadonlyDenied('Invalid bootstrap')
    key=bytes.fromhex(bootstrap['ipc_bootstrap_key'])
    if len(key)!=32:raise ProductionReadonlyDenied('Invalid IPC key')
    identity={'account_id':account,'owner':actor,'slot':spec.slot}
    print(json.dumps(IPC.sign(key,identity,{'phase':'ready','ok':True,
            'slot':spec.slot,'sender':spec.sender,'send_enabled':False}),
            separators=(',',':')),flush=True)
    line=sys.stdin.readline()
    if not line or len(line)>8192:raise ProductionReadonlyDenied('Invalid request')
    envelope=json.loads(line)
    if IPC.verify(key,identity,envelope,set())!={'action':'auth_only'}:
        raise ProductionReadonlyDenied('Forbidden action')
    # Recheck the owner immediately before opening the server-side Vault.
    fresh=RUNTIME.spec_for(HUB.inspect_readonly(database,actor,account),root)
    if fresh!=spec:raise ProductionReadonlyDenied('Mailbox changed')
    result=run_auth(database,root,actor,account,enabled=True)
    # Parent sees only non-secret fixed fields, never Vault or IMAP exceptions.
    public={k:result[k] for k in ('ok','account_id','slot','sender',
             'authenticated','mail_read','readonly','send_enabled')}
    public['real_network_used']=True
    receipt=IPC.sign(key,identity,{'request_nonce':envelope['nonce'],'result':public})
    print(json.dumps(receipt,separators=(',',':')),flush=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--synthetic',action='store_true')
    parser.add_argument('--production',action='store_true')
    parser.add_argument('--crm-db')
    parser.add_argument('--runtime-root')
    parser.add_argument('--owner-user-id')
    parser.add_argument('--account-id')
    args=parser.parse_args()
    if args.synthetic==args.production or not all((args.crm_db,args.runtime_root,args.owner_user_id,args.account_id)):
        return 78
    try:
        if args.synthetic:
            synthetic_serve(Path(args.crm_db),Path(args.runtime_root),args.owner_user_id,args.account_id)
        else:
            production_serve(Path(args.crm_db),Path(args.runtime_root),args.owner_user_id,args.account_id)
        return 0
    except (ProductionReadonlyDenied,IPC.IPCDenied,ValueError,KeyError,OSError):
        return 78

if __name__=='__main__':sys.exit(main())
