"""Private PG adapter for the actual deterministic notification recovery rules."""
from notification_recovery_service import outbox_recovery_rule


class PrivateNotificationRecovery:
    def __init__(self,pool):
        from postgres_runtime_pool import RuntimePool,endpoint
        if not isinstance(pool,RuntimePool) or pool.role!="p3_notification_recovery":
            raise ValueError("Private notification recovery pool required")
        endpoint(pool.root,pool.role,"rehearsal-marker")
        self.pool=pool

    def run(self,limit=500,*,run_id):
        if not run_id or type(limit) is not int or not 1<=limit<=2000:
            raise ValueError("Invalid recovery parameters")
        with self.pool.transaction() as c:
            notices=c.execute("""SELECT id,kind,dedupe_key,outbox_id FROM crm_notifications
                WHERE is_resolved=0 AND kind IN ('stale_reply_draft','whatsapp_cancel_failed','email_delivery')
                ORDER BY updated_at,id LIMIT %s FOR UPDATE SKIP LOCKED""",(limit,)).fetchall()
            stamp=c.execute("SELECT to_char(clock_timestamp() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS')").fetchone()[0]
            items=[]
            resolved=[]
            def load(channel,oid,delivery):
                return c.execute("SELECT lock_notification_outbox(%s,%s,%s)",(channel,oid,delivery)).fetchone()[0]
            for notice in notices:
                item=outbox_recovery_rule(dict(notice),load)
                if item is None:continue
                items.append(item)
                if not item["should_resolve"]:continue
                if c.execute("""UPDATE crm_notifications SET is_resolved=1,resolved_at=%s,updated_at=%s
                     WHERE id=%s AND is_resolved=0""",(stamp,stamp,item["notification_id"])).rowcount!=1:
                    raise RuntimeError("Notification changed during recovery")
                c.execute("""INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,changed_at)
                    VALUES('crm_notifications',%s,'is_resolved','0','1','notification_recovery',%s,%s,%s)""",
                    (item["notification_id"],"P3.5 自动恢复收口："+item["reason"],run_id,stamp))
                resolved.append({k:item[k] for k in ("notification_id","dedupe_key","reason")})
            return {"ok":True,"checked":len(items),"resolved_count":len(resolved),
                    "keep_open":len(items)-len(resolved),"resolved":resolved,
                    "scope":"outbox_recovery_rules","unhandled_kinds_not_processed":True}
