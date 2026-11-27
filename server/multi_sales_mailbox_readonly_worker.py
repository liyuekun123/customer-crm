"""Account-scoped read-only worker bootstrap, disabled until explicitly wired.

The production entrypoint must provide a verified RuntimeSpec from the CRM
owner registry. Never change a running process's environment to swap users.
"""
from __future__ import annotations
import os
from pathlib import Path
from typing import Callable

from multi_sales_mail_hub_runtime_m659 import RuntimeSpec


class WorkerBootstrapError(ValueError):
    pass


ALLOWED_ACTIONS=frozenset({'health','imap_history_search','thread_headers','reply_scan','bounce_scan'})


def worker_environment(spec:RuntimeSpec, *, password:str, inherited:dict|None=None)->dict:
    """Construct isolated child env; never put secrets in parent or argv.

    This function is for an already-forked child ONLY. Caller must obtain the
    credential from its own Keychain scope and wipe references after import.
    """
    if not isinstance(spec,RuntimeSpec) or not spec.sender or not password:
        raise WorkerBootstrapError('Verified account and child credential required')
    if not spec.queue_path.is_absolute() or not spec.keychain_account==spec.sender:
        raise WorkerBootstrapError('Invalid immutable mailbox identity')
    if not spec.keychain_service.startswith('com.lanjing.crm.mailhub.4193.'):
        raise WorkerBootstrapError('Untrusted Keychain descriptor')
    env={'MAIL_USER':spec.sender,'MAIL_PASS':password,
         'QUEUE_DB':str(spec.queue_path),
         'MAIL_ENV_FILE':str(spec.queue_path.parent/'mail_env_not_loaded'),
         'IMAP_HOST':'imap.hostinger.com','IMAP_PORT':'993',
         'SMTP_HOST':'smtp.hostinger.com','SMTP_PORT':'465',
         'MAILBOX_ACCOUNT_ID':spec.account_id,
         'MAILBOX_OWNER_USER_ID':spec.owner_user_id,
         'LANJING_READONLY_WORKER':'1'}
    # Never inherit process-global release gates, mailbox secrets or routing.
    for key in ('IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED','LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED',
                'IRIS_PRIVATE_IMMEDIATE_RELEASE_ENABLED','CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED'):
        assert key not in env
    return env


class ReadonlyMailboxOperations:
    def __init__(self,spec:RuntimeSpec,service):
        self.spec=spec
        self.service=service

    def call(self,action:str,**kwargs):
        if action not in ALLOWED_ACTIONS:
            raise WorkerBootstrapError('Outbound and mutation actions are disabled')
        mapping={'health':'imap_status_result',
                 'imap_history_search':'imap_history_search_result',
                 'thread_headers':'thread_headers_result',
                 'reply_scan':'reply_scan_result',
                 'bounce_scan':'bounce_scan_result'}
        fn=getattr(self.service,mapping[action],None)
        if not callable(fn):
            raise WorkerBootstrapError('Read-only mail engine operation unavailable')
        return fn(**kwargs)
