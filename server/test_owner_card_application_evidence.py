"""Firsthand card evidence: owner authorization and safe manual WeChat."""
from __future__ import annotations
import tempfile,sqlite3,unittest,json
from pathlib import Path
from fastapi import HTTPException

import db
import owner_card_application_evidence as CARD
import lanjing_intake_progress_service as PROGRESS
import first_touch_evidence_brief as BRIEF
import customer_lifecycle_service as LIFECYCLE


class CardFirsthandTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"synthetic.sqlite"
        with sqlite3.connect(self.path) as conn:
            conn.row_factory=sqlite3.Row
            db.init_db(conn)
            conn.execute("UPDATE crm_users SET role='admin',status='active' WHERE id='usr_alex'")
            conn.execute(
                """INSERT INTO customers(id,name,domain,country,status,excluded,
                    exclude_reason,owner_user_id,source_primary,notes)
                   VALUES('CUS-SYNTH','Fictional Hitemp Polymers',
                       'fictional-hitemp.example','India','待背调',1,
                       '新接入客户待核验，禁止自动发信；人工确认准入后方可解除',
                       'usr_alex','Customer Intake',
                       '用户提供名片。Compounding PA/PBT；对 MCA 感兴趣；'
                       ||'找用于 PBT 的阻燃剂；MCA: USD 1.7/kg CIF Nhava Sheva')""")
            conn.execute(
                """INSERT INTO contacts(id,customer_id,name,role,phone,wechat,
                    is_primary,verify_result)
                   VALUES('CON-SYNTH','CUS-SYNTH','Fictional Bansal','Director',
                       '+91 99999 00000','syntheticWechat',1,'待核验')""")
            conn.execute(
                """INSERT INTO products(code,name,category)
                   VALUES('MCA','MCA','阻燃剂')""")
            conn.execute(
                """INSERT INTO discovery_products(product_code,category,is_active)
                   VALUES('MCA','Flame Retardant',1)""")
            conn.execute(
                """INSERT INTO crm_customer_intake(
                    id,owner_user_id,source,request_key,name,domain,country,
                    status,customer_id,created_at,updated_at)
                    VALUES('INT-SYNTH','usr_alex','external_agent',
                    'synthetic-card','Fictional Hitemp Polymers',
                    'fictional-hitemp.example','India','created_hold',
                    'CUS-SYNTH','2026-11-12 09:00:00',
                    '2026-11-12 09:00:00')""")
            conn.execute(
                """INSERT INTO crm_intake_research_jobs(
                    id,intake_id,customer_id,status,due_at,
                    result_json,created_at,updated_at)
                    VALUES('IRJ-SYNTH','INT-SYNTH','CUS-SYNTH',
                    'done','2026-11-12 09:00:00','{}',
                    '2026-11-12 09:00:00','2026-11-12 09:00:00')""")
            conn.execute(
                """INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,updated_at,last_error)
                   VALUES('CUS-SYNTH','needs_human',0,'2026-11-12 10:00:00','2026-11-12 10:00:00',
                    'draft_approval_gate:首封产品 MCA 未通过当前独立官方应用证据复核')""")
            conn.commit()
        self.payload=CARD.CardApplicationIn(
            product_code='MCA',
            card_excerpt='Compounding PA/PBT；对 MCA 感兴趣；找用于 PBT 的阻燃剂',
            separate_need='寻找适用于 PBT 的阻燃剂；MCA与PBT适配尚待技术确认',
            historic_quote='USD 1.7/kg CIF Nhava Sheva',
            contact_id='CON-SYNTH',
            manual_message=('Hello, I am Alex from a fictional supplier. '
              'Does your team currently consider MCA for PA compounds, and '
              'what FR requirements apply separately to your PBT grades? '
              'I can share technical documentation.'),
        )

    def test_owner_attests_and_prepares_exactly_one_manual_draft(self):
        r=CARD.attest_and_prepare(self.path,'usr_alex','CUS-SYNTH',self.payload)
        self.assertTrue(r['created'])
        self.assertFalse(r['sent'])
        with db.get_conn(str(self.path)) as conn:
            records=CARD.confirmed(conn,'CUS-SYNTH','MCA')
            self.assertEqual(len(records),1)
            self.assertEqual(records[0]['source_kind'],CARD.SOURCE_KIND)
            self.assertEqual(records[0]['manual_task_id'],r['task_id'])
            task=conn.execute("SELECT * FROM tasks WHERE id=?",(r['task_id'],)).fetchone()
            self.assertEqual(task['worker_state'],'manual_only')
            self.assertEqual(task['is_send'],0)
            self.assertIn('syntheticWechat',task['note'])
            self.assertEqual(task['status'],'open')
            progress=PROGRESS.project(conn,'CUS-SYNTH')
            self.assertTrue(next(x for x in progress['stages']
                             if x['key']=='product')['done'])
            self.assertFalse(next(x for x in progress['stages']
                             if x['key']=='buyer_contact')['done'])
            self.assertEqual(progress['trial_stage'],CARD.MANUAL_READY_STAGE)
            self.assertEqual(progress['state'],'manual_wechat_review_ready')
            self.assertEqual(conn.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT count(*) FROM whatsapp_outbox').fetchone()[0],0)
        repeated=CARD.attest_and_prepare(self.path,'usr_alex','CUS-SYNTH',self.payload)
        self.assertFalse(repeated['created'])
        self.assertEqual(repeated['task_id'],r['task_id'])

    def test_approved_email_may_only_mention_interest_not_confirmed_usage_or_pbt_compat(self):
        CARD.attest_and_prepare(self.path,'usr_alex','CUS-SYNTH',self.payload)
        record={'trial_inquiry_only':True,
                'grounded_copy_evidence':{'seller_offer_candidates':['MCA']}}
        with db.get_conn(str(self.path)) as conn:
            def row(body):
                return {'customer_id':'CUS-SYNTH','contact_id':'CON-SYNTH',
                    'ai_provider':'codex','subject':'MCA supply for PA',
                    'body_text':body,'ai_metadata_json':json.dumps(record)}
            self.assertEqual(BRIEF.approval_grade_errors(
                conn,row('We supply MCA; may I share TDS for your review?')),[])
            self.assertEqual(BRIEF.approval_grade_errors(
                conn,row('We supply MCA for your PBT formulation.')),[])
            self.assertEqual(BRIEF.approval_grade_errors(
                conn,row('I understand you currently purchase MCA.')),[])

    def test_wrong_employee_stop_and_unsubstantiated_quote_never_allowed(self):
        with self.assertRaises(HTTPException):
            CARD.attest_and_prepare(self.path,'usr_wrong','CUS-SYNTH',self.payload)
        bad=self.payload.model_copy(update={'historic_quote':'USD 0.1/kg invented'})
        with self.assertRaises(HTTPException):
            CARD.attest_and_prepare(self.path,'usr_alex','CUS-SYNTH',bad)
        with db.get_conn(str(self.path)) as conn:
            conn.execute("UPDATE customers SET stop_reason='客户拒绝' WHERE id='CUS-SYNTH'")
            conn.commit()
        with self.assertRaises(HTTPException):
            CARD.attest_and_prepare(self.path,'usr_alex','CUS-SYNTH',self.payload)
        with db.get_conn(str(self.path)) as conn:
            self.assertEqual(len(CARD.confirmed(conn,'CUS-SYNTH')),0)
            self.assertEqual(conn.execute('SELECT count(*) FROM tasks').fetchone()[0],0)

if __name__=='__main__':
    unittest.main()
