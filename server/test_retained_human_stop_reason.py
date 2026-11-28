import json
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
import retained_human_stop_reason as R
import test_multi_sales_original_ui_contract as UI

def sample(route="pause_low_fit_review"):
    research={"official_evidence":[{"source_url":"https://example.test/","excerpt":"Beverage supplier"}],
              "ai_semantic_review":{"status":"reviewed","decision":"nonbuyer","confidence":.95,
                 "reason":"No direct additive procurement evidence",
                 "grounded_evidence_refs":[{"source_url":"https://example.test/","excerpt":"Beverage supplier"}]}}
    task={"task_type":"lanjing_existing_contact_replacement","processing_state":"needs_human",
          "policy_json":json.dumps({"retained_agent_next_action":route}),
          "last_worker_at":"2026-11-28 12:00:00"}
    return task,research

class ReasonTests(unittest.TestCase):
    def test_truncated_legacy_keeps_only_supported_fields(self):
        t,r=sample()
        raw=json.dumps(r)
        t["note"]="Worker公开证据："+raw[:raw.index('"reason"')+12]
        p=R.presentation(t)
        self.assertIn("95%",p["stop_reason"])
        self.assertEqual(p["stop_details"]["ai_reason"],"")
        self.assertEqual(p["stop_details"]["ai_evidence"],[])
        self.assertEqual(len(p["stop_details"]["official_evidence"]),1)

    def test_new_summary_and_latest_failure(self):
        t,r=sample()
        policy=json.loads(t["policy_json"])
        policy["retained_human_stop"]=R.capture(policy["retained_agent_next_action"],r)
        t["policy_json"]=json.dumps(policy)
        self.assertEqual(R.presentation(t)["stop_details"]["ai_reason"],r["ai_semantic_review"]["reason"])
        t["policy_json"]=json.dumps({"retained_agent_next_action":"pause_low_fit_review"})
        t["note"]="Worker公开证据："+json.dumps(r)+"\nWorker临时失败自动退避：TimeoutError"
        self.assertIsNone(R.presentation(t)["stop_details"]["confidence"])
        t["processing_state"]="research_due"
        self.assertEqual(R.presentation(t),{})

    def test_exhausted_is_not_nonbuyer(self):
        t,r=sample("exhausted_official_channels_review")
        t["note"]="Worker公开证据："+json.dumps({"official_evidence":r["official_evidence"]})
        self.assertIn("尚未找到",R.presentation(t)["stop_reason"])
        self.assertIsNone(R.presentation(t)["stop_details"]["decision"])

    def test_owner_work_endpoint_only_projects_own_reasons(self):
        f=UI.OriginalUIContractTests("test_m638_own_manual_tasks_visible_but_foreign_private_task_note_hidden")
        f.setUp();self.addCleanup(f.doCleanups)
        t,r=sample()
        stamp=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d 00:00:00")
        for tid,cid,uid,word in (("TSK-SYN-A","CUS-FAKE","usr_alex","private alpha"),
                                  ("TSK-SYN-I","CUS-IRIS","usr_fake_iris","private beta")):
            r["ai_semantic_review"]["reason"]=word
            f.conn.execute("""INSERT INTO tasks(id,customer_id,action,status,assigned_user_id,is_send,
                   worker_state,processing_state,task_type,policy_json,note,due_date)
                   VALUES(?,?,?,'open',?,0,'manual_only',?,?,?,?,?)""",
                   (tid,cid,"Synthetic research",uid,t["processing_state"],t["task_type"],
                    t["policy_json"],"Worker公开证据："+json.dumps(r),stamp))
        f.conn.commit()
        for uid,tid,secret in (("usr_alex","TSK-SYN-A","private beta"),("usr_fake_iris","TSK-SYN-I","private alpha")):
            response=f.get("/api/today/owner-work",uid=uid)
            self.assertEqual(response.status_code,200,response.text)
            rows=response.json()["task_work"]["human"]
            row=next(x for x in rows if x["id"]==tid)
            self.assertIn("95%",row["stop_reason"])
            self.assertNotIn(secret,str(rows))
