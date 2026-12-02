"""M732: explain a formal mailbox's enabled flag from first-party audit data.

This is read-only account state PROVENANCE, not a permission adjustment.
The absence of an enable/disable change_log record is NOT proof that an
administrator never changed the account; report history as unavailable.
Production send authorization still uses the existing bound_mailbox gate.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB


class EnableHistoryError(ValueError):
    pass


def inspect(db:Path,actor:str,account_id:str)->dict:
    path=Path(db)
    if path.is_symlink() or not path.is_file():
        raise EnableHistoryError("Formal CRM file cannot be verified")
    try:
        with closing(sqlite3.connect(
            path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            # Authenticate the exact current active owner on every check.
            owner=HUB._mailbox(conn,actor,account_id)
            import database_access as DB_ACCESS
            if DB_ACCESS.db_dialect(conn) == "postgresql":
                fields_ca = DB_ACCESS.table_columns(conn, "channel_accounts")
                if "enabled" not in fields_ca:
                    raise EnableHistoryError("Formal enabled schema unavailable")
                drow = conn.execute(
                    """SELECT column_default FROM information_schema.columns
                       WHERE table_schema=current_schema() AND table_name='channel_accounts'
                         AND column_name='enabled'"""
                ).fetchone()
                default = str((drow[0] if drow else "") or "").split("::")[0].strip(" ()'")
                if default not in ("0","1"):
                    raise EnableHistoryError("Mailbox enable default not recognized")
                if not DB_ACCESS.table_exists(conn, "change_log"):
                    raise EnableHistoryError("No audit history schema")
                required={"entity","entity_id","field","old_value",
                          "new_value","changed_at"}
                fields=DB_ACCESS.table_columns(conn, "change_log")
                if not required.issubset(fields):
                    raise EnableHistoryError("Incomplete change audit schema")
            else:
                cols={str(r["name"]):r for r in conn.execute(
                    "PRAGMA table_info(channel_accounts)")}
                if "enabled" not in cols:
                    raise EnableHistoryError("Formal enabled schema unavailable")
                default=str(cols["enabled"]["dflt_value"] or "").strip(" ()'")
                if default not in ("0","1"):
                    raise EnableHistoryError("Mailbox enable default not recognized")
                tables={r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if "change_log" not in tables:
                    raise EnableHistoryError("No audit history schema")
                required={"entity","entity_id","field","old_value",
                          "new_value","changed_at"}
                fields={r["name"] for r in conn.execute(
                    "PRAGMA table_info(change_log)")}
                if not required.issubset(fields):
                    raise EnableHistoryError("Incomplete change audit schema")
            audit=conn.execute(
                """SELECT old_value,new_value,changed_at FROM change_log
                   WHERE entity='channel_accounts' AND entity_id=?
                     AND field='enabled' ORDER BY id""",
                (account_id,)).fetchall()
            # Only two recognized states are allowed; ambiguous audit
            # cannot be upgraded to formal send permission.
            if any(str(r["new_value"] or "") not in ("0","1")
                   for r in audit):
                raise EnableHistoryError("Invalid recorded mailbox transition")
            enabled=owner["enabled"]
            if enabled not in (0,1):
                raise EnableHistoryError("Current enabled flag invalid")
            last=str(audit[-1]["new_value"]) if audit else None
            inconsistent=last is not None and int(last)!=enabled
            if inconsistent:
                kind="current_state_differs_from_latest_audit"
            elif not audit and enabled==0 and default=="0":
                kind="disabled_with_no_logged_enable_transition"
            elif not audit:
                kind="state_history_not_evidenced"
            elif enabled==1:
                kind="enabled_with_logged_transition"
            else:
                kind="disabled_with_logged_transition"
            return {
                "ok":True,"account_id":account_id,
                "formal_enabled":bool(enabled),
                "verification_status":owner["verification_status"],
                "formal_transport_status":owner["transport_status"],
                "schema_default_enabled":int(default),
                "logged_enabled_transitions":sum(
                    r["new_value"]=="1" for r in audit),
                "logged_disabled_transitions":sum(
                    r["new_value"]=="0" for r in audit),
                "latest_logged_transition_time":(
                    audit[-1]["changed_at"] if audit else None),
                "audit_state_consistent":not inconsistent,
                "classification":kind,
                # No historical record does not prove that it was never
                # enabled out-of-band, so the origin remains uncertain.
                "original_reason_proved":False,
                "owner_checked":True,
                "can_send":False,
                "should_enable_automatically":False,
                "physical_4192_should_stop":False,
                "database_writes":0,
                "smtp_calls":0,
            }
    except (sqlite3.Error,HUB.MailHubRegistryError,OSError) as exc:
        raise EnableHistoryError("Formal owner/audit cannot be verified") from exc


def inspect_pair(db:Path,bindings:tuple[tuple[str,str],...])->dict:
    if (len(bindings)!=2 or len(set(bindings))!=2
            or len({owner for owner,_ in bindings})!=2):
        raise EnableHistoryError("Requires two different account owners")
    entries={account:inspect(db,actor,account)
             for actor,account in bindings}
    return {"ok":True,"accounts":entries,
            "automatic_enable_changes":0,"can_send":False,
            "old_physical_mail_transport_changed":False}
