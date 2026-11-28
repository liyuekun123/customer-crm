"""Isolated PG cycle execution with injected, non-production step handlers.

No implicit SQLite/production handler fallback. Checkpoint failures propagate;
an unknown external result is not retried or converted to a successful step.
"""
import datetime
import time

from orchestrator_checkpoint_repository import PrivatePostgresCheckpoints
from worker_orchestrator_service import STEP_ORDER,PAUSED_BACKGROUND_ALLOWED_STEPS,partial_failures,ORCHESTRATOR_VERSION
from crm_runtime_control import paused_result


def _stamp():
    from zoneinfo import ZoneInfo
    return datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


def run_private_cycle(ledger,handlers,*,limit,requested_by,holding,automation_enabled,notification_recovery=None,general_task_worker=None):
    if not isinstance(ledger,PrivatePostgresCheckpoints) or ledger.steps!=STEP_ORDER:
        raise ValueError("Private PG ledger with canonical step order required")
    expected=set(STEP_ORDER)
    if general_task_worker is not None:
        from postgres_general_task_worker import PrivateGeneralTaskWorker
        if not isinstance(general_task_worker,PrivateGeneralTaskWorker) or general_task_worker.claims.pool.root!=ledger.pool.root:
            raise ValueError("General task worker must share the private PG instance")
        expected.remove("general_task_worker")
    if notification_recovery is not None:
        from postgres_notification_recovery import PrivateNotificationRecovery
        if not isinstance(notification_recovery,PrivateNotificationRecovery) or notification_recovery.pool.root!=ledger.pool.root:
            raise ValueError("Notification recovery must share the private PG instance")
        expected.remove("notification_cleanup")
    if set(handlers)!=expected or not all(callable(v) for v in handlers.values()):
        raise ValueError("Every isolated handler must be explicitly provided")
    rid=ledger.create(limit=limit,actor=requested_by,stamp=_stamp())
    results=[]
    partial=[]
    drained=False
    fatal=None
    for index,name in enumerate(STEP_ORDER,1):
        if holding():
            drained=True
            break
        ledger.start(rid,index,stamp=_stamp())
        start=time.monotonic()
        # An exception from a handler has no proven external outcome.
        # Leave its durable start unresolved; do not replay or close the cycle.
        if requested_by=="orchestrator_background" and not automation_enabled() and name not in PAUSED_BACKGROUND_ALLOWED_STEPS:
            result=paused_result(source=f"orchestrator:{name}")
        elif name=="notification_cleanup" and notification_recovery is not None:
            result=notification_recovery.run(limit=500,run_id=rid)
        elif name=="general_task_worker" and general_task_worker is not None:
            result=general_task_worker.run(limit,run_id=rid,holding=holding)
        else:
            result=handlers[name](limit)
        if not isinstance(result,dict) or type(result.get("ok")) is not bool:
            raise ValueError("Unknown isolated step outcome")
        duration=int((time.monotonic()-start)*1000)
        failures=partial_failures(result)
        if not result["ok"]:
            fatal=str(result.get("error") or name+" failed")
            if fatal.startswith("partial_failure:"):fatal="step_failed:"+fatal
            state="failed"
            error=fatal
        elif failures:
            state="partial_failure"
            error="partial_failure:"+",".join(f["path"] for f in failures)
            partial.extend({"step":name,**f} for f in failures)
        else:
            state="completed"
            error=None
        ledger.finish(rid,index,status="completed" if state=="completed" else "failed",
                      duration=duration,result=result,error=error,stamp=_stamp())
        row={"index":index,"name":name,"status":state,"duration_ms":duration,"result":result}
        if failures and not fatal:row["partial_failures"]=failures
        if fatal:row["error"]=fatal
        results.append(row)
        if fatal:break
    payload={"ok":not (fatal or partial),"run_id":rid,"version":ORCHESTRATOR_VERSION,
             "outcome":"failed" if fatal else "partial_failure" if partial else "completed",
             "partial_failures":partial,"completed_steps":sum(r["status"]=="completed" for r in results),
             "steps":results,"recovered_stale_run_id":None,"approved":False,"scheduled":False,"sent":False}
    if drained:payload["release_drained"]=True
    if fatal:payload["stopped_after"]=results[-1]["name"]
    reason=fatal or ("partial_failure:"+",".join(f["step"]+"/"+f["path"] for f in partial)[:400] if partial else None)
    ledger.close(rid,status="completed" if payload["ok"] else "failed",
                 reason=reason or ("release_drain" if drained else None),stamp=_stamp(),drained=drained,payload=payload)
    return payload
