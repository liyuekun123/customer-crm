"""Run the existing 4192 engine in a dedicated mailbox *process*.

Legacy config/mailimap/mailsmtp/scheduler import process-global constants.
Never import them in the multi-user 4193 web process: each worker must
bootstrap a fresh interpreter with a single immutable MailboxContext.
This module is a pure bootstrap contract; it never sends mail or starts workers.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from multi_sales_mailbox_engine_registry import MailboxContext, MailboxEngineError


class LegacyContextError(MailboxEngineError):
    pass


LEGACY_MODULES = ('config', 'mailimap', 'mailsmtp', 'scheduler', 'email_service', 'http_bridge')


def bootstrap_environment(context: MailboxContext, secret: str, *, root: Path,
                          base_env: dict[str, str] | None = None,
                          smtp_profile:dict|None=None) -> dict[str, str]:
    """Prepare isolated legacy engine configuration; never mutate os.environ.

    This mapping must be installed in a *new process before legacy imports*.
    A production worker should deliver the password over a private pipe,
    rather than put it on the process command line or exported environment.
    """
    if not isinstance(secret, str) or not secret or '\x00' in secret:
        raise LegacyContextError('Mailbox credential unavailable')
    if not root.is_dir() or not (root / 'email_service.py').is_file():
        raise LegacyContextError('Original 4192 engine unavailable')
    queue = context.queue_path.resolve()
    if queue == (root / 'outbox.db').resolve() or queue == (root / 'lanjing_outbox.db').resolve():
        raise LegacyContextError('Shared legacy queue is forbidden')
    env = dict(os.environ if base_env is None else base_env)
    for name in ('MAIL_USER','MAIL_PASS','QUEUE_DB','MAIL_ENV_FILE',
                 'IMAP_HOST','IMAP_PORT','IMAP_CONNECT_HOST','IMAP_CONNECT_PORT',
                 'SMTP_HOST','SMTP_PORT','SMTP_CONNECT_HOST','SMTP_CONNECT_PORT',
                 'SMTP_FALLBACK_CONNECT_HOST','SMTP_FALLBACK_CONNECT_PORT'):
        env.pop(name, None)
    # The legacy engine defaults to a different provider (NetEase). It is
    # unsafe to inherit its defaults or another worker's host/tunnel config.
    host='smtp.hostinger.com';port=465
    if smtp_profile is not None:
        if (smtp_profile.get('account_id')!=context.account_id or
                smtp_profile.get('owner_user_id')!=context.owner_user_id or
                smtp_profile.get('mailbox')!=context.sender or
                smtp_profile.get('smtp_login')!=context.sender or
                smtp_profile.get('security') not in ('ssl_tls','starttls')):
            raise LegacyContextError('CRM SMTP profile not bound to worker')
        host=smtp_profile.get('smtp_host')
        port=smtp_profile.get('smtp_port')
        if (not isinstance(host,str) or
            not re.fullmatch(r'[a-z0-9.-]{4,253}',host) or
            type(port)!=int or (port,smtp_profile['security']) not in
                ((465,'ssl_tls'),(587,'starttls'))):
            raise LegacyContextError('SMTP transport profile invalid')
    env.update({'MAIL_USER': context.sender, 'MAIL_PASS': secret,
                'QUEUE_DB': str(queue),
                'MAIL_ENV_FILE': str(queue.parent / ('no_legacy_env_' + context.account_id)),
                'IMAP_HOST':'imap.hostinger.com','IMAP_PORT':'993',
                'IMAP_CONNECT_HOST':'imap.hostinger.com','IMAP_CONNECT_PORT':'993',
                'SMTP_HOST':host,'SMTP_PORT':str(port),
                'SMTP_CONNECT_HOST':host,'SMTP_CONNECT_PORT':str(port),
                # Independent direct TCP route for the verified Hostinger
                # endpoint. The original SMTP bridge still verifies the TLS
                # certificate against SMTP_HOST, never against this IP.
                # Only enable for the matching 465/SSL profile; an obsolete
                # backup simply fails closed after the normal DNS route.
                'SMTP_FALLBACK_CONNECT_HOST':(
                    '172.65.255.143' if host=='smtp.hostinger.com' and port==465
                    else ''),
                'SMTP_FALLBACK_CONNECT_PORT':(
                    '465' if host=='smtp.hostinger.com' and port==465 else '0')})
    return env


def assert_legacy_import_safe(loaded_modules: set[str]) -> None:
    if any(name in loaded_modules for name in LEGACY_MODULES):
        raise LegacyContextError('Legacy singleton already imported; use isolated process')


def assert_engine_identity(context: MailboxContext, config) -> None:
    if (config.MAIL_USER != context.sender or
            Path(config.DB_PATH).resolve() != context.queue_path.resolve()):
        raise LegacyContextError('Legacy engine imported another mailbox identity')
