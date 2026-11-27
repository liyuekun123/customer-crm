"""M731 migration fence: double-snapshot metadata-only SMTP queue audit.

This diagnoses whether two independent readings of the old physical queue
are stable; it never permits a cutover or a send. An open 4192 scheduler may
change the queue between reads, so read-only stability is NOT a durable
transaction or a proof that 4192 was stopped. Do not use this report as
a substitute for a signed maintenance fence and atomic handover.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import multi_sales_mail_hub_outbound_m723 as OUTBOUND
import multi_sales_mail_hub_commission_preflight_m730 as PRE
import multi_sales_mail_hub_m658 as HUB


class CutoverFenceError(ValueError):
    pass


def _read_one(db:Path,root:Path,owner:str,account:str,*,physical_map=None)->dict:
    try:
        status=OUTBOUND.inspect_readonly(
            db,owner,account,root,queue_map=physical_map)
        if status.get("ok") is not True:
            raise CutoverFenceError("Account evidence unavailable")
        physical=status["physical_queue"]
        history=status["historical_exact_reconciliation"]
        formal=status["crm_outbox"]
        return {
            "physical_total":physical["record_count"],
            "physical_sent":physical["terminal_status_counts"]["sent"],
            "physical_cancelled":physical["terminal_status_counts"]["cancelled"],
            "physical_failed":physical["terminal_status_counts"]["failed"],
            "physical_in_flight":physical["in_flight_count"],
            "physical_unknown_status":physical["unknown_status_count"],
            "physical_duplicate_external_id":physical["duplicate_external_id_count"],
            "physical_missing_external_id":physical["missing_external_id_count"],
            "physical_sent_not_archived":physical["sent_not_archived_count"],
            "physical_private_permissions":physical["legacy_file_permissions_private"],
            "history_exact_sent":history.get("exact_sent_evidence_count",0),
            "history_proven":history.get("ok") is True,
            "legacy_formal_unconfirmed":
                formal["legacy_unbound_delivery_unconfirmed_count"],
            "history_blockers":tuple(sorted(history["migration_blockers"])),
            "existing_blockers":tuple(sorted(status["migration_blockers"])),
        }
    except (HUB.MailHubRegistryError,OUTBOUND.OutboundAuditError,
            KeyError,sqlite3.Error,TypeError) as exc:
        raise CutoverFenceError("Unable to prove queue handover state") from exc


def inspect_twice(db:Path,root:Path,
                  bindings:tuple[tuple[str,str],...],
                  *,physical_map=None,observer=None)->dict:
    """No sleeps, leases, joins, locks, claims or writes: diagnosis only.

    A user-authorized future physical cutover must repeat checks while
    holding an independent writer-exclusion fence. This method refuses to
    infer 'safe to migrate' even for zero pending and matching snapshots.
    """
    if (len(bindings)!=2 or len(set(bindings))!=2
            or len({actor for actor,_ in bindings})!=2
            or len({account for _,account in bindings})!=2):
        raise CutoverFenceError("Two distinct account owners required")
    try:
        structural=PRE.inspect_pair(
            db,root,bindings,physical_map=physical_map,
            inspect_keychain_metadata=False)
    except PRE.CommissionPreflightError as exc:
        raise CutoverFenceError("Employee SMTP identities unavailable") from exc
    if (structural.get("can_send") is not False
            or structural.get("ready_to_stop_4192") is not False):
        raise CutoverFenceError("Future SMTP admission unexpectedly enabled")
    first={
        account:_read_one(db,root,actor,account,physical_map=physical_map)
        for actor,account in bindings
    }
    if observer is not None:
        if not callable(observer):
            raise CutoverFenceError("Read-only diagnostic hook invalid")
        observer()  # test fixture only; not used in production CLI
    second={
        account:_read_one(db,root,actor,account,physical_map=physical_map)
        for actor,account in bindings
    }
    if set(first)!=set(second):
        raise CutoverFenceError("Account set changed while reading")
    details={}
    for _actor,account in bindings:
        before=first[account]
        after=second[account]
        changed=before!=after
        reasons=set(after["existing_blockers"])|set(after["history_blockers"])
        if changed:
            reasons.add("live_legacy_queue_changed_between_audits")
        if after["physical_in_flight"]:
            reasons.add("legacy_sender_has_in_flight_work")
        if after["physical_unknown_status"]:
            reasons.add("legacy_sender_has_unrecognized_states")
        if (after["physical_duplicate_external_id"]
                or after["physical_missing_external_id"]):
            reasons.add("legacy_message_id_uniqueness_not_proven")
        if not after["physical_private_permissions"]:
            reasons.add("legacy_queue_permissions_unsafe")
        if after["legacy_formal_unconfirmed"]:
            reasons.add("formal_legacy_delivery_unconfirmed_no_replay")
        if (not after["history_proven"]
                or after["history_exact_sent"]!=after["physical_sent"]):
            reasons.add("sent_history_not_fully_reconciled_no_replay")
        # Read-only cannot stop or bind the original scheduler.
        reasons.add("legacy_writer_exclusion_fence_not_acquired")
        reasons.add("new_production_smtp_not_commissioned")
        details[account]={
            "account_id":account,
            "observations_equal":not changed,
            "initial":{k:v for k,v in before.items() if not k.endswith("blockers")},
            "latest":{k:v for k,v in after.items() if not k.endswith("blockers")},
            "cutover_blockers":sorted(reasons),
            "legacy_sender_frozen":False,
            "may_copy_old_queue":False,
            "may_replay_unproven_delivery":False,
            "may_stop_old_worker":False,
        }
    return {
        "ok":True,
        "mode":"readonly_double_snapshot_no_writer_fence",
        "observations_stable":all(x["observations_equal"] for x in details.values()),
        "credential_metadata_checked":False,
        "smtp_operations":0,
        "queue_writes":0,
        "crm_business_writes":0,
        "can_send":False,
        "may_stop_4192":False,
        "can_execute_cutover":False,
        "accounts":details,
    }
