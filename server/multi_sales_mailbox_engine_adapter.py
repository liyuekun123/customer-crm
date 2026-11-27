"""Account-scoped facade for the shared 4192 email-service operation contract.

Adapters are explicitly injected; this module never imports the legacy
process-global email_service, config, SMTP, IMAP, or scheduler modules.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Callable

from multi_sales_mailbox_engine_registry import MailboxContext, MailboxEngineError


@dataclass(frozen=True)
class MailboxOperations:
    smtp_send_result: Callable
    schedule_add_result: Callable
    schedule_get_result: Callable
    schedule_cancel_result: Callable
    imap_history_search_result: Callable
    thread_headers_result: Callable
    reply_scan_result: Callable
    bounce_scan_result: Callable
    archive_recovery_result: Callable


class MailboxEngine:
    """Bound service facade. Production operations must be owner-authorized upstream."""
    def __init__(self, context: MailboxContext, operations: MailboxOperations):
        self.context=context
        self._ops=operations
        for name in MailboxOperations.__dataclass_fields__:
            if not callable(getattr(operations,name)):
                raise MailboxEngineError('Missing account-scoped operation: '+name)

    def _check_sender(self, expected_sender: str):
        if expected_sender != self.context.sender:
            raise MailboxEngineError('Authenticated SMTP sender mismatch')

    def smtp_send_result(self, *, expected_sender: str, **kwargs):
        self._check_sender(expected_sender)
        return self._ops.smtp_send_result(**kwargs)

    def schedule_add_result(self, *, expected_sender: str, **kwargs):
        self._check_sender(expected_sender)
        return self._ops.schedule_add_result(**kwargs)

    def schedule_get_result(self, ref):
        return self._ops.schedule_get_result(ref)

    def schedule_cancel_result(self, ref):
        return self._ops.schedule_cancel_result(ref)

    def imap_history_search_result(self, **kwargs):
        return self._ops.imap_history_search_result(**kwargs)

    def thread_headers_result(self, **kwargs):
        return self._ops.thread_headers_result(**kwargs)

    def reply_scan_result(self, **kwargs):
        return self._ops.reply_scan_result(**kwargs)

    def bounce_scan_result(self, **kwargs):
        return self._ops.bounce_scan_result(**kwargs)

    def archive_recovery_result(self, ref, **kwargs):
        return self._ops.archive_recovery_result(ref, **kwargs)
