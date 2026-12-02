"""Prospect Worker-owned reservation of native source attempts.

Reserve the bounded maximum before launching the Agent; settle the observed
count only for a confirmed result or definitive no-start. Unknown outcomes
retain the reservation. No new database schema or independent budget.
"""
from __future__ import annotations
import json
import re
import email_ai_provider as A


class ProspectSourceAccount:
    def __init__(self,conn,item,context,owner):
        self.conn=conn
        self.item=item
        self.owner=owner
        self.base=int(context.get("source_attempts_consumed") or 0)
        self.cap=self.base+int(context.get("remaining_source_attempts") or 0)

    def _read(self):
        row=self.conn.execute("""SELECT t.note FROM tasks t JOIN customers c ON c.id=t.customer_id
            WHERE t.id=? AND t.customer_id=? AND t.status='open'
            AND t.processing_state='research_running' AND COALESCE(t.attempt_index,0)=?
            AND c.owner_user_id=? AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
            AND c.source_primary='Prospect Discovery'""",
            (self.item["task_id"],self.item["customer_id"],int(self.item.get("attempt_index") or 0),self.owner)).fetchone()
        if not row:
            raise A.ProviderQuotaError("Neon 潜客研究任务已失去准入；未调用")
        raw=row["note"]
        note=json.loads(raw or "{}")
        if not isinstance(note,dict):raise ValueError("native_source_note")
        return raw,note

    def _write(self,raw,note):
        changed=self.conn.execute("""UPDATE tasks SET note=? WHERE id=? AND customer_id=?
            AND status='open' AND processing_state='research_running' AND COALESCE(attempt_index,0)=?
            AND COALESCE(note,'')=COALESCE(?,'')
            AND EXISTS(SELECT 1 FROM customers c WHERE c.id=tasks.customer_id AND c.owner_user_id=?
              AND c.excluded=0 AND COALESCE(c.merged_into,'')='' AND c.source_primary='Prospect Discovery')""",
            (json.dumps(note,ensure_ascii=False),self.item["task_id"],self.item["customer_id"],
             int(self.item.get("attempt_index") or 0),raw,self.owner)).rowcount
        if changed!=1:
            self.conn.rollback()
            raise A.ProviderResultUncertain("Neon 研究预算记录并发变更")
        self.conn.commit()

    def reserve(self,key,count):
        if not re.fullmatch(r"[0-9a-f]{64}",key) or type(count) is not int or not 0<=count<=12:
            raise ValueError("native_source_reservation")
        raw,note=self._read()
        rows=note.get("native_source_reservations") or {}
        if not isinstance(rows,dict) or len(rows)>=64:raise ValueError("native_source_ledger")
        used=max(self.base,int(note.get("source_attempts_consumed") or 0))
        prior=rows.get(key)
        # Same key can be rearmed only after a positively proven zero-call.
        if prior and prior!={"reserved":count,"actual":0,"state":"settled"}:
            raise A.ProviderResultUncertain("Neon 研究已有未确认预算预留")
        if used+count>self.cap:
            raise A.ProviderQuotaError("Neon 潜客研究来源预算不足；未调用")
        rows[key]={"reserved":count,"actual":None,"state":"reserved"}
        note["native_source_reservations"]=rows
        note["source_attempts_consumed"]=used+count
        self._write(raw,note)

    def settle(self,key,actual):
        raw,note=self._read()
        rows=note.get("native_source_reservations") or {}
        entry=rows.get(key) or {}
        maximum=entry.get("reserved")
        if type(actual) is not int or type(maximum) is not int or not 0<=actual<=maximum:
            raise ValueError("native_source_settlement")
        if entry.get("state")=="settled":
            if entry.get("actual")!=actual:raise ValueError("native_source_settlement_conflict")
            return
        if entry.get("state")!="reserved":raise ValueError("native_source_reservation_missing")
        used=int(note.get("source_attempts_consumed") or 0)
        if used<maximum:raise ValueError("native_source_consumption_invalid")
        note["source_attempts_consumed"]=used-maximum+actual
        rows[key]={"reserved":maximum,"actual":actual,"state":"settled"}
        note["native_source_reservations"]=rows
        self._write(raw,note)

    def assert_settled(self,prefix,actual):
        _,note=self._read()
        rows=note.get("native_source_reservations") or {}
        matches=[v for k,v in rows.items() if k.startswith(prefix)]
        if len(matches)!=1 or matches[0].get("state")!="settled" or matches[0].get("actual")!=actual:
            raise A.ProviderResultUncertain("Neon 原文预算回执未确认")
