"""M6-62 fail-closed account probe policy, offline rehearsal only.

This code has no access to macOS Keychain, external mail hosts, or real
SMTP/IMAP. Its output is NOT permission to send mail. The policy tracks
whether a synthetic worker can safely report its existing fake IMAP/SMTP
readiness without confusing that state with dispatch authorization.
"""
from __future__ import annotations

from dataclasses import dataclass

import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_transport_m661 as TRANSPORT


class ProbePolicyError(ValueError):
    pass


@dataclass(frozen=True)
class ProbeSummary:
    account_id:str
    runtime_slot:str
    checked:bool
    imap_ready:bool
    smtp_ready:bool
    send_enabled:bool=False
    authenticated_real_server:bool=False


def report_synthetic(spec:RUNTIME.RuntimeSpec,
                     provider:TRANSPORT.FakeCredentialProvider,
                     factory:TRANSPORT.FakeConnectionFactory)->ProbeSummary:
    if not isinstance(spec,RUNTIME.RuntimeSpec) or not spec.sender.endswith("@example.test"):
        raise ProbePolicyError("Only isolated fictional mailboxes can be tested")
    try:
        result=TRANSPORT.probe(spec,provider,factory)
    except TRANSPORT.TransportIsolationError as exc:
        raise ProbePolicyError("Mailbox authentication simulation failed") from None
    if (result.get("account_id")!=spec.account_id
        or result.get("slot")!=spec.slot
        or result.get("transport")!="mock_only"
        or result.get("real_network_used") is not False
        or result.get("smtp_messages_sent")!=0
        or result.get("send_enabled") is not False):
        raise ProbePolicyError("Unsafe or mismatched probe result")
    return ProbeSummary(spec.account_id,spec.slot,True,
                        result.get("imap_authenticated") is True,
                        result.get("smtp_authenticated") is True)
