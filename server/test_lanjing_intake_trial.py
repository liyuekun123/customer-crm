"""Only synthetic customer + mocked website/MX/Provider. Never uses production."""
import os
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException
from starlette.requests import Request

import db
import customer_intake as INTAKE
import lanjing_intake_research_service as RESEARCH
import lanjing_intake_trial_service as TRIAL
import lanjing_intake_progress_service as PROGRESS
import provider_efficiency_guard as EFFICIENCY
import provider_result_receipt as RECEIPTS


class TimeboxedFirstTouchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="test_intake_trial_")
        self.path=str(Path(self.temp.name)/"synthetic.sqlite")
        with self.db() as c:
            db.init_db(c)
            self.customer_id=INTAKE.submit(
                c,INTAKE.cleaned(INTAKE.Lead(
                    company_name="Synthetic Film Polymer Ltd",
                    website="https://synthetic-film-polymer.com",country="Turkey")),
                owner="usr_alex",source="manual_quick",direct=True,
            )["customer_id"]
            c.commit()
        self.fake_db=patch.object(TRIAL,"get_conn",lambda:db.get_conn(self.path))
        self.fake_db.start()
        self.company=patch.object(TRIAL.__import__("company_runtime_scope")
                                  if hasattr(TRIAL,"__import__") else __import__("company_runtime_scope"),
                                  "active_company",return_value="LANJING")
        self.company.start()

    def tearDown(self):
        self.company.stop()
        self.fake_db.stop()
        self.temp.cleanup()

    def db(self):
        return db.get_conn(self.path)

    def fake_research(self,url,products):
        return {
            "website":"https://synthetic-film-polymer.com",
            "pages":[{"url":"https://synthetic-film-polymer.com/contact",
                      "text":"Film masterbatch maker official email info@synthetic-film-polymer.com"}],
            "company_type":"masterbatch",
            "application_keywords":["film"],
            "contacts":[{
                "email":"info@synthetic-film-polymer.com",
                "source_type":"company_contact_page",
                "source_url":"https://synthetic-film-polymer.com/contact",
                "is_gateway":True,
                "verification_status":"unverified",
            }],
            "matches":[],"errors":[],"contact_research_status":"general_contact_only",
        }

    def prepare_research(self):
        with patch.object(RESEARCH,"get_conn",lambda:db.get_conn(self.path)),\
             patch.object(RESEARCH.SCOPE,"active_company",return_value="LANJING"):
            research=RESEARCH.run_once(research_fn=self.fake_research)
        self.assertEqual(research["action"],"researched")

    def prepare_phone_only_card_without_domain(self):
        """Synthetic phone-only business card, no company website/email."""
        self.prepare_card_without_domain()
        card=(
            "用户上传名片（待核验），历史采购没有证明。\n"
            "- 候选联系人：P2；来源：unverified；姓名：Synthetic K. Lee；"
            "岗位：R&D Team Leader；电话：+82 10-9129-9779；"
            "说明：名字缩写，来自名片，无邮箱，无已验证购买需求"
        )
        with self.db() as c:
            c.execute(
                "UPDATE crm_customer_intake SET notes=?,products_json='[]' "
                "WHERE customer_id=?",(card,self.customer_id))
            c.execute(
                "UPDATE customers SET notes=? WHERE id=?",
                (card,self.customer_id))
            c.commit()

    def test_phone_only_card_records_contact_and_research_state_without_draft(self):
        self.prepare_phone_only_card_without_domain()
        with self.db() as c:
            before=c.execute(
                "SELECT status,domain,excluded FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()
            result=TRIAL.reconcile_card_phone_leads(c)
            self.assertEqual(result["phone_only_preserved"],1)
            self.assertEqual(TRIAL.reconcile_card_phone_leads(c)[
                "phone_only_preserved"],0)
            after=c.execute(
                "SELECT status,domain,excluded FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual(tuple(after),tuple(before))
            person=dict(c.execute(
                "SELECT * FROM contacts WHERE customer_id=?",
                (self.customer_id,)).fetchone())
            self.assertEqual(person["name"],"Synthetic K. Lee")
            self.assertEqual(person["phone"],"+82 10-9129-9779")
            self.assertIsNone(person["email"])
            self.assertEqual(person["verify_result"],"待核验")
            self.assertEqual(person["is_do_not_send"],0)
            self.assertIsNone(person["email_mx"])
            self.assertIn("unverified",person["notes"])
            self.assertIn("business card:",person["source"])
            self.assertEqual(person["verify_note"],TRIAL.CARD_PHONE_PENDING_NOTE)
            self.assertIsNone(TRIAL._candidate(c,dict(c.execute(
                "SELECT * FROM customers WHERE id=?",
                (self.customer_id,)).fetchone())))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)
            trial=c.execute(
                "SELECT stage,last_error,outbox_id FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(trial["stage"],"card_phone_research_deferred")
            self.assertEqual(trial["last_error"],
                             "card_phone_saved_email_and_fit_unverified")
            self.assertIsNone(trial["outbox_id"])
            projection=PROGRESS.project(c,self.customer_id)
            self.assertTrue(projection["stages"][0]["done"])
            self.assertFalse(projection["stages"][4]["done"])
            self.assertIn("名片",projection["stages"][4]["detail"])
            self.assertIn("手机",projection["headline"] + projection["next_action_owner"]
                          if "手机" in projection["headline"] else
                          "手机号" + projection["next_action_owner"])
            self.assertEqual(projection["state"],
                             "intake_card_phone_only_evidence_pending")

    def test_phone_only_card_rejects_missing_name_phone_or_untrusted_email(self):
        self.prepare_phone_only_card_without_domain()
        with self.db() as c:
            c.execute(
                "UPDATE crm_customer_intake SET notes=? "
                "WHERE customer_id=?",(
                    "业务名片，只有手机号 +82 10-9129-9779，未写具名联系人",
                    self.customer_id))
            c.commit()
            self.assertEqual(TRIAL.reconcile_card_phone_leads(c)[
                "phone_only_preserved"],0)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM contacts"
            ).fetchone()[0],0)
            c.execute(
                "UPDATE crm_customer_intake SET notes=? "
                "WHERE customer_id=?",(
                    "用户名片\\n"
                    "- 候选联系人：P2；姓名：Test Name；岗位：R&D；"
                    "电话：++ malformed；说明：无邮箱",
                    self.customer_id))
            c.commit()
            self.assertEqual(TRIAL.reconcile_card_phone_leads(c)[
                "phone_only_preserved"],0)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)

    def test_phone_only_trial_reopens_only_after_official_email_and_business_evidence(self):
        self.prepare_phone_only_card_without_domain()
        with self.db() as c:
            TRIAL.reconcile_card_phone_leads(c)
            self.assertEqual(TRIAL.reconcile_card_phone_new_verified_company_evidence(
                c),[])
            c.execute(
                "UPDATE customers SET domain='synthetic-film-polymer.com' "
                "WHERE id=?",(self.customer_id,))
            c.execute(
                """INSERT INTO contacts(
                   id,customer_id,name,email,source,verify_result,is_do_not_send)
                   VALUES('CON-OFFICIAL',?,'Official Gateway',
                          'info@synthetic-film-polymer.com',
                          'Agent官网研究:https://synthetic-film-polymer.com/contact',
                          '待核验',0)""",(self.customer_id,))
            c.commit()
            with patch.object(TRIAL.PROGRESS,"project",return_value={
                    "stages":[{"done":True}]*3}):
                self.assertEqual(
                    TRIAL.reconcile_card_phone_new_verified_company_evidence(c),
                    [self.customer_id])
                self.assertEqual(
                    TRIAL.reconcile_card_phone_new_verified_company_evidence(c),
                    [])
            row=c.execute(
                "SELECT stage,last_error FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(row["stage"],"pending")
            self.assertEqual(row["last_error"],
                             "card_phone_new_company_email_found")
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_phone_only_card_does_not_displace_existing_emailed_contact(self):
        self.prepare_phone_only_card_without_domain()
        with self.db() as c:
            c.execute(
                """INSERT INTO contacts(
                    id,customer_id,name,email,source,verify_result)
                   VALUES('CON-EXISTING',?,'Existing Contact',
                          'contact@example.test','manual','待核验')""",
                (self.customer_id,))
            c.commit()
            self.assertEqual(TRIAL.reconcile_card_phone_leads(c)[
                "phone_only_preserved"],0)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"auto_deferred_no_domain")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM contacts"
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)

    def prepare_card_without_domain(self):
        """Synthetic card claim: no invented website, buyer need or mailbox."""
        card=(
            "用户上传名片（待核验）；所有客户按澜晶新客户开发。"
            "旧手写需求不可当成当前采购。\n"
            "- 候选联系人：P2；来源：unverified；姓名：Synthetic Korean Contact；"
            "岗位：President；邮箱：synthetic.card@naver.com；"
            "电话：+82 10-5555-7000；说明：Printed on user-supplied business card"
        )
        with self.db() as c:
            c.execute(
                """UPDATE customers SET domain=NULL,country='South Korea',
                   notes=?,profile_md='' WHERE id=?""",
                (card,self.customer_id))
            c.execute(
                """UPDATE crm_customer_intake SET notes=?,source='external_agent',
                   domain=NULL WHERE customer_id=? AND status='created_hold'""",
                (card,self.customer_id))
            c.execute(
                """INSERT OR IGNORE INTO crm_intake_trial_jobs(
                    customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_domain',
                          'company_category_not_established',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()

    def test_explicit_card_contact_is_structured_without_website_or_email_guess(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],0)
            account=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)
            ).fetchone())
            self.assertIsNone(account["domain"])
            self.assertEqual(account["status"],"待背调")
            contacts=[dict(x) for x in c.execute(
                "SELECT * FROM contacts WHERE customer_id=?",
                (self.customer_id,))]
            self.assertEqual(len(contacts),1)
            person=contacts[0]
            self.assertEqual(person["name"],"Synthetic Korean Contact")
            self.assertEqual(person["email"],"synthetic.card@naver.com")
            self.assertEqual(person["verify_result"],"待核验")
            self.assertIsNone(person["email_mx"])
            self.assertTrue(person["source"].startswith(
                TRIAL.CARD_SOURCE_PREFIX))
            self.assertTrue(TRIAL._card_contact(c,account,person))
            selected=TRIAL._candidate(c,account)
            self.assertEqual(selected["id"],person["id"])
            self.assertTrue(selected["_personal_priority"])
            self.assertTrue(selected["_card_first"])
            blockers=TRIAL._hard_errors(
                c,account,selected,{"restrictions":[]})
            self.assertNotIn("company_domain_invalid",blockers)
            self.assertIn("official_email_mx_not_verified",blockers)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)
            job=c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual(job[0],"card_first_touch_pending")

    def test_already_imported_card_contact_provenance_recovers_without_duplicate(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""INSERT INTO contacts(
                id,customer_id,name,email,role,source,notes,
                email_status,is_do_not_send)
                VALUES('CON-PREEXIST',?,?,?,'President','',
                       '历史展会名片（仅内部线索，未独立核验）',
                       'unverified',1)""",
                      (self.customer_id,"Synthetic Korean Contact",
                       "synthetic.card@naver.com"))
            TRIAL.SV.log_change(
                c,"contacts","CON-PREEXIST","email",None,
                "synthetic.card@naver.com",actor="web",
                reason="历史展会名片联系人逐条导入，待公司/邮箱及岗位独立核验")
            TRIAL.SV.log_change(
                c,"contacts","CON-PREEXIST","is_do_not_send",0,1,
                actor="web",
                reason="历史展会名片联系人逐条导入，待公司/邮箱及岗位独立核验")
            c.commit()
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],0)
            contact=c.execute("""SELECT * FROM contacts
                WHERE customer_id=?""",(self.customer_id,)).fetchone()
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM contacts WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],1)
            self.assertTrue(contact["source"].startswith(TRIAL.CARD_SOURCE_PREFIX))
            self.assertEqual(contact["verify_result"],"待核验")
            self.assertEqual(contact["is_do_not_send"],0)
            self.assertIsNone(contact["email_mx"])
            selected=TRIAL._candidate(c,dict(c.execute(
                "SELECT * FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()))
            self.assertIsNotNone(selected)
            self.assertEqual(selected["id"],"CON-PREEXIST")
            self.assertTrue(selected["_card_first"])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_card_hold_audit_finds_wrongly_held_official_alias_without_card_note(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""INSERT INTO contacts(id,customer_id,email,source,verify_result,verify_note,is_do_not_send,notes)
                VALUES('CON-ALIAS',?,'alias@synthetic-film-polymer.com','Agent官网研究:https://synthetic-film-polymer.com/',
                '待核验',?,1,'official website contact')""",(self.customer_id,TRIAL.CONTACT.PENDING_VERIFY_NOTE))
            TRIAL.SV.log_change(c,'contacts','CON-ALIAS','is_do_not_send',0,1,
                actor='web',reason=TRIAL.CARD_IMPORT_API_READBACK_AUDIT)
            self.assertEqual(TRIAL.repair_card_import_holds(c)['eligible'][0]['id'],'CON-ALIAS')
            self.assertEqual(TRIAL.repair_card_import_holds(c,apply=True)['eligible'][0]['reason'],'official_pending')
            row=dict(c.execute("SELECT * FROM contacts WHERE id='CON-ALIAS'").fetchone())
            self.assertEqual(row['is_do_not_send'],0)
            self.assertEqual(row['verify_note'],TRIAL.CONTACT.PENDING_VERIFY_NOTE)
            self.assertIsNone(TRIAL._original_claim(c,self.customer_id,row))
            self.assertFalse(TRIAL._contact_has_operator_restriction(c,row))
            TRIAL.SV.log_change(c,'contacts','CON-ALIAS','is_do_not_send',0,1,actor='web',reason='actual opt-out')
            c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-ALIAS'")
            self.assertEqual(TRIAL.repair_card_import_holds(c,apply=True)['eligible'],[])
            self.assertEqual(c.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-ALIAS'").fetchone()[0],1)

    def test_ledger_original_provenance_requires_exact_audit_and_identity(self):
        with self.db() as c:
            source=TRIAL.LEDGER_CARD_PREFIX+'synthetic-original'
            c.execute("""INSERT INTO contacts(id,customer_id,name,email,source,verify_result,verify_note)
                VALUES('CON-LEDGER',?,'Original Person','original@synthetic-film-polymer.com',?,'待核验',?)""",
                (self.customer_id,source,TRIAL.CARD_PENDING_NOTE))
            ct=dict(c.execute("SELECT * FROM contacts WHERE id='CON-LEDGER'").fetchone())
            self.assertIsNone(TRIAL._original_claim(c,self.customer_id,ct))
            proof=dict(customer_id=self.customer_id,contact_id=ct['id'],name=ct['name'],email=ct['email'],source_key='synthetic-original',identity_resolved=True)
            TRIAL.SV.log_change(c,'contacts',ct['id'],'source',None,source,actor=TRIAL.LEDGER_CARD_ACTOR,
                reason=TRIAL.LEDGER_CARD_REASON,evidence=proof)
            self.assertTrue(TRIAL._original_claim(c,self.customer_id,ct))
            self.assertTrue(TRIAL._card_contact(c,{'id':self.customer_id},ct))
            self.assertIsNone(TRIAL._original_claim(c,self.customer_id,{**ct,'email':'changed@example.test'}))
            self.assertIsNone(TRIAL._original_claim(c,self.customer_id,{**ct,'name':'Different Person'}))
            TRIAL.SV.log_change(c,'contacts',ct['id'],'source','old',source,actor=TRIAL.LEDGER_CARD_ACTOR,
                reason=TRIAL.LEDGER_CARD_REASON,evidence={**proof,'identity_resolved':False})
            self.assertIsNone(TRIAL._original_claim(c,self.customer_id,ct))

    def test_full_card_hold_repair_includes_phone_only_and_preserves_real_hold(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            for key,name,email in (("CON-A","Synthetic Korean Contact","synthetic.card@naver.com"),
                                    ("CON-B","Phone Only",None),("CON-C","Do Not Contact","do-not@example.test")):
                c.execute("""INSERT INTO contacts(id,customer_id,name,email,email_status,is_do_not_send,notes)
                    VALUES(?,?,?,?,'unverified',1,'历史展会名片（仅内部线索，未独立核验）')""",
                    (key,self.customer_id,name,email))
                TRIAL.SV.log_change(c,"contacts",key,"email",None,email,actor="web",reason=TRIAL.CARD_IMPORT_AUDIT)
                TRIAL.SV.log_change(c,"contacts",key,"is_do_not_send",0,1,actor="web",reason=TRIAL.CARD_IMPORT_API_READBACK_AUDIT)
            TRIAL.SV.log_change(c,"contacts","CON-C","is_do_not_send",0,1,actor="web",reason="recipient opted out")
            before=TRIAL.repair_card_import_holds(c)
            self.assertEqual({x["id"] for x in before["eligible"]},{"CON-A","CON-B"})
            self.assertEqual(c.execute("SELECT count(*) FROM contacts WHERE is_do_not_send=1").fetchone()[0],3)
            result=TRIAL.repair_card_import_holds(c,apply=True)
            self.assertEqual(len(result["eligible"]),2)
            self.assertEqual(c.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-C'").fetchone()[0],1)
            a=dict(c.execute("SELECT * FROM contacts WHERE id='CON-A'").fetchone())
            self.assertEqual(a["verify_result"],"待核验")
            self.assertTrue(a["source"].startswith(TRIAL.CARD_SOURCE_PREFIX))
            self.assertIsNone(a["email_mx"])
            self.assertIsNone(a["verified_at"])
            b=dict(c.execute("SELECT * FROM contacts WHERE id='CON-B'").fetchone())
            self.assertEqual(b["is_do_not_send"],0)
            self.assertIsNone(b["email"])
            self.assertEqual(TRIAL.repair_card_import_holds(c,apply=True)["eligible"],[])
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_card_create_api_defaults_to_pending_and_rejects_old_technical_patch(self):
        self.prepare_card_without_domain()
        import router_write as RW
        with patch.object(RW,"get_conn",lambda:self.db()):
            out=RW.create_contact(self.customer_id,RW.ContactIn(name="Synthetic Korean Contact",
                email="synthetic.card@naver.com",notes="历史展会名片（仅内部线索，未独立核验）",
                is_do_not_send=1,reason=TRIAL.CARD_IMPORT_AUDIT))
            with self.db() as c:
                row=dict(c.execute("SELECT * FROM contacts WHERE id=?",(out["id"],)).fetchone())
                self.assertEqual(row["is_do_not_send"],0)
                self.assertEqual(row["verify_result"],"待核验")
                self.assertTrue(row["source"].startswith(TRIAL.CARD_SOURCE_PREFIX))
            with self.assertRaises(HTTPException) as exc:
                RW.patch_contact(out["id"],RW.ContactIn(is_do_not_send=1,reason=TRIAL.CARD_IMPORT_API_READBACK_AUDIT))
            self.assertEqual(exc.exception.status_code,409)
            RW.patch_contact(out["id"],RW.ContactIn(is_do_not_send=1,reason="explicit opt-out"))
            with self.db() as c:
                self.assertEqual(c.execute("SELECT is_do_not_send FROM contacts WHERE id=?",(out["id"],)).fetchone()[0],1)

    def test_original_archived_contact_after_owner_dnc_cleanup_beats_unknown_official_alias(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("UPDATE customers SET domain='synthetic-film-polymer.com',status='待开发',excluded=0,exclude_reason=NULL WHERE id=?",(self.customer_id,))
            c.execute("""INSERT INTO contacts(id,customer_id,name,role,email,notes,email_status,is_do_not_send)
                VALUES('CON-RAW',?,'Synthetic Korean Contact','President','synthetic.card@naver.com','Original card fixture','unverified',0)""",(self.customer_id,))
            for field,val in (('name','Synthetic Korean Contact'),('email','synthetic.card@naver.com'),('is_do_not_send','1')):
                TRIAL.SV.log_change(c,'contacts','CON-RAW',field,None,val,actor='web',reason=TRIAL.CARD_IMPORT_AUDIT)
            TRIAL.SV.log_change(c,'contacts','CON-RAW','is_do_not_send','0','1',actor='web',reason=TRIAL.CARD_IMPORT_ARCHIVE_READBACK_AUDIT)
            TRIAL.SV.log_change(c,'contacts','CON-RAW','is_do_not_send','1','0',actor=TRIAL.SOURCE_CLEAR_ACTOR,reason=TRIAL.SOURCE_CLEAR_REASON)
            c.execute("""INSERT INTO contacts(id,customer_id,email,source,verify_result,email_mx,verified_at,is_do_not_send)
                VALUES('CON-ALIAS',?,'brand@synthetic-film-polymer.com','Agent官网研究:https://synthetic-film-polymer.com/','通过',1,?,0)""",(self.customer_id,db.now_str()))
            c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,status,approval_status,created_at,updated_at)
                VALUES('EML-ALIAS',?,'CON-ALIAS','brand@synthetic-film-polymer.com','awaiting_approval','awaiting_approval',?,?)""",(self.customer_id,db.now_str(),db.now_str()))
            c.execute("UPDATE crm_intake_trial_jobs SET stage='awaiting_approval',outbox_id='EML-ALIAS',contact_id='CON-ALIAS' WHERE customer_id=?",(self.customer_id,))
            self.assertEqual(TRIAL.reconcile_card_person_for_existing_sales_review(c)['normalized'],1)
            account=dict(c.execute("SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            person=TRIAL._candidate(c,account)
            self.assertEqual(person['id'],'CON-RAW')
            self.assertTrue(person['_original_first'])
            self.assertEqual(person['verify_result'],'待核验')
            self.assertIsNone(person['email_mx'])
            self.assertIsNotNone(TRIAL._old_general_review_still_untouched(c,self.customer_id,'EML-ALIAS'))
            with patch.object(TRIAL.FIRST,"_facts",return_value=({},{"restrictions":[]})),patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]):
                self.assertEqual(TRIAL.reconcile_named_priority_existing_reviews(c)['requeued'],1)
            old=c.execute("SELECT * FROM email_outbox WHERE id='EML-ALIAS'").fetchone()
            self.assertEqual(old['status'],'awaiting_approval')
            self.assertTrue(old['review_held_at'])
            import lanjing_held_review_policy as HELD
            import lanjing_generic_recipient_review as GENERIC
            self.assertTrue(HELD.recipient_replacement_active(c,'EML-ALIAS'))
            self.assertFalse(HELD.manual_resume_allowed(c,'EML-ALIAS'))
            self.assertFalse(GENERIC._eligible_cold_review(c,dict(old)))
            self.assertTrue(TRIAL._retry_original_review(c,self.customer_id,'EML-ALIAS','mx_temporary','CON-RAW'))
            self.assertEqual(c.execute("SELECT review_held_at FROM email_outbox WHERE id='EML-ALIAS'").fetchone()[0],old['review_held_at'])
            self.assertTrue(TRIAL._restore_general_review(c,self.customer_id,'EML-ALIAS','provider_receipt_unsettled'))
            self.assertFalse(HELD.manual_resume_allowed(c,'EML-ALIAS'))
            self.assertFalse(GENERIC._eligible_cold_review(c,dict(old)))
            c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-RAW'")
            TRIAL.SV.log_change(c,'contacts','CON-RAW','is_do_not_send','0','1',actor='web',reason='real opt out')
            self.assertEqual(TRIAL._candidate(c,account)['id'],'CON-ALIAS')

    def test_explicit_owner_document_hint_prioritized_not_unrelated_external_hint(self):
        self.prepare_research()
        with self.db() as c:
            memo="""- 候选联系人：P2；来源：unverified；姓名：Original Person；岗位：Technical Director；邮箱：original@synthetic-film-polymer.com；说明：用户提供原始资料
- 候选联系人：P0；来源：third_party；姓名：Random Person；岗位：Buyer；邮箱：random@synthetic-film-polymer.com；说明：public web research"""
            c.execute("UPDATE crm_customer_intake SET notes=? WHERE customer_id=?",(memo,self.customer_id))
            self.assertEqual(TRIAL.normalize_original_contacts(c,self.customer_id),1)
            account=dict(c.execute("SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            picked=TRIAL._candidate(c,account)
            self.assertEqual(picked['email'],'original@synthetic-film-polymer.com')
            self.assertTrue(picked['_original_first'])
            self.assertFalse(picked['_card_first'])
            self.assertEqual(TRIAL.normalize_original_contacts(c,self.customer_id),0)
            self.assertEqual(c.execute("SELECT count(*) FROM contacts WHERE email='random@synthetic-film-polymer.com'").fetchone()[0],0)
            c.execute("UPDATE contacts SET verify_result='无MX' WHERE id=?",(picked['id'],))
            self.assertEqual(TRIAL._candidate(c,account)['email'],'info@synthetic-film-polymer.com')

    def test_import_audit_is_not_a_human_hold_and_old_category_wait_resumes(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""UPDATE crm_customer_intake
                         SET notes=notes || '\nEXHIBITION-ARCHIVE-ID:synthetic-v2'
                         WHERE customer_id=?""",(self.customer_id,))
            c.execute("""INSERT INTO contacts(
                id,customer_id,name,email,source,notes,email_status,
                verify_result,is_do_not_send)
                VALUES('CON-ARCHIVE',?,?,?,'',
                       '历史展会名片（仅内部线索，未独立核验）',
                       'unverified','待核验',1)""",
                (self.customer_id,"Synthetic Korean Contact",
                 "synthetic.card@naver.com"))
            for field in ("name","email","is_do_not_send"):
                TRIAL.SV.log_change(
                    c,"contacts","CON-ARCHIVE",field,None,
                    {"name":"Synthetic Korean Contact","email":"synthetic.card@naver.com","is_do_not_send":"1"}[field],
                    actor="web",reason=TRIAL.CARD_IMPORT_AUDIT)
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            c.execute("""UPDATE crm_intake_trial_jobs
                       SET stage='category_evidence_waiting',
                           last_error='insufficient_verified_business_category'
                       WHERE customer_id=?""",(self.customer_id,))
            restored=TRIAL.reconcile_card_review_policy_v2(c)
            self.assertEqual(restored["customer_ids"],[self.customer_id])
            self.assertEqual(TRIAL.reconcile_card_review_policy_v2(c)["requeued"],0)
            selected=TRIAL._candidate(c,dict(c.execute(
                "SELECT * FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()))
            self.assertEqual(selected["id"],"CON-ARCHIVE")
            self.assertTrue(selected["_card_first"])
            c.commit()
        # MX, historical bans and drafting are still checked on the ordinary
        # run, but an old failed website no longer blocks the card itself.
        with self.db() as c:
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"card_first_touch_pending")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

        # The imported 'web' audit must also survive the atomic MX update,
        # which re-checks operator restrictions separately from _candidate.
        def fake_draft(conn,customer,contact,task_id,contact_id,relationship,
                       proposal,**kwargs):
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,task_id,contact_id,to_addr,subject,
                     status,approval_status,content_hash,created_at,updated_at)
                   VALUES('EML-IMPORTED',?,?,?,?,?,'awaiting_approval',
                          'awaiting_approval','test-hash',?,?)""",
                (self.customer_id,task_id,contact_id,contact["email"],
                 proposal["subject"],db.now_str(),db.now_str()))
            return {"created":True,"outbox_id":"EML-IMPORTED"}
        with patch.object(TRIAL.AIP,"provider_status",return_value={
                 "callable":True,"mode":"codex","effective_model":"test"}),\
             patch.object(TRIAL.FIRST,"_facts",
                          return_value=({},{"restrictions":[]})),\
             patch.object(TRIAL.REFERRAL,"provider_history_pack",
                          return_value={"explicit_customer_referral":{"known":False}}),\
             patch.object(TRIAL.AWS,"_create_email_draft",
                          side_effect=fake_draft),\
             patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"outbound_closing_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"mandatory_ai_source_errors",
                          return_value=[]),\
             patch.object(TRIAL.EOS,"compute_content_hash",
                          return_value="test-hash"):
            result=TRIAL.run_once(
                check_fn=lambda email,check_mx: {
                    "result":"通过","mx_status":"ok"},
                copy_fn=lambda conn,c,contact,**kw: (
                    "Polymer additive supply options",
                    "Hello, I can introduce the Lanjing additive portfolio. "
                    "Would discussing supplies be relevant to your team?",
                    "ai_provider"))
        self.assertEqual(result.get("action"),"draft_waiting_approval",result)
        with self.db() as c:
            message=c.execute(
                "SELECT status,approval_status,sent_at FROM email_outbox "
                "WHERE id='EML-IMPORTED'").fetchone()
            self.assertEqual(message["status"],"awaiting_approval")
            self.assertEqual(message["approval_status"],"awaiting_approval")
            self.assertIsNone(message["sent_at"])

    def test_card_importer_followup_dnc_audit_is_only_a_technical_hold(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""INSERT INTO contacts(
                id,customer_id,name,email,source,notes,email_status,
                is_do_not_send)
                VALUES('CON-EXTRA',?,?,?,'',
                       '历史展会名片（仅内部线索，未独立核验）',
                       'unverified',1)""",
                (self.customer_id,"Synthetic Korean Contact",
                 "synthetic.card@naver.com"))
            TRIAL.SV.log_change(c,"contacts","CON-EXTRA",
                                "is_do_not_send",0,1,actor="web",
                                reason=TRIAL.CARD_IMPORT_HOLD_AUDIT)
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            account=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                   (self.customer_id,)).fetchone())
            person=TRIAL._candidate(c,account)
            self.assertEqual(person["id"],"CON-EXTRA")
            self.assertEqual(person["is_do_not_send"],0)
            self.assertTrue(person["_card_first"])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox"
                                       ).fetchone()[0],0)

    def test_current_card_importer_hold_reopens_deferred_contact_without_approving(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""INSERT INTO contacts(
                id,customer_id,name,email,source,notes,email_status,
                is_do_not_send)
                VALUES('CON-NEW-CARD',?,?,?,'',
                       '历史展会名片（仅内部线索，未独立核验）',
                       'unverified',1)""",
                (self.customer_id,"Synthetic Korean Contact",
                 "synthetic.card@naver.com"))
            for field in ("name","email"):
                TRIAL.SV.log_change(
                    c,"contacts","CON-NEW-CARD",field,None,"imported",
                    actor="web",reason=TRIAL.CARD_IMPORT_AUDIT)
            TRIAL.SV.log_change(
                c,"contacts","CON-NEW-CARD","is_do_not_send",0,1,
                actor="web",reason=TRIAL.CARD_IMPORT_FOLLOWUP_HOLD_AUDIT)
            c.execute("""UPDATE crm_intake_trial_jobs
                         SET stage='auto_deferred_no_contact',
                             last_error='official_contact_missing_or_suppressed'
                         WHERE customer_id=?""",(self.customer_id,))
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],0)
            contact=dict(c.execute(
                "SELECT * FROM contacts WHERE id='CON-NEW-CARD'").fetchone())
            self.assertEqual(contact["is_do_not_send"],0)
            self.assertEqual(contact["verify_result"],"待核验")
            self.assertIsNone(contact["email_mx"])
            self.assertTrue(contact["source"].startswith(TRIAL.CARD_SOURCE_PREFIX))
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"card_first_touch_pending")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            # An actual subsequent human no-contact decision is not an
            # importer hold and must always override the recovery.
            c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-NEW-CARD'")
            TRIAL.SV.log_change(
                c,"contacts","CON-NEW-CARD","is_do_not_send",0,1,
                actor="web",reason="联系人明确拒绝再次联系")
            account=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)
            ).fetchone())
            self.assertIsNone(TRIAL._candidate(c,account))

    def test_current_exhibition_import_hold_precedes_verified_product_sales(self):
        """Current batch import hold must not let product SALES take the draft."""
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("UPDATE customers SET domain=? WHERE id=?",
                      ("synthetic-film-polymer.com",self.customer_id))
            c.execute("""INSERT INTO contacts(id,customer_id,name,role,email,
                   source,notes,email_status,is_do_not_send)
                 VALUES('CON-CARD-UNVERIFIED',?,'Synthetic Korean Contact',
                 'Technical Services Specialist','synthetic.card@naver.com',
                 NULL,'历史展会名片（仅内部线索，未独立核验）',
                 'unverified',1)""",(self.customer_id,))
            TRIAL.SV.log_change(c,"contacts","CON-CARD-UNVERIFIED",
                 "is_do_not_send",0,1,actor="web",
                 reason=TRIAL.CARD_IMPORT_CURRENT_HOLD_AUDIT)
            c.execute("""INSERT INTO contacts(id,customer_id,email,role,
                   email_type,source,notes,verify_result,email_mx,
                   verified_at,is_do_not_send)
                 VALUES('CON-SALES-DESK',?,
                   'poinquiry@synthetic-film-polymer.com','Sales','general',
                   'Agent官网研究:https://synthetic-film-polymer.com/contact',
                   'Product Sales Inquiries','通过',1,
                   '2035-11-23 08:00:00',0)""",(self.customer_id,))
            c.commit()
            before=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                  (self.customer_id,)).fetchone())
            self.assertIsNone(TRIAL._candidate(c,before),
                              "No automatic sales-desk cold referral even with MX")
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            after=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                  (self.customer_id,)).fetchone())
            preferred=TRIAL._candidate(c,after)
            self.assertEqual(preferred["id"],"CON-CARD-UNVERIFIED")
            self.assertTrue(preferred["_card_first"])
            self.assertIsNone(preferred["email_mx"])
            self.assertEqual(preferred["verify_result"],"待核验")
            self.assertEqual(preferred["is_do_not_send"],0)
            self.assertEqual(TRIAL._contact_commercial_route_rank(
                dict(c.execute("SELECT * FROM contacts WHERE id='CON-SALES-DESK'")
                     .fetchone())),4)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_current_exhibition_import_cannot_ignore_actual_operator_dnc(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""INSERT INTO contacts(id,customer_id,name,email,
                   source,notes,email_status,is_do_not_send)
                 VALUES('CON-CARD-SAFE',?,'Synthetic Korean Contact',
                 'synthetic.card@naver.com',NULL,
                 '历史展会名片（仅内部线索，未独立核验）',
                 'unverified',1)""",(self.customer_id,))
            TRIAL.SV.log_change(c,"contacts","CON-CARD-SAFE",
                 "is_do_not_send",0,1,actor="web",
                 reason=TRIAL.CARD_IMPORT_CURRENT_HOLD_AUDIT)
            # A later human edits the previously held record. The human
            # decision is a new, genuinely changed field with its own audit.
            c.execute("UPDATE contacts SET is_do_not_send=0 WHERE id='CON-CARD-SAFE'")
            c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-CARD-SAFE'")
            TRIAL.SV.log_change(c,"contacts","CON-CARD-SAFE",
                 "is_do_not_send",0,1,actor="web",
                 reason="客户明确拒绝再联络")
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],0)
            self.assertTrue(c.execute(
                "SELECT is_do_not_send FROM contacts WHERE id='CON-CARD-SAFE'"
            ).fetchone()[0])

    def test_company_notes_and_official_company_mailbox_can_resume_review(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""UPDATE crm_customer_intake SET
                notes=notes || '\nEXHIBITION-ARCHIVE-ID:synthetic-note'
                      || '\n公司备注：生产塑料母粒'
                      || '\n历史感兴趣产品：AO/UV'
                WHERE customer_id=?""",(self.customer_id,))
            c.execute("""UPDATE customers SET
                domain='synthetic-film-polymer.com',country=NULL
                WHERE id=?""",(self.customer_id,))
            c.execute("""INSERT INTO contacts(
                id,customer_id,email,source,verify_result,verify_note,
                is_do_not_send)
                VALUES('CON-OFFICIAL',?,
                       'info@synthetic-film-polymer.com',
                       'Agent官网研究:https://synthetic-film-polymer.com/contact',
                       '待核验',?,0)""",
                (self.customer_id,TRIAL.CONTACT.PENDING_VERIFY_NOTE))
            c.execute("""UPDATE crm_intake_trial_jobs
                SET stage='category_evidence_waiting',
                    last_error='insufficient_verified_business_category'
                WHERE customer_id=?""",(self.customer_id,))
            account=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                   (self.customer_id,)).fetchone())
            contact=TRIAL._candidate(c,account)
            self.assertEqual(contact["id"],"CON-OFFICIAL")
            self.assertFalse(contact["_card_first"])
            self.assertTrue(TRIAL._card_company_note_route(c,account,contact))
            self.assertEqual(
                TRIAL.reconcile_card_review_policy_v2(c)["requeued"],1)
            blockers=TRIAL._hard_errors(
                c,account,contact,{"restrictions":[]})
            self.assertNotIn("country_missing",blockers)
            self.assertIn("official_email_mx_not_verified",blockers)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox"
                                       ).fetchone()[0],0)

    def test_card_import_then_real_human_email_change_blocks_candidate(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            TRIAL.reconcile_card_first_touch(c)
            person=c.execute("SELECT id FROM contacts WHERE customer_id=?",
                             (self.customer_id,)).fetchone()[0]
            TRIAL.SV.log_change(c,"contacts",person,"email",
                                "synthetic.card@naver.com",
                                "operator changed contact",
                                actor="web",reason="人工改动收件人，暂不发送")
            c.commit()
            self.assertIsNone(TRIAL._candidate(c,dict(c.execute(
                "SELECT * FROM customers WHERE id=?",
                (self.customer_id,)).fetchone())))

    def test_card_company_notes_are_selection_hints_without_buyer_claim(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""UPDATE crm_customer_intake
                         SET notes=notes || ?
                         WHERE customer_id=?""",
                      ("\nEXHIBITION-ARCHIVE-ID:synthetic-1\n"
                       "名片旁备注：PE母粒加工，客户电话 12345678901\n"
                       "历史感兴趣产品：AO/UV\n"
                       "公司备注：薄膜用料生产商\n"
                       "候选联系人：姓名：Hidden Person；邮箱：hidden@test.example\n",
                       self.customer_id))
            c.commit()
            hints=TRIAL.COPY._exhibition_card_business_hints(
                c,{"id":self.customer_id})
            self.assertEqual([h["kind"] for h in hints],
                             ["名片旁备注","历史感兴趣产品","公司备注"])
            self.assertTrue(all(h["current_purchase_confirmed"] is False
                                for h in hints))
            self.assertNotIn("hidden@test.example",str(hints))

    def test_real_manual_card_opt_out_is_never_cleared(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""INSERT INTO contacts(
                id,customer_id,name,email,source,notes,email_status,
                is_do_not_send)
                VALUES('CON-OPTOUT',?,?,?,'',
                       '历史展会名片，已由联系人明确拒绝联系',
                       'unverified',1)""",
                (self.customer_id,"Synthetic Korean Contact",
                 "synthetic.card@naver.com"))
            TRIAL.SV.log_change(c,"contacts","CON-OPTOUT","is_do_not_send",
                0,1,actor="web",reason="用户本人要求禁联")
            c.commit()
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],0)
            old=c.execute(
                "SELECT source,is_do_not_send FROM contacts WHERE id='CON-OPTOUT'"
            ).fetchone()
            self.assertEqual(tuple(old),("",1))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_card_prefixed_ao_offer_preapproval_false_block_requeues_once(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            c.execute(
                """UPDATE crm_customer_intake SET products_json=?
                   WHERE customer_id=? AND status='created_hold'""",
                (json.dumps(["Antioxidant AO-168"]),self.customer_id))
            contact=c.execute(
                "SELECT id FROM contacts WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            c.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                   verified_at=?,verify_note='card MX only; owner unverified'
                   WHERE id=?""",(db.now_str(),contact["id"]))
            c.execute(
                """UPDATE crm_intake_trial_jobs SET stage='needs_human',
                   last_error='draft_approval_gate:首封产品 AO-168 '
                             ||'未通过当前独立官方应用证据复核'
                   WHERE customer_id=?""",(self.customer_id,))
            c.commit()
            with patch("luoke_business_context.allowed_products",
                       return_value=[
                           {"code":"AO-168","category":"Antioxidants"}
                       ]),patch.object(
                           TRIAL.FIRST,"_facts",
                           return_value=({},{"restrictions":[]})):
                self.assertEqual(
                    TRIAL.reconcile_card_prefixed_seller_grade_gate_once(c),
                    [self.customer_id])
                self.assertEqual(
                    TRIAL.reconcile_card_prefixed_seller_grade_gate_once(c),[])
            job=c.execute(
                "SELECT stage,last_error FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(tuple(job),(
                "card_first_touch_pending",
                "card_prefixed_seller_offer_recheck"))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE "
                "field='card_prefixed_seller_offer_gate_recovery'"
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_card_prefixed_offer_recovery_requires_active_sellable_grade(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            TRIAL.reconcile_card_first_touch(c)
            c.execute(
                "UPDATE contacts SET verify_result='通过',email_mx=1,"
                "verified_at=? WHERE customer_id=?",
                (db.now_str(),self.customer_id))
            c.execute(
                "UPDATE crm_customer_intake SET products_json=? "
                "WHERE customer_id=?",
                (json.dumps(["Antioxidant AO-168"]),self.customer_id))
            c.execute(
                """UPDATE crm_intake_trial_jobs
                   SET stage='needs_human',
                       last_error='draft_approval_gate:首封产品 AO-168 '
                                  ||'未通过当前独立官方应用证据复核'
                   WHERE customer_id=?""",(self.customer_id,))
            c.commit()
            with patch("luoke_business_context.allowed_products",
                       return_value=[]),patch.object(
                           TRIAL.FIRST,"_facts",
                           return_value=({},{"restrictions":[]})):
                self.assertEqual(
                    TRIAL.reconcile_card_prefixed_seller_grade_gate_once(c),[])
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()[0],
                "needs_human")

    def test_card_ai_unverified_demand_rejected_once_no_hot_loop_and_one_recovery(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],1)
            contact=c.execute(
                "SELECT id FROM contacts WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            c.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                   verified_at=?,verify_note=?
                   WHERE id=?""",
                (db.now_str(),"card MX only; recipient unverified",contact["id"]))
            c.execute(
                """UPDATE crm_intake_trial_jobs SET
                   stage='needs_human',
                   last_error='copy_generation:provider_copy_rejected_cached:'
                              ||'identical_source_rejected_by_central_gate'
                   WHERE customer_id=?""",(self.customer_id,))
            EFFICIENCY.ensure_tables(c)
            c.execute(
                """INSERT INTO provider_copy_yield(
                   customer_id,task_name,evidence_hash,guard_version,
                   last_outcome,reason,rejected_count,attempt_count,last_attempt_at)
                   VALUES(?,'generate_initial_outreach_v1:central_copy_gate',
                   'synthetic-evidence-hash','retained-copy-guard-v2',
                   'provider_copy_rejected','asserted_unverified_customer_demand',
                   1,1,?)""",
                (self.customer_id,db.now_str()))
            c.commit()
            # A blocked copy cannot be reopened by card discovery itself.
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],0)
            with patch.object(TRIAL.FIRST,"_facts",
                              return_value=({},{"restrictions":[]})):
                self.assertEqual(
                    TRIAL.reconcile_card_only_false_demand_copy_once(c),
                    [self.customer_id])
                self.assertEqual(
                    TRIAL.reconcile_card_only_false_demand_copy_once(c),[])
            job=c.execute(
                "SELECT stage,attempts,last_error,outbox_id "
                "FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual(job["stage"],"card_first_touch_pending")
            self.assertEqual(job["last_error"],"card_only_copy_purpose_v2")
            self.assertIsNone(job["outbox_id"])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE "
                "field='card_only_copy_purpose_v2_recovery'"
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='sent'"
            ).fetchone()[0],0)

    def test_card_copy_recovery_never_overrides_real_dnc(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            TRIAL.reconcile_card_first_touch(c)
            row=c.execute("SELECT id FROM contacts WHERE customer_id=?",
                          (self.customer_id,)).fetchone()
            c.execute(
                "UPDATE contacts SET verify_result='通过',email_mx=1,"
                "verified_at=?,is_do_not_send=1,verify_note='human stop' "
                "WHERE id=?",(db.now_str(),row[0]))
            TRIAL.SV.log_change(
                c,"contacts",row[0],"is_do_not_send",0,1,
                reason="human opt-out",actor="web")
            c.execute(
                "UPDATE crm_intake_trial_jobs SET stage='needs_human',"
                "last_error='copy_generation:provider_copy_rejected_cached' "
                "WHERE customer_id=?",(self.customer_id,))
            EFFICIENCY.ensure_tables(c)
            c.execute(
                """INSERT INTO provider_copy_yield(
                   customer_id,task_name,evidence_hash,guard_version,
                   last_outcome,reason,rejected_count,attempt_count,last_attempt_at)
                   VALUES(?,'generate_initial_outreach_v1:central_copy_gate',
                   'synthetic','retained-copy-guard-v2','provider_copy_rejected',
                   'asserted_unverified_customer_demand',1,1,?)""",
                (self.customer_id,db.now_str()))
            c.commit()
            self.assertEqual(
                TRIAL.reconcile_card_only_false_demand_copy_once(c),[])
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"needs_human")

    def test_card_claim_without_named_explicit_mailbox_never_promoted(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""UPDATE crm_customer_intake SET notes=
                     '用户上传名片；老板姓名 Synthetic Kim，邮箱未提供'
                     WHERE customer_id=?""",(self.customer_id,))
            c.commit()
            self.assertEqual(TRIAL.reconcile_card_first_touch(c)["requeued"],0)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM contacts WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],0)

    def test_card_only_intake_antioxidant_prefix_is_an_offer_not_buyer_demand(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute(
                """UPDATE crm_customer_intake SET products_json=?
                   WHERE customer_id=? AND status='created_hold'""",
                (json.dumps(["Antioxidant AO-168",
                             "unknown shipment 2 containers"],
                            ensure_ascii=False),self.customer_id))
            c.commit()
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)
            ).fetchone())
            catalog={"AO-168":{"category":"Antioxidants"}}
            hints=TRIAL.COPY._intake_sellable_offer_hints(
                c,customer,catalog)
            self.assertEqual([x["code"] for x in hints],["AO-168"])
            self.assertEqual(hints[0]["buyer_purchase_confirmed"],False)
            self.assertEqual(hints[0]["basis"],
                             "owner_intake_supplier_offer_hint_not_customer_purchase")

    def test_card_first_without_website_can_reach_review_after_independent_mx(self):
        self.prepare_card_without_domain()
        produced=[]
        def fake_draft(conn,customer,contact,task_id,contact_id,relationship,
                       proposal,**kwargs):
            produced.append((dict(customer),dict(contact),dict(proposal)))
            conn.execute(
                """INSERT INTO email_outbox(
                    id,customer_id,task_id,contact_id,to_addr,
                    subject,status,approval_status,content_hash,
                    created_at,updated_at)
                   VALUES('EML-CARD',?,?,?,?,?,'awaiting_approval',
                          'awaiting_approval','test-hash',?,?)""",
                (self.customer_id,task_id,contact_id,contact["email"],
                 proposal["subject"],db.now_str(),db.now_str()))
            return {"created":True,"outbox_id":"EML-CARD"}
        with patch.object(TRIAL.AIP,"provider_status",return_value={
                 "callable":True,"mode":"codex","effective_model":"test"}),\
             patch.object(TRIAL.FIRST,"_facts",
                          return_value=({},{"restrictions":[]})),\
             patch.object(TRIAL.REFERRAL,"provider_history_pack",
                          return_value={"explicit_customer_referral":{"known":False}}),\
             patch.object(TRIAL.AWS,"_create_email_draft",side_effect=fake_draft),\
             patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"outbound_closing_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"mandatory_ai_source_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"compute_content_hash",
                          return_value="test-hash"):
            result=TRIAL.run_once(
                check_fn=lambda email,check_mx:{
                    "result":"通过","mx_status":"ok"},
                copy_fn=lambda conn,c,contact,**kw:(
                    "AO-168 supply introduction",
                    "Hello Synthetic Korean Contact, We specialize in "
                    "sourcing and supplying polymer additives from China. "
                    "Would a technical discussion of AO-168 be useful?",
                    "ai_provider"))
        self.assertEqual(result.get("action"),"draft_waiting_approval",result)
        self.assertEqual(result.get("outbox_id"),"EML-CARD")
        self.assertEqual(len(produced),1)
        self.assertIsNone(produced[0][0]["domain"])
        self.assertTrue(produced[0][2]["metadata"]["card_only_first_touch"])
        self.assertTrue(produced[0][2]["metadata"]["card_personal_mailbox_owner_unverified"])
        self.assertEqual(produced[0][1]["email"],"synthetic.card@naver.com")
        with self.db() as c:
            m=c.execute(
                "SELECT status,approval_status,sent_at,smtp_message_id "
                "FROM email_outbox WHERE id='EML-CARD'").fetchone()
            self.assertEqual(m["status"],"awaiting_approval")
            self.assertEqual(m["approval_status"],"awaiting_approval")
            self.assertIsNone(m["sent_at"])
            self.assertIsNone(m["smtp_message_id"])
            contact=c.execute(
                "SELECT verify_result,email_mx,verify_note "
                "FROM contacts WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual(contact["verify_result"],"通过")
            self.assertEqual(contact["email_mx"],1)
            self.assertIn("本人归属",contact["verify_note"])
            cst=c.execute(
                "SELECT status,excluded,domain FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual((cst["status"],cst["excluded"]),("待开发",0))
            self.assertIsNone(cst["domain"])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='sent'"
            ).fetchone()[0],0)

    def test_card_contact_real_user_dnc_is_never_auto_reenabled(self):
        self.prepare_card_without_domain()
        with self.db() as c:
            TRIAL.reconcile_card_first_touch(c)
            person=c.execute(
                "SELECT id FROM contacts WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            c.execute(
                """UPDATE contacts SET is_do_not_send=1,
                   verify_note='explicit operator opt out'
                   WHERE id=?""",(person[0],))
            TRIAL.SV.log_change(
                c,"contacts",person[0],"is_do_not_send",0,1,
                reason="synthetic opt-out",actor="web")
            c.commit()
            account=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",
                (self.customer_id,)).fetchone())
            self.assertIsNone(TRIAL._candidate(c,account))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)

    def test_first_touch_prefers_same_domain_company_mailbox_over_career_and_vendor(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """INSERT INTO contacts(
                   id,customer_id,name,role,role_class,email,is_do_not_send,
                   source,verify_result,verify_note)
                   VALUES('CON-TEST-HR',?,'Minh Email','sales','销售',
                     'sales-admin@synthetic-film-polymer.com',0,
                     'Agent官网研究:https://synthetic-film-polymer.com/thong-bao-tuyen-dung-sales-admin/',
                     '待核验',?)""",
                (self.customer_id,TRIAL.CONTACT.PENDING_VERIFY_NOTE))
            c.execute(
                """INSERT INTO contacts(
                   id,customer_id,email,is_do_not_send,
                   source,verify_result,verify_note)
                   VALUES('CON-TEST-EXTERNAL',?,'sales@external-form.test',0,
                     'Agent官网研究:https://synthetic-film-polymer.com/contact/',
                     '待核验',?)""",
                (self.customer_id,TRIAL.CONTACT.PENDING_VERIFY_NOTE))
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            chosen=TRIAL._candidate(c,customer)
            self.assertEqual(chosen["email"],
                             "info@synthetic-film-polymer.com")
            c.execute(
                """UPDATE contacts SET verify_result='退信'
                   WHERE email='info@synthetic-film-polymer.com'""")
            # The company info is bounced. Sales and HR remain evidence, NOT
            # alternate cold outreach mailboxes, so keep researching.
            remaining=TRIAL._candidate(c,customer)
            self.assertIsNone(remaining)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_purchase_mailbox_precedes_info_even_on_official_cross_domain(self):
        """An official customer site can publish its procurement routing on a
        related domain; a generic info inbox must not take precedence.
        """
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                   verified_at='2026-11-12 09:00:00'
                   WHERE customer_id=? AND email='info@synthetic-film-polymer.com'""",
                (self.customer_id,))
            c.execute(
                """INSERT INTO contacts(id,customer_id,email,role_class,
                   is_do_not_send,source,verify_result,email_mx,verified_at)
                   VALUES('CON-SYNTH-PURCHASE',?,'purchase@related-business.example',
                   '采购',0,'Agent官网研究:https://synthetic-film-polymer.com/contact',
                   '通过',1,'2026-11-12 09:00:00')""",(self.customer_id,))
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            chosen=TRIAL._candidate(c,customer)
            self.assertEqual(chosen["email"],"purchase@related-business.example")
            self.assertFalse(chosen["_personal_priority"])
            self.assertEqual(TRIAL._contact_commercial_route_rank(chosen),0)

    def test_grievance_mailboxes_never_become_sales_recipients(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """INSERT INTO contacts(id,customer_id,email,is_do_not_send,
                   source,verify_result,email_mx,verified_at)
                   VALUES('CON-SYNTH-GRIEVANCE',?,'grievancecell@synthetic-film-polymer.com',
                   0,'Agent官网研究:https://synthetic-film-polymer.com/contact',
                   '通过',1,'2026-11-12 09:00:00')""",
                (self.customer_id,))
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            self.assertEqual(TRIAL._candidate(c,customer)["email"],
                             "info@synthetic-film-polymer.com")
            c.execute("UPDATE contacts SET verify_result='退信' "
                      "WHERE email='info@synthetic-film-polymer.com'")
            self.assertIsNone(TRIAL._candidate(c,customer))

    def test_official_research_skips_grievance_contact_not_its_page_evidence(self):
        self.prepare_research()
        with self.db() as c:
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            out=RESEARCH.CONTACT.persist_candidates(
                c,customer,{"contacts":[{
                    "email":"grievancecell@synthetic-film-polymer.com",
                    "source_type":"company_contact_page",
                    "source_url":"https://synthetic-film-polymer.com/contact",
                    "is_gateway":True,
                    "verification_status":"unverified",
                }]},allow_official_referral=True)
            self.assertEqual(out["created"],[]) if isinstance(out["created"],list) else self.assertEqual(out["created"],0)
            self.assertIn("noncommercial_complaint_or_staff_channel",
                [x.get("reason") for x in out["skipped"]])
            self.assertEqual(c.execute(
                "SELECT count(*) FROM contacts WHERE email LIKE 'grievancecell@%'"
            ).fetchone()[0],0)

    def test_named_imported_business_card_out_ranks_verified_info_until_mx_checked(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """INSERT INTO contacts(
                     id,customer_id,name,email,source,verify_result,
                     verify_note,is_do_not_send)
                   VALUES('CON-NAMED',?,'Synthetic Contact',
                     'named@synthetic-film-polymer.com',
                     'External Agent API:third_party','待核验',
                     'external_agent_unverified_needs_research',0)""",
                (self.customer_id,))
            c.commit()
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                    (self.customer_id,)).fetchone())
            picked=TRIAL._candidate(c,customer)
            self.assertEqual(picked["id"],"CON-NAMED")
            self.assertTrue(picked["_personal_priority"])
        # A definitively invalid named mailbox can no longer keep generic
        # outreach indefinitely waiting. Do NOT send the fallback.
        result=TRIAL.run_once(
            check_fn=lambda email,check_mx:{
                "mx_status":"none","result":"无MX"})
        self.assertEqual(result["reason"],"email_invalid_try_next")
        with self.db() as c:
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                    (self.customer_id,)).fetchone())
            self.assertEqual(TRIAL._candidate(c,customer)["email"],
                             "info@synthetic-film-polymer.com")
            self.assertEqual(c.execute(
                "SELECT verify_result FROM contacts WHERE id='CON-NAMED'"
            ).fetchone()[0],"无MX")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)

    def test_named_priority_preserves_unsent_general_draft_until_personal_rewrite(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """UPDATE customers SET status='待开发',excluded=0,
                   exclude_reason=NULL WHERE id=?""",(self.customer_id,))
            c.execute(
                """INSERT INTO contacts(id,customer_id,name,email,source,
                   verify_result,email_mx,verified_at,is_do_not_send,verify_note)
                   VALUES('CON-NAMED',?,'Synthetic Contact',
                   'named@synthetic-film-polymer.com',
                   'External Agent API:third_party','通过',1,?,0,
                   '具名导入来源+公司域名+独立MX通过；未确认任职')""",
                (self.customer_id,db.now_str()))
            c.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,contact_id,to_addr,status,approval_status,
                   created_at,updated_at)
                   SELECT 'EML-GENERAL',?,id,'info@synthetic-film-polymer.com',
                          'awaiting_approval','awaiting_approval',?,?
                   FROM contacts WHERE customer_id=? AND
                        email='info@synthetic-film-polymer.com'""",
                (self.customer_id,db.now_str(),db.now_str(),self.customer_id))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                     customer_id,stage,contact_id,outbox_id,next_attempt_at,updated_at)
                   VALUES(?,'awaiting_approval',
                     (SELECT id FROM contacts WHERE customer_id=?
                         AND email='info@synthetic-film-polymer.com'),
                     'EML-GENERAL',?,?)""",
                (self.customer_id,self.customer_id,db.now_str(),db.now_str()))
            c.commit()
            with patch.object(TRIAL.FIRST,"_facts",
                              return_value=({},{"restrictions":[]})),\
                 patch.object(TRIAL.FIRST,"_restriction_errors",
                              return_value=[]):
                result=TRIAL.reconcile_named_priority_existing_reviews(c)
            self.assertEqual(result["requeued"],1)
            self.assertEqual(
                TRIAL.reconcile_named_priority_existing_reviews(c)["requeued"],0)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"named_priority_redraft")
            # An unverified or uncompleted rewrite cannot erase the prior
            # original pending review or mark either message as sent.
            self.assertEqual(c.execute(
                "SELECT status FROM email_outbox WHERE id='EML-GENERAL'"
            ).fetchone()[0],"awaiting_approval")
            self.assertTrue(TRIAL._restore_general_review(
                c,self.customer_id,"EML-GENERAL","synthetic_provider_error"))
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"awaiting_approval")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='sent'"
            ).fetchone()[0],0)

    def test_held_product_sales_review_recovers_named_card_before_mx(self):
        """Old sales review stays pending; synthetic card begins MX validation."""
        self.prepare_card_without_domain()
        with self.db() as c:
            c.execute("""UPDATE customers SET status='待开发',excluded=0,
                    exclude_reason=NULL,domain='synthetic-film-polymer.com'
                    WHERE id=?""",(self.customer_id,))
            c.execute("""INSERT INTO contacts(id,customer_id,name,role,email,
                    notes,email_status,is_do_not_send)
                VALUES('CON-OLD-CARD',?,'Synthetic Korean Contact',
                    'Technical Services Specialist','synthetic.card@naver.com',
                    '历史展会名片（仅内部线索，未独立核验）',
                    'unverified',1)""",(self.customer_id,))
            TRIAL.SV.log_change(c,"contacts","CON-OLD-CARD",
                "is_do_not_send",0,1,actor="web",
                reason=TRIAL.CARD_IMPORT_CURRENT_HOLD_AUDIT)
            c.execute("""INSERT INTO contacts(id,customer_id,email,role,
                    email_type,source,verify_result,email_mx,verified_at,
                    is_do_not_send)
                VALUES('CON-OLD-SALES',?,'poinquiry@synthetic-film-polymer.com',
                    'Sales','general',
                    'Agent官网研究:https://synthetic-film-polymer.com/contact',
                    '通过',1,'2026-11-24 08:00:00',0)""",(self.customer_id,))
            c.execute("""INSERT INTO tasks(id,customer_id,action,due_date,
                    status,kind,task_type,processing_state)
                VALUES('TSK-OLD-SALES',?,'Synthetic review','2035-11-24',
                    'open','waiting','first_touch','awaiting_email_approval')""",
                (self.customer_id,))
            c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,
                    task_id,to_addr,status,approval_status,review_held_at,
                    created_at,updated_at)
                VALUES('EML-OLD-SALES',?,'CON-OLD-SALES','TSK-OLD-SALES',
                    'poinquiry@synthetic-film-polymer.com',
                    'awaiting_approval','awaiting_approval',
                    '2026-11-24 08:45:00',
                    '2026-11-24 08:07:00','2026-11-24 08:45:00')""",
                (self.customer_id,))
            TRIAL.SV.log_change(c,"email_outbox","EML-OLD-SALES",
                "review_held_at",None,"2026-11-24 08:45:00",
                actor="lanjing_generic_review_worker",
                reason="等待联系人复核")
            c.execute("""UPDATE crm_intake_trial_jobs
                SET stage='awaiting_approval',outbox_id='EML-OLD-SALES',
                    contact_id='CON-OLD-SALES'
                WHERE customer_id=?""",(self.customer_id,))
            c.commit()
            self.assertEqual(
                TRIAL.reconcile_card_person_for_existing_sales_review(c)["normalized"],1)
            person=dict(c.execute("SELECT * FROM contacts WHERE id='CON-OLD-CARD'"
                                  ).fetchone())
            self.assertTrue(person["source"].startswith(TRIAL.CARD_SOURCE_PREFIX))
            self.assertEqual(person["verify_result"],"待核验")
            self.assertIsNone(person["email_mx"])
            self.assertEqual(person["is_do_not_send"],0)
            self.assertEqual(
                TRIAL.reconcile_card_person_for_existing_sales_review(c)["normalized"],0)
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                    (self.customer_id,)).fetchone())
            self.assertEqual(TRIAL._candidate(c,customer)["id"],"CON-OLD-CARD")
            self.assertIsNotNone(TRIAL._old_general_review_still_untouched(
                c,self.customer_id,"EML-OLD-SALES"))
            with patch.object(TRIAL.FIRST,"_facts",
                              return_value=({},{"restrictions":[]})),\
                 patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]):
                changed=TRIAL.reconcile_named_priority_existing_reviews(c)
            self.assertEqual(changed["requeued"],1,changed)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"named_priority_redraft")
            self.assertEqual(c.execute(
                "SELECT status FROM email_outbox WHERE id='EML-OLD-SALES'"
                ).fetchone()[0],"awaiting_approval")
            # A later, REAL human opt-out can never be disguised as the
            # earlier importer technical hold, even when the picture matched.
            c.execute("""UPDATE contacts SET source=NULL,is_do_not_send=1,
                  verify_result=NULL,verify_note=NULL
                  WHERE id='CON-OLD-CARD'""")
            TRIAL.SV.log_change(c,"contacts","CON-OLD-CARD",
                 "is_do_not_send",0,1,actor="web",
                 reason="本人明确拒绝联系")
            c.execute("""UPDATE crm_intake_trial_jobs SET
                   stage='awaiting_approval' WHERE customer_id=?""",
                (self.customer_id,))
            self.assertEqual(TRIAL.reconcile_card_person_for_existing_sales_review(c)[
                "normalized"],0)
            self.assertEqual(c.execute(
                "SELECT is_do_not_send FROM contacts WHERE id='CON-OLD-CARD'"
                ).fetchone()[0],1)

    def test_named_person_rewrite_atomically_replaces_only_unapproved_general_review(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                "UPDATE customers SET status='待开发',excluded=0,exclude_reason=NULL "
                "WHERE id=?",(self.customer_id,))
            c.execute(
                """INSERT INTO contacts(id,customer_id,name,email,source,
                   verify_result,email_mx,verified_at,is_do_not_send,verify_note)
                   VALUES('CON-NAMED',?,'Synthetic Contact',
                   'named@synthetic-film-polymer.com',
                   'External Agent API:third_party','通过',1,?,0,
                   '导入线索+同域MX技术核验通过；采购身份待核验')""",
                (self.customer_id,db.now_str()))
            c.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,to_addr,status,approval_status,
                   created_at,updated_at)
                   VALUES('EML-GENERAL',?,'info@synthetic-film-polymer.com',
                   'awaiting_approval','awaiting_approval',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,outbox_id,next_attempt_at,updated_at)
                   VALUES(?,'awaiting_approval','EML-GENERAL',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        made=[]
        def dummy_draft(conn,customer,contact,task_id,contact_id,relationship,
                        proposal,**kwargs):
            made.append((contact["email"],proposal["metadata"]))
            conn.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,task_id,contact_id,to_addr,
                   status,approval_status,content_hash,created_at,updated_at)
                   VALUES('EML-PERSON',?,?,?,?,
                          'awaiting_approval','awaiting_approval','fake-hash',?,?)""",
                (self.customer_id,task_id,contact_id,contact["email"],
                 db.now_str(),db.now_str()))
            return {"created":True,"outbox_id":"EML-PERSON"}
        provider={"callable":True,"mode":"codex",
                  "effective_model":"synthetic"}
        with patch.object(TRIAL.FIRST,"_facts",
                          return_value=({},{"restrictions":[],"evidence":[],
                                            "company":{},"contacts":[]})),\
             patch.object(TRIAL,"_hard_errors",return_value=[]),\
             patch.object(TRIAL.AIP,"provider_status",return_value=provider),\
             patch.object(TRIAL.REFERRAL,"provider_history_pack",
                          return_value={"explicit_customer_referral":{"known":False}}),\
             patch.object(TRIAL.COPY,"_ai_first_touch_copy",
                          return_value=("Synthetic supplier introduction",
                                        "Dear Synthetic Contact, Best regards,",
                                        "ai_provider")) as copy,\
             patch.object(TRIAL.AWS,"_create_email_draft",side_effect=dummy_draft),\
             patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"outbound_closing_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"mandatory_ai_source_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"compute_content_hash",
                          return_value="fake-hash"):
            result=TRIAL.run_once()
        self.assertEqual(result["action"],"draft_waiting_approval",result)
        self.assertEqual(result["outbox_id"],"EML-PERSON")
        self.assertEqual(copy.call_count,1)
        self.assertEqual(made[0][0],"named@synthetic-film-polymer.com")
        self.assertTrue(made[0][1]["named_recipient_priority"])
        self.assertEqual(made[0][1]["replaces_unapproved_general_review"],
                         "EML-GENERAL")
        with self.db() as c:
            old=c.execute(
                "SELECT status,approval_status,sent_at FROM email_outbox "
                "WHERE id='EML-GENERAL'").fetchone()
            self.assertEqual(tuple(old),("cancelled","revoked",None))
            new=c.execute(
                "SELECT status,approval_status,to_addr,sent_at "
                "FROM email_outbox WHERE id='EML-PERSON'").fetchone()
            self.assertEqual(tuple(new),(
                "awaiting_approval","awaiting_approval",
                "named@synthetic-film-polymer.com",None))
            trial=c.execute(
                "SELECT stage,outbox_id FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(tuple(trial),("awaiting_approval","EML-PERSON"))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE "
                "field='named_person_first_priority_replaced'").fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox WHERE status='sent'"
            ).fetchone()[0],0)

    def test_referral_only_copy_rejection_recovers_once_without_erasing_general_draft(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                "UPDATE customers SET status='待开发',excluded=0,exclude_reason=NULL "
                "WHERE id=?",(self.customer_id,))
            c.execute(
                """INSERT INTO contacts(id,customer_id,name,email,source,
                   verify_result,email_mx,verified_at,is_do_not_send,verify_note)
                   VALUES('CON-NAMED',?,'Synthetic Person',
                    'named@synthetic-film-polymer.com',
                    'External Agent API:third_party','通过',1,?,0,
                    'same_company_mx_verified_employment_unconfirmed')""",
                (self.customer_id,db.now_str()))
            c.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,to_addr,status,approval_status,
                   created_at,updated_at)
                   VALUES('EML-GENERAL',?,'info@synthetic-film-polymer.com',
                          'awaiting_approval','awaiting_approval',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,last_error,outbox_id,
                   next_attempt_at,updated_at)
                   VALUES(?,'awaiting_approval',
                    'personal_priority_rewrite_not_ready:provider_copy_unavailable',
                    'EML-GENERAL',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            EFFICIENCY.ensure_tables(c)
            c.execute(
                """INSERT INTO provider_copy_yield(
                   customer_id,task_name,evidence_hash,guard_version,
                   last_outcome,reason,rejected_count,attempt_count,last_attempt_at)
                   VALUES(?,'generate_initial_outreach_v1:central_copy_gate',
                    'synthetic-old-digest','retained-copy-guard-v2',
                    'provider_copy_rejected',
                    'sales_or_gateway_missing_procurement_referral',1,1,?)""",
                (self.customer_id,db.now_str()))
            TRIAL.SV.log_change(
                c,"crm_intake_trial_jobs",self.customer_id,
                "named_person_first_priority_recovery",
                "EML-GENERAL","new_personal_review_pending",
                reason="synthetic original attempt",
                actor="lanjing_intake_trial_worker")
            c.commit()
            with patch.object(TRIAL.FIRST,"_facts",
                              return_value=({},{"restrictions":[]})),\
                 patch.object(TRIAL,"_hard_errors",return_value=[]):
                out=TRIAL.reconcile_named_referral_false_rejections(c)
                self.assertEqual(out["requeued"],1)
                self.assertEqual(
                    TRIAL.reconcile_named_referral_false_rejections(c)["requeued"],0)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"named_priority_redraft")
            self.assertEqual(c.execute(
                "SELECT status FROM email_outbox WHERE id='EML-GENERAL'"
            ).fetchone()[0],"awaiting_approval")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='sent'"
            ).fetchone()[0],0)
            # User editing the old review after recovery invalidates the
            # replacement without touching the human's draft.
            TRIAL.SV.log_change(
                c,"email_outbox","EML-GENERAL","body_text","old","human edit",
                reason="synthetic owner edit",actor="web")
            self.assertIsNone(TRIAL._old_general_review_still_untouched(
                c,self.customer_id,"EML-GENERAL"))

    def test_referral_recovery_does_not_unlock_unrelated_copy_rejection(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                "UPDATE customers SET status='待开发',excluded=0,exclude_reason=NULL "
                "WHERE id=?",(self.customer_id,))
            c.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,to_addr,status,approval_status,
                   created_at,updated_at)
                   VALUES('EML-GENERAL',?,'info@synthetic-film-polymer.com',
                   'awaiting_approval','awaiting_approval',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,last_error,outbox_id,next_attempt_at,updated_at)
                   VALUES(?,'awaiting_approval',
                    'personal_priority_rewrite_not_ready:provider_copy_unavailable',
                    'EML-GENERAL',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            EFFICIENCY.ensure_tables(c)
            c.execute(
                """INSERT INTO provider_copy_yield(
                   customer_id,task_name,evidence_hash,guard_version,
                   last_outcome,reason,rejected_count,attempt_count,last_attempt_at)
                   VALUES(?,'generate_initial_outreach_v1:central_copy_gate',
                   'synthetic','retained-copy-guard-v2','provider_copy_rejected',
                   'unsupported_grade_in_copy',1,1,?)""",
                (self.customer_id,db.now_str()))
            TRIAL.SV.log_change(
                c,"crm_intake_trial_jobs",self.customer_id,
                "named_person_first_priority_recovery","EML-GENERAL","pending",
                reason="synthetic original recovery",
                actor="lanjing_intake_trial_worker")
            c.commit()
            self.assertEqual(
                TRIAL.reconcile_named_referral_false_rejections(c)["requeued"],0)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs"
            ).fetchone()[0],"awaiting_approval")

    def test_approved_general_mail_never_automatically_replaced(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                "UPDATE customers SET status='待开发',excluded=0,exclude_reason=NULL "
                "WHERE id=?",(self.customer_id,))
            c.execute(
                """INSERT INTO contacts(id,customer_id,name,email,source,
                   verify_result,email_mx,verified_at,is_do_not_send)
                   VALUES('CON-NAMED',?,'Synthetic Contact',
                   'named@synthetic-film-polymer.com',
                   'External Agent API:third_party','通过',1,?,0)""",
                (self.customer_id,db.now_str()))
            c.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,to_addr,status,approval_status,
                   approved_at,created_at,updated_at)
                   VALUES('EML-GENERAL',?,'info@synthetic-film-polymer.com',
                   'approved','approved',?,?,?)""",
                (self.customer_id,db.now_str(),db.now_str(),db.now_str()))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,outbox_id,next_attempt_at,updated_at)
                   VALUES(?,'awaiting_approval','EML-GENERAL',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
            self.assertEqual(
                TRIAL.reconcile_named_priority_existing_reviews(c)["requeued"],0)
            self.assertEqual(c.execute(
                "SELECT status FROM email_outbox WHERE id='EML-GENERAL'"
            ).fetchone()[0],"approved")

    def test_legacy_missing_timezone_recovers_once_only_for_known_country(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("UPDATE customers SET tz=NULL WHERE id=?",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs
              (customer_id,stage,next_attempt_at,updated_at,last_error)
              VALUES(?,'needs_human',?,?,?)""",
              (self.customer_id,db.now_str(),db.now_str(),
               "canonical_draft_guard:缺少客户时区，无法安全排发送时间"))
            c.commit()
        # CRM's worker must re-enter its gates; this fake case intentionally
        # has no selectable recipient so no draft or real Provider is used.
        with patch.object(TRIAL,"_candidate",return_value=None):
            TRIAL.run_once()
        with self.db() as c:
            audit=c.execute("""SELECT new_value FROM change_log WHERE
                entity='crm_intake_trial_jobs' AND entity_id=?
                AND field='known_country_timezone_recovery'""",
                (self.customer_id,)).fetchall()
            self.assertEqual(len(audit),1)
            self.assertEqual(audit[0]["new_value"],"Europe/Istanbul")
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                       (self.customer_id,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        with patch.object(TRIAL,"_candidate",return_value=None):
            TRIAL.run_once()
        with self.db() as c:
            self.assertEqual(c.execute("""SELECT COUNT(*) FROM change_log WHERE
                entity='crm_intake_trial_jobs' AND entity_id=?
                AND field='known_country_timezone_recovery'""",
                (self.customer_id,)).fetchone()[0],1)

    def test_uganda_missing_timezone_recovers_without_manual_input(self):
        """Real-world country gap: a valid official Uganda lead is not a human task."""
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """UPDATE customers SET country='Uganda',tz=NULL
                   WHERE id=?""",(self.customer_id,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',3,?,
                     'canonical_draft_guard:缺少客户时区，无法安全排发送时间',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        self.assertEqual(TRIAL.SV.tz_for("Uganda"),"Africa/Kampala")
        self.assertEqual(TRIAL.SV.tz_for("乌干达"),"Africa/Kampala")
        from zoneinfo import ZoneInfo
        self.assertEqual(ZoneInfo("Africa/Kampala").key,"Africa/Kampala")
        # Requeue is automated; an unrelated unavailable contact still cannot
        # produce or approve a real customer email.
        with patch.object(TRIAL,"_candidate",return_value=None):
            TRIAL.run_once()
        with self.db() as c:
            rows=c.execute(
                """SELECT new_value FROM change_log
                   WHERE entity='crm_intake_trial_jobs' AND entity_id=?
                     AND field='known_country_timezone_recovery'""",
                (self.customer_id,)).fetchall()
            self.assertEqual([r[0] for r in rows],["Africa/Kampala"])
            job=c.execute(
                "SELECT attempts,outbox_id FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(job["attempts"],3)
            self.assertIsNone(job["outbox_id"])
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(self.customer_id,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_unknown_timezone_creates_unscheduled_approval_draft_without_send(self):
        """No zone available must never cancel a valid cold-mail review draft."""
        self.prepare_research()
        with self.db() as conn:
            conn.execute("""UPDATE customers
                            SET country='Unconfirmed Country 99',tz=NULL,
                                status='待开发',excluded=0,exclude_reason=NULL
                            WHERE id=?""",(self.customer_id,))
            customer=dict(conn.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            contact=dict(conn.execute(
                "SELECT * FROM contacts WHERE customer_id=?",(self.customer_id,)
            ).fetchone())
            conn.commit()
            draft={
                "subject":"Synthetic material additive supply",
                "body":"Hello, could you forward this to purchasing?\n\nBest regards,",
                "provider":{"mode":"codex","effective_model":"mock-synthetic"},
                "metadata":{"workflow":"synthetic","human_approval_required":True},
            }
            with patch.object(TRIAL.AWS.CLS,"automatic_outreach_guard",
                              return_value={"allowed":True}),\
                 patch.object(TRIAL.AWS.ABS,"check",
                              return_value={"allowed":True}),\
                 patch.object(TRIAL.AWS,"_approval_reserve_check",
                              return_value={"allowed":True}),\
                 patch("multi_sales_email_policy.native_employee_drafts_enabled",
                       return_value=False),\
                 patch("multi_sales_email_policy.freeze_new_draft",
                       return_value={}):
                result=TRIAL.AWS._create_email_draft(
                    conn,customer,contact,None,contact["id"],
                    "not_contacted",draft,
                    actor="synthetic_test")
            self.assertTrue(result["created"],result)
            row=dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",
                (result["outbox_id"],)).fetchone())
            self.assertTrue(row["send_at_beijing"])
            self.assertEqual(row["status"],"awaiting_approval")
            self.assertEqual(row["approval_status"],"awaiting_approval")
            meta=json.loads(row["ai_metadata_json"])
            self.assertFalse(meta.get("send_schedule_pending_timezone"))
            self.assertTrue(meta.get("schedule_fallback_default"))
            self.assertEqual(meta.get("local_timezone"),"Europe/Berlin")
            import email_local_hours_policy as HOURS
            self.assertEqual(HOURS.plan_errors(conn,row,"approve"),[])
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_outbox WHERE status='sent'"
            ).fetchone()[0],0)

    def test_timezone_rejection_autorecovers_even_unknown_country(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("UPDATE customers SET country='Unconfirmed Country 99',tz=NULL "
                      "WHERE id=?",(self.customer_id,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',3,?,
                    'canonical_draft_guard:缺少客户时区，无法安全排发送时间',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        with patch.object(TRIAL,"_candidate",return_value=None):
            TRIAL.run_once()
        with self.db() as c:
            log=c.execute(
                """SELECT new_value FROM change_log
                   WHERE entity='crm_intake_trial_jobs' AND entity_id=?
                     AND field='timezone_unscheduled_draft_recovery'""",
                (self.customer_id,)).fetchall()
            self.assertEqual([row[0] for row in log],
                             ["awaiting_local_send_schedule"])
            self.assertIsNone(c.execute(
                "SELECT outbox_id FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0])
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    @staticmethod
    def fake_mx(email,check_mx=True):
        assert check_mx and email=="info@synthetic-film-polymer.com"
        return {"result":"通过","mx_status":"ok"}

    def test_no_email_auto_research_then_deferred_not_manual(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("DELETE FROM contacts WHERE customer_id=?",(self.customer_id,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,updated_at,last_error)
                   VALUES(?,'needs_human',?,?,
                     'official_contact_missing_or_suppressed')""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        self.assertEqual(TRIAL.run_once()["action"],"idle")
        with self.db() as c:
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"contact_research_pending")
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='done',attempts=3 WHERE customer_id=?""",
                (self.customer_id,))
            c.commit()
        self.assertEqual(TRIAL.run_once()["action"],"idle")
        with self.db() as c:
            stage=c.execute(
                "SELECT stage,next_attempt_at FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual(stage["stage"],"auto_deferred_no_contact")
            next_due=dt.datetime.fromisoformat(stage["next_attempt_at"])
            hours=(next_due-TRIAL._time().replace(tzinfo=None)).total_seconds()/3600
            self.assertGreater(hours,23)
            self.assertLessEqual(hours,24)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()[0],1)
        TRIAL.run_once()
        with self.db() as c:
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='crm_intake_trial_jobs'
                     AND field='automated_contact_gap'"""
            ).fetchone()[0],2)

    def test_exhausted_domain_waits_for_new_evidence_not_owner(self):
        with self.db() as c:
            c.execute("UPDATE customers SET domain=NULL WHERE id=?",
                      (self.customer_id,))
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='evidence_exhausted',attempts=6,
                       last_error='official_company_domain_unverified'
                   WHERE customer_id=?""",(self.customer_id,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                    customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_domain',
                     'company_category_not_established',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
            changed=TRIAL.reconcile_missing_official_domain(c)
            self.assertEqual(changed["research_pending"],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],
                "evidence_insufficient_no_domain")
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='retry',
                       last_error='fresh_external_source_evidence'
                   WHERE customer_id=?""",(self.customer_id,))
            changed=TRIAL.reconcile_missing_official_domain(c)
            self.assertEqual(changed["research_pending"],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],
                "domain_research_pending")
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_exhausted_contact_refresh_exits_repeat_queue(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("DELETE FROM contacts WHERE customer_id=?",(self.customer_id,))
            j=c.execute("SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                        (self.customer_id,)).fetchone()
            c.execute("""UPDATE crm_intake_research_jobs SET attempts=6
                         WHERE customer_id=?""",(self.customer_id,))
            import services as SV
            for idx in range(2):
                SV.log_change(
                    c,"crm_intake_research_jobs",j["id"],
                    "periodic_official_contact_refresh",str(idx),str(idx+1),
                    reason="synthetic bounded period",actor="test")
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_contact',
                    'official_contact_missing_or_suppressed',?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
            stats=TRIAL.reconcile_autonomous_contact_gaps(c)
            self.assertEqual(stats["auto_deferred"],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],
                "evidence_insufficient_no_contact")
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='retry',
                       last_error='fresh_external_source_evidence'
                   WHERE customer_id=?""",(self.customer_id,))
            stats=TRIAL.reconcile_autonomous_contact_gaps(c)
            self.assertEqual(stats["research_pending"],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],
                "contact_research_pending")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_unverified_external_mailbox_does_not_block_separate_official_contact(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """INSERT INTO contacts(id,customer_id,email,source,verify_result,
                   verify_note,is_do_not_send)
                   VALUES('CON-UNTRUSTED-REF',?,'marketing@synthetic-film-polymer.com',
                   'External Agent API:third_party','待核验',
                   'external_agent_unverified_needs_research',1)""",
                (self.customer_id,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,last_error,updated_at)
                   VALUES(?,'auto_deferred_no_contact','2099-01-01 00:00:00',
                   'official_contact_missing_or_suppressed',?)""",
                (self.customer_id,db.now_str()))
            c.commit()
            recovered=TRIAL.reconcile_autonomous_contact_gaps(c)
            self.assertEqual(recovered["reopened"],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"pending")
            untrusted=c.execute(
                "SELECT is_do_not_send,verify_result FROM contacts WHERE id='CON-UNTRUSTED-REF'"
            ).fetchone()
            self.assertEqual(tuple(untrusted),(1,"待核验"))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_missing_official_domain_is_auto_managed_until_verified(self):
        with self.db() as c:
            c.execute("UPDATE customers SET domain=NULL WHERE id=?",(self.customer_id,))
            RESEARCH.enqueue(c)
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,last_error,next_attempt_at,updated_at)
                VALUES(?,'needs_human','company_category_not_established',
                       '2026-11-09 12:00:00',?)""",
                (self.customer_id,db.now_str()))
            c.commit()
            result=TRIAL.reconcile_missing_official_domain(c)
            self.assertEqual(result["research_pending"],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"domain_research_pending")
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='auto_deferred',
                    last_error='official_company_domain_unverified',
                    due_at='2026-11-23 12:00:00'
                WHERE customer_id=?""",(self.customer_id,))
            result=TRIAL.reconcile_missing_official_domain(c)
            self.assertEqual(result["deferred"],1)
            row=c.execute(
                "SELECT stage,next_attempt_at FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual(tuple(row),(
                "auto_deferred_no_domain","2026-11-23 12:00:00"))
            c.execute("""UPDATE customers SET domain='synthetic-film-polymer.com'
                         WHERE id=?""",(self.customer_id,))
            result=TRIAL.reconcile_missing_official_domain(c)
            self.assertEqual(result["reopened"],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"pending")
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_human_dnc_is_not_mislabeled_as_missing_email_auto_recovery(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """UPDATE contacts SET is_do_not_send=1,
                   verify_note='human DNC decision',verify_result='封禁'
                   WHERE customer_id=?""",(self.customer_id,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,updated_at,last_error)
                   VALUES(?,'needs_human',?,?,
                     'official_contact_missing_or_suppressed')""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        self.assertEqual(TRIAL.run_once()["action"],"idle")
        with self.db() as c:
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (self.customer_id,)).fetchone()[0],"needs_human")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_missing_contact_hold_reopens_after_official_candidate_not_before(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',0,?,
                          'official_contact_missing_or_suppressed',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        # Recovered contact goes through MX, then an intentionally failing
        # historical-suppression check. Never create a live or test draft.
        with patch.object(TRIAL.FIRST,"_facts",side_effect=RuntimeError("history unavailable")):
            result=TRIAL.run_once(check_fn=self.fake_mx)
        self.assertEqual(result["action"],"needs_human")
        with self.db() as c:
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='crm_intake_trial_jobs'
                     AND field='official_contact_source_recovery'"""
            ).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()[0],1)

    def test_soft_gates_allow_official_info_mx_but_do_not_bypass_hard_history_failure(self):
        self.prepare_research()
        with patch.object(TRIAL.FIRST,"_facts",side_effect=RuntimeError("history unavailable")):
            r=TRIAL.run_once(check_fn=self.fake_mx)
        self.assertEqual(r["action"],"needs_human")
        with self.db() as c:
            contact=c.execute("SELECT * FROM contacts WHERE customer_id=?",
                              (self.customer_id,)).fetchone()
            self.assertEqual(contact["verify_result"],"通过")
            self.assertEqual(contact["email_mx"],1)
            self.assertEqual(contact["is_do_not_send"],0)
            customer=c.execute("SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone()
            self.assertEqual(customer["excluded"],1)
            self.assertEqual(customer["status"],"待背调")
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT stage FROM crm_intake_trial_jobs").fetchone()[0],"needs_human")

    def test_duplicate_company_blocks_trial_before_model_or_email(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""INSERT INTO customers(id,name,domain,status,excluded)
                  VALUES('CUS-FAKE-DUP','Synthetic Film Polymer Duplicate',
                  'synthetic-film-polymer.com','待开发',0)""")
            c.commit()
        with patch.object(TRIAL.FIRST,"_facts",return_value=({},{"restrictions":[],"historical_only":{}})),\
             patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]):
            r=TRIAL.run_once(check_fn=self.fake_mx)
        self.assertEqual(r["action"],"needs_human")
        self.assertIn("duplicate_company",r["reason"])
        with self.db() as c:
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",(self.customer_id,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_already_due_trial_retry_is_not_shifted_forward_each_cycle(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("UPDATE crm_customer_intake SET created_at='2000-01-01 00:00:00' WHERE customer_id=?",(self.customer_id,))
            c.execute("DELETE FROM contacts WHERE customer_id=?",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                (customer_id,stage,attempts,next_attempt_at,updated_at)
                VALUES(?,'retry',1,'2000-01-02 00:00:00',?)""",(self.customer_id,db.now_str()))
            c.commit()
        result=TRIAL.run_once()
        self.assertEqual(result["action"],"contact_research_pending")
        self.assertEqual(result["reason"],"official_contact_missing")
        with self.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_old_six_hour_retry_is_reconciled_to_thirty_minute_decision(self):
        self.prepare_research()
        old=(TRIAL._time()-dt.timedelta(minutes=35)).strftime("%Y-%m-%d %H:%M:%S")
        future=(TRIAL._time()+dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db() as c:
            c.execute("UPDATE crm_customer_intake SET created_at=? WHERE customer_id=?",
                      (old,self.customer_id))
            c.execute("DELETE FROM contacts WHERE customer_id=?",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                         (customer_id,stage,next_attempt_at,updated_at,attempts)
                         VALUES(?,'retry',?,?,1)""",
                      (self.customer_id,future,db.now_str()))
            c.commit()
        r=TRIAL.run_once()
        self.assertEqual(r["action"],"contact_research_pending")
        self.assertEqual(r["reason"],"official_contact_missing")
        with self.db() as c:
            self.assertEqual(c.execute("SELECT stage FROM crm_intake_trial_jobs").fetchone()[0],
                             "contact_research_pending")
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                       (self.customer_id,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_false_alex_sender_copy_rejection_recovers_once_but_cannot_send(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                    verified_at=?,is_do_not_send=0 WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',3,?,
                    'copy_generation:provider_copy_rejected:wrong_employee_sender_in_ai_body',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
            with patch.object(TRIAL.FIRST,"_facts",
                              return_value=({},{"restrictions":[]})),\
                 patch.object(TRIAL,"_hard_errors",return_value=[]):
                result=TRIAL.reconcile_sender_identity_false_rejections(c)
                self.assertEqual(result["requeued"],1)
                self.assertEqual(
                    TRIAL.reconcile_sender_identity_false_rejections(c)["requeued"],0)
            row=c.execute(
                "SELECT stage,attempts,last_error,outbox_id FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(tuple(row),(
                "pending",3,"sender_aware_copy_policy_recovered",None))
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",
                (self.customer_id,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE field="
                "'alex_sender_copy_false_rejection_recovery'").fetchone()[0],1)

    def test_false_sender_rejection_does_not_override_genuine_dnc(self):
        self.prepare_research()
        with self.db() as c:
            c.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                    verified_at=?,is_do_not_send=0 WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',3,?,
                    'copy_generation:provider_copy_rejected:wrong_employee_sender_in_ai_body',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
            with patch.object(TRIAL.FIRST,"_facts",
                              return_value=({},{"restrictions":["do not contact"]})),\
                 patch.object(TRIAL,"_hard_errors",
                              return_value=["confirmed_customer_dnc"]):
                result=TRIAL.reconcile_sender_identity_false_rejections(c)
            self.assertEqual(result["requeued"],0)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(self.customer_id,)).fetchone()[0],
                "needs_human")
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_old_cached_copy_uses_new_strategy_once_without_erasing_cache(self):
        self.prepare_research()
        with self.db() as c:
            EFFICIENCY.ensure_tables(c)
            c.execute("""INSERT INTO crm_intake_trial_jobs
                (customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                VALUES(?,'needs_human',2,?,?,?)""",
                (self.customer_id,db.now_str(),
                 'copy_generation:provider_copy_rejected_cached',db.now_str()))
            c.execute("""INSERT INTO provider_copy_yield
                (customer_id,task_name,evidence_hash,guard_version,last_outcome,
                 reason,rejected_count,attempt_count,last_attempt_at)
                VALUES(?,'generate_initial_outreach_v1:central_copy_gate',
                 'old-policy-hash','retained-copy-guard-v2',
                 'provider_copy_rejected','provider_hard_risk_flags',1,1,?)""",
                (self.customer_id,db.now_str()))
            c.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                verified_at=?,is_do_not_send=0 WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.commit()
        history={"restrictions":[],"historical_only":{},"evidence":[],"contacts":[]}
        provider={"callable":True,"mode":"codex","effective_model":"fake-model"}
        with patch.object(TRIAL.FIRST,"_facts",return_value=({},history)),\
             patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]),\
             patch.object(TRIAL.REFERRAL,"provider_history_pack",
                          return_value={"explicit_customer_referral":{"known":False}}),\
             patch.object(TRIAL.AIP,"provider_status",return_value=provider),\
             patch.object(TRIAL.COPY,"_ai_first_touch_copy",
                          return_value=(None,None,"provider_copy_rejected")) as revised:
            result=TRIAL.run_once()
        self.assertEqual(result["action"],"needs_human")
        self.assertEqual(revised.call_count,1)
        self.assertTrue(revised.call_args.kwargs["trial_inquiry_mode"])
        with self.db() as c:
            job=c.execute("SELECT * FROM crm_intake_trial_jobs").fetchone()
            self.assertEqual(job["attempts"],3)
            self.assertEqual(job["stage"],"needs_human")
            record=c.execute(
                "SELECT * FROM provider_copy_yield WHERE customer_id=?",
                (self.customer_id,)).fetchone()
            self.assertEqual(record["evidence_hash"],"old-policy-hash")
            self.assertEqual(record["rejected_count"],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        # No additional cached-policy reset, and no repeated provider expense.
        with patch.object(TRIAL.COPY,"_ai_first_touch_copy") as revised:
            idle=TRIAL.run_once()
        self.assertEqual(idle["action"],"idle")
        revised.assert_not_called()

    def test_old_category_rejection_is_requeued_only_with_official_film_evidence(self):
        self.prepare_research()
        with self.db() as c:
            job=c.execute("SELECT id,result_json FROM crm_intake_research_jobs").fetchone()
            evidence=json.loads(job["result_json"])
            evidence["official_findings"][0]["company_type"]="manufacturer"
            evidence["official_findings"][0]["application_keywords"]=["film","polypropylene"]
            c.execute("UPDATE crm_intake_research_jobs SET result_json=? WHERE id=?",
                      (json.dumps(evidence),job["id"]))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                (customer_id,stage,next_attempt_at,updated_at,last_error)
                VALUES(?,'needs_human',?,?,?)""",
                (self.customer_id,db.now_str(),db.now_str(),
                 "company_category_not_established"))
            c.commit()
        result=TRIAL.run_once(check_fn=lambda *_a,**_kw:{
            "result":"网络不可用","mx_status":"unknown"})
        self.assertEqual(result["reason"],"mx_unavailable")
        with self.db() as c:
            job=c.execute("SELECT stage,last_error FROM crm_intake_trial_jobs").fetchone()
            self.assertEqual(job["last_error"],"mx_lookup_temporarily_unavailable")
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                       (self.customer_id,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_old_category_rejection_stays_blocked_without_relevant_application(self):
        self.prepare_research()
        with self.db() as c:
            job=c.execute("SELECT id,result_json FROM crm_intake_research_jobs").fetchone()
            evidence=json.loads(job["result_json"])
            evidence["official_findings"][0]["company_type"]="manufacturer"
            evidence["official_findings"][0]["application_keywords"]=[]
            c.execute("UPDATE crm_intake_research_jobs SET result_json=? WHERE id=?",
                      (json.dumps(evidence),job["id"]))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                (customer_id,stage,next_attempt_at,updated_at,last_error)
                VALUES(?,'needs_human',?,?,?)""",
                (self.customer_id,db.now_str(),db.now_str(),
                 "company_category_not_established"))
            c.commit()
        result=TRIAL.run_once(check_fn=lambda *_a,**_kw: (_ for _ in ()).throw(
            AssertionError("No email checking before category proof")))
        self.assertEqual(result["action"],"idle")
        with self.db() as c:
            job=c.execute("SELECT stage,last_error FROM crm_intake_trial_jobs").fetchone()
            self.assertEqual(tuple(job),(
                "category_evidence_waiting","insufficient_verified_business_category"))

    def test_copy_model_technical_hold_confusion_requeues_once_without_release(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',
                email_mx=1,is_do_not_send=0,verified_at=?
                WHERE customer_id=?""",(db.now_str(),self.customer_id))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                (customer_id,stage,next_attempt_at,updated_at,last_error)
                VALUES(?,'needs_human',?,?,?)""",
                (self.customer_id,db.now_str(),db.now_str(),
                 "copy_generation:provider_copy_rejected:provider_hard_risk_flags:"
                 "actual_model_risk=current_crm_workflow.customer_excluded 为 true"))
            c.commit()
        history={"restrictions":[],"historical_only":{},"contacts":[],"evidence":[]}
        with patch.object(TRIAL.FIRST,"_facts",return_value=({},history)),\
             patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]):
            with self.db() as c:
                status=TRIAL.reconcile_technical_hold_copy_rejections(c)
                self.assertEqual(status["requeued"],1)
                c.commit()
                self.assertEqual(TRIAL.reconcile_technical_hold_copy_rejections(c)["requeued"],0)
                row=c.execute("SELECT stage,last_error FROM crm_intake_trial_jobs").fetchone()
                self.assertEqual(tuple(row),("pending","technical_hold_copy_context_corrected"))
                self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
                self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                           (self.customer_id,)).fetchone()[0],1)
                self.assertEqual(c.execute(
                    "SELECT count(*) FROM change_log WHERE entity='crm_intake_trial_jobs' "
                    "AND field='intake_technical_hold_copy_revision'").fetchone()[0],1)

    def test_copy_technical_hold_recovery_never_overrides_real_dnc(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',
                email_mx=1,is_do_not_send=0,verified_at=?
                WHERE customer_id=?""",(db.now_str(),self.customer_id))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                (customer_id,stage,next_attempt_at,updated_at,last_error)
                VALUES(?,'needs_human',?,?,?)""",
                (self.customer_id,db.now_str(),db.now_str(),
                 "copy_generation:provider_copy_rejected:provider_hard_risk_flags:"
                 "actual_model_risk=current_crm_workflow.customer_excluded 为 true"))
            c.commit()
        history={"restrictions":[],"historical_only":{},"contacts":[],"evidence":[]}
        with patch.object(TRIAL.FIRST,"_facts",return_value=({},history)),\
             patch.object(TRIAL.FIRST,"_restriction_errors",return_value=["customer_dnc"]):
            with self.db() as c:
                status=TRIAL.reconcile_technical_hold_copy_rejections(c)
                self.assertEqual(status["requeued"],0)
                self.assertEqual(c.execute("SELECT stage FROM crm_intake_trial_jobs").fetchone()[0],
                                 "needs_human")
                self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_research_60_percent_can_have_separate_official_first_touch_preflight(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                verified_at=?,is_do_not_send=0 WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.commit()
            result=PROGRESS.project(c,self.customer_id)
        self.assertEqual(result["progress_percent"],60)
        self.assertFalse(result["stages"][3]["first_touch_required"])
        self.assertFalse(result["stages"][4]["first_touch_required"])
        self.assertTrue(result["trial_first_touch_research_checks_passed"])
        self.assertTrue(result["trial_official_inbox_verified"])
        self.assertFalse(result["trial_ready_for_review"])

    def test_owner_can_manual_release_only_technical_hold_no_mail(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                verified_at=?,is_do_not_send=0 WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.commit()
        history={"restrictions":[],"historical_only":{},"evidence":[],"contacts":[]}
        def request(user):
            req=Request({"type":"http","method":"POST","path":"/api/intake/manual",
                         "headers":[],"query_string":b""})
            req.state.crm_user_id=user
            return req
        with patch.object(INTAKE,"get_conn",lambda:db.get_conn(self.path)),\
             patch.object(TRIAL.FIRST,"_facts",return_value=({},history)),\
             patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]):
            with self.assertRaises(HTTPException) as denied:
                INTAKE.manual_first_touch_release(self.customer_id,request("usr_b"))
            self.assertEqual(denied.exception.status_code,403)
            with self.db() as c:
                self.assertEqual(c.execute(
                    "SELECT excluded FROM customers WHERE id=?",
                    (self.customer_id,)).fetchone()[0],1)
            approved=INTAKE.manual_first_touch_release(self.customer_id,
                                                        request("usr_alex"))
            self.assertEqual(approved["status"],"manual_first_touch_authorized")
            self.assertFalse(approved["draft_created"])
            self.assertFalse(approved["approved"])
            self.assertFalse(approved["sent"])
        with self.db() as c:
            customer=c.execute("SELECT * FROM customers WHERE id=?",
                               (self.customer_id,)).fetchone()
            self.assertEqual((customer["excluded"],customer["status"]),(0,"待开发"))
            self.assertEqual(c.execute("SELECT stage FROM crm_intake_trial_jobs").fetchone()[0],
                             "manual_first_touch_authorized")
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            result=PROGRESS.project(c,self.customer_id)
            self.assertTrue(result["trial_manual_draft_allowed"])
            self.assertFalse(result["ready_for_outreach"])

    def test_owner_released_intake_is_not_lost_from_autonomous_draft_queue(self):
        """3/5 research is sufficient; owner release must enqueue CRM, not editor."""
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',
                email_mx=1,is_do_not_send=0,verified_at=? WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.commit()
        history={"restrictions":[],"historical_only":{},"contacts":[],"evidence":[]}
        def request():
            req=Request({"type":"http","method":"POST","path":"/api/intake/manual",
                         "headers":[],"query_string":b""})
            req.state.crm_user_id="usr_alex"
            return req
        fake_provider={"callable":True,"mode":"codex","effective_model":"synthetic"}
        with (
            patch.object(INTAKE,"get_conn",lambda:db.get_conn(self.path)),
            patch.object(TRIAL.FIRST,"_facts",return_value=({},history)),
            patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]),
        ):
            release=INTAKE.manual_first_touch_release(self.customer_id,request())
        self.assertEqual(release["status"],"manual_first_touch_authorized")
        self.assertFalse(release["draft_created"])
        with self.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertIn("Worker",PROGRESS.project(c,self.customer_id)["next_action_owner"])
            self.assertTrue(PROGRESS.project(c,self.customer_id)["next_action_scheduled"])

        def fake_outbox(conn,customer,contact,task_id,candidate_id,state,draft,**kw):
            self.assertEqual(customer["excluded"],0)
            self.assertEqual(customer["status"],"待开发")
            self.assertEqual(contact["email"],"info@synthetic-film-polymer.com")
            self.assertTrue(draft["metadata"]["human_approval_required"])
            conn.execute(
                """INSERT INTO email_outbox(
                    id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                    status,approval_status,content_hash,created_at,updated_at)
                    VALUES('EML-MANUAL-RELEASE',?,?,?,?,?,?,
                           'awaiting_approval','awaiting_approval','TEST_HASH',?,?)""",
                (customer["id"],contact["id"],task_id,contact["email"],
                 draft["subject"],draft["body"],db.now_str(),db.now_str()))
            return {"created":True,"outbox_id":"EML-MANUAL-RELEASE"}

        with (
            patch.object(TRIAL.FIRST,"_facts",return_value=({},history)),
            patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]),
            patch.object(TRIAL.REFERRAL,"provider_history_pack",
                         return_value={"explicit_customer_referral":{"known":False}}),
            patch.object(TRIAL.AIP,"provider_status",return_value=fake_provider),
            patch.object(TRIAL.COPY,"_ai_first_touch_copy",
                         return_value=("Official supplier intro",
                                       "Hello, may we introduce polymer additives? Best regards,",
                                       "ai_provider")) as generated,
            patch.object(TRIAL.AWS,"_create_email_draft",side_effect=fake_outbox),
            patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),
            patch.object(TRIAL.EOS,"outbound_closing_errors",return_value=[]),
            # Mock Provider output lacks a real signed audit; this unit tests
            # orchestration, while separate tests guard provenance validation.
            patch.object(TRIAL.EOS,"mandatory_ai_source_errors",return_value=[]),
            patch.object(TRIAL.EOS,"compute_content_hash",return_value="TEST_HASH"),
        ):
            result=TRIAL.run_once()
            self.assertEqual(result["action"],"draft_waiting_approval")
            generated.assert_called_once()
            self.assertEqual(TRIAL.run_once()["action"],"idle")
        with self.db() as c:
            r=c.execute(
                "SELECT status,approval_status FROM email_outbox WHERE id='EML-MANUAL-RELEASE'"
            ).fetchone()
            self.assertEqual(tuple(r),("awaiting_approval","awaiting_approval"))
            trial=c.execute("SELECT stage,outbox_id FROM crm_intake_trial_jobs "
                            "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(tuple(trial),("awaiting_approval","EML-MANUAL-RELEASE"))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT status FROM customers WHERE id=?",
                                       (self.customer_id,)).fetchone()[0],"待开发")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox "
                                       "WHERE status='sent'").fetchone()[0],0)

    def test_manual_release_does_not_bypass_hard_opt_out_in_worker(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',
                email_mx=1,is_do_not_send=0,verified_at=? WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.execute("""UPDATE customers SET status='待开发',excluded=0,
                exclude_reason=NULL WHERE id=?""",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,attempts,next_attempt_at,updated_at)
                VALUES(?,'manual_first_touch_authorized',3,?,?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        with (
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL.FIRST,"_restriction_errors",
                         return_value=["客户明确禁止联系"]),
            patch.object(TRIAL.COPY,"_ai_first_touch_copy") as generate,
        ):
            result=TRIAL.run_once()
        self.assertEqual(result["action"],"needs_human")
        generate.assert_not_called()
        with self.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_owner_confirming_stale_receipt_only_requeues_worker_no_ai_no_email(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                is_do_not_send=0,verified_at=? WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.execute("""UPDATE customers SET status='待开发',excluded=0,
                exclude_reason=NULL WHERE id=?""",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                VALUES(?,'needs_human',3,?,
                       'provider_receipt_unsettled:no_safe_duplicate_paid_call',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        settings=Path(self.temp.name)/"ai_settings.json"
        key="4"*64
        receipt,_,_=RECEIPTS.reserve(
            settings.parent/"provider_receipts",key,
            schema={"type":"object"},max_bytes=1000)
        state=json.loads((receipt/"state.json").read_text())
        state["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                             dt.timedelta(hours=2)).isoformat()
        state.pop("owner_pid",None)
        (receipt/"state.json").write_text(json.dumps(state))
        def projection(conn,cid,trial):
            return RECEIPTS.inspect(settings.parent/"provider_receipts",key[:20])
        def request(user):
            req=Request({"type":"http","method":"POST",
                         "path":"/api/intake/provider-retry",
                         "headers":[],"query_string":b""})
            req.state.crm_user_id=user
            return req
        payload=INTAKE.ProviderReceiptRetryConfirmation(
            receipt_id=key[:20],accept_possible_duplicate_provider_charge=True)
        with (
            patch.object(INTAKE,"get_conn",lambda:db.get_conn(self.path)),
            patch.object(__import__("email_ai_provider"),
                         "RUNTIME_SETTINGS_PATH",settings),
            patch.object(PROGRESS,"provider_receipt_recovery",side_effect=projection),
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL,"_hard_errors",return_value=[]),
            patch.object(TRIAL.COPY,"_ai_first_touch_copy") as ai,
        ):
            with self.assertRaises(HTTPException) as non_owner:
                INTAKE.confirm_provider_retry(self.customer_id,payload,
                                              request("usr_someone_else"))
            self.assertEqual(non_owner.exception.status_code,403)
            with self.assertRaises(HTTPException) as absent_ack:
                INTAKE.confirm_provider_retry(
                    self.customer_id,
                    INTAKE.ProviderReceiptRetryConfirmation(
                        receipt_id=key[:20],
                        accept_possible_duplicate_provider_charge=False),
                    request("usr_alex"))
            self.assertEqual(absent_ack.exception.status_code,400)
            ok=INTAKE.confirm_provider_retry(self.customer_id,payload,
                                             request("usr_alex"))
            self.assertTrue(ok["requeued"])
            self.assertFalse(ok["draft_created"])
            self.assertFalse(ok["approved"])
            self.assertFalse(ok["sent"])
            self.assertFalse(receipt.exists())
            self.assertEqual(len(list(
                (settings.parent/"provider_receipts"/".retry_archive").glob(
                    key+".*"))),1)
            with self.assertRaises(HTTPException) as duplicate:
                INTAKE.confirm_provider_retry(self.customer_id,payload,
                                              request("usr_alex"))
            self.assertEqual(duplicate.exception.status_code,409)
            ai.assert_not_called()
        with self.db() as c:
            trial=c.execute("SELECT stage,attempts FROM crm_intake_trial_jobs "
                            "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(tuple(trial),("manual_first_touch_authorized",3))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def _prepare_synthetic_orphan(self, *,old=True,with_result=False):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                is_do_not_send=0,verified_at=? WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.execute("""UPDATE customers SET status='待开发',excluded=0,
                exclude_reason=NULL WHERE id=?""",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                VALUES(?,'needs_human',3,?,
                    'provider_receipt_unsettled:no_safe_duplicate_paid_call',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        settings=Path(self.temp.name)/"ai_settings_for_autorecovery.json"
        key="3"*64
        base=settings.parent/"provider_receipts"
        path,_,_=RECEIPTS.reserve(
            base,key,schema={"type":"object"},max_bytes=1000)
        if old:
            meta=json.loads((path/"state.json").read_text())
            meta["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                                dt.timedelta(hours=2)).isoformat()
            meta.pop("owner_pid",None)
            (path/"state.json").write_text(json.dumps(meta))
        if with_result:
            (path/"cli_result.json").write_text('{"result":"synthetic"}')
            stamp=(dt.datetime.now(dt.timezone.utc)-
                   dt.timedelta(minutes=8)).timestamp()
            os.utime(path/"cli_result.json",(stamp,stamp))
        return settings,key,path

    def test_worker_auto_recovers_orphan_without_human_prompt(self):
        settings,key,path=self._prepare_synthetic_orphan()
        with (
            patch.object(TRIAL.AIP,"RUNTIME_SETTINGS_PATH",settings),
            patch.object(TRIAL.AIP,"provider_status",
                         return_value={"callable":True}),
            patch.object(TRIAL.PROGRESS,"provider_receipt_recovery",
                         side_effect=lambda conn,cid,trial:{"available":True,**RECEIPTS.inspect(
                             settings.parent/"provider_receipts",key[:20])}),
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL,"_hard_errors",return_value=[]),
            patch.object(TRIAL.COPY,"_ai_first_touch_copy") as ai,
        ):
            with self.db() as conn:
                result=TRIAL.reconcile_provider_receipts(conn)
                self.assertEqual(result["source"],"bounded_orphan_retry")
                self.assertEqual(result["customer_id"],self.customer_id)
                self.assertEqual(TRIAL.reconcile_provider_receipts(conn)["requeued"],0)
        ai.assert_not_called()
        self.assertFalse(path.exists())
        archived=list((path.parent/".retry_archive").glob(key+".*"))
        self.assertEqual(len(archived),1)
        record=json.loads((archived[0]/"recovery_decision.json").read_text())
        self.assertEqual(record["decision"],"crm_worker_bounded_orphan_recovery")
        with self.db() as conn:
            trial=conn.execute("SELECT stage,attempts,outbox_id FROM crm_intake_trial_jobs "
                               "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(trial["stage"],"manual_first_touch_authorized")
            self.assertEqual(trial["attempts"],3)
            self.assertIsNone(trial["outbox_id"])
            self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            actor=conn.execute("""SELECT actor FROM change_log
                WHERE entity='crm_intake_trial_jobs'
                  AND field='provider_receipt_auto_recovery'""").fetchone()[0]
            self.assertEqual(actor,TRIAL.ORPHAN_RECOVERY_ACTOR)

    def test_worker_recovers_existing_output_without_archive_or_new_call(self):
        settings,key,path=self._prepare_synthetic_orphan(with_result=True)
        with (
            patch.object(TRIAL.AIP,"RUNTIME_SETTINGS_PATH",settings),
            patch.object(TRIAL.AIP,"provider_status",return_value={"callable":True}),
            patch.object(TRIAL.PROGRESS,"provider_receipt_recovery",
                         side_effect=lambda conn,cid,trial:{"available":True,**RECEIPTS.inspect(
                             settings.parent/"provider_receipts",key[:20])}),
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL,"_hard_errors",return_value=[]),
        ):
            with self.db() as conn:
                result=TRIAL.reconcile_provider_receipts(conn)
        self.assertEqual(result["source"],"existing_output")
        self.assertTrue(path.exists())
        self.assertFalse((path.parent/".retry_archive").exists())

    def test_worker_never_retries_live_request_or_bypasses_hard_restriction(self):
        settings,key,path=self._prepare_synthetic_orphan(old=False)
        with (
            patch.object(TRIAL.AIP,"RUNTIME_SETTINGS_PATH",settings),
            patch.object(TRIAL.AIP,"provider_status",return_value={"callable":True}),
            patch.object(TRIAL.PROGRESS,"provider_receipt_recovery",
                         side_effect=lambda conn,cid,trial:{"available":True,**RECEIPTS.inspect(
                             settings.parent/"provider_receipts",key[:20])}),
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL,"_hard_errors",return_value=[]),
        ):
            with self.db() as conn:
                self.assertEqual(TRIAL.reconcile_provider_receipts(conn)["requeued"],0)
        self.assertTrue(path.exists())
        meta=json.loads((path/"state.json").read_text())
        meta["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                            dt.timedelta(hours=2)).isoformat()
        meta.pop("owner_pid",None)
        (path/"state.json").write_text(json.dumps(meta))
        with (
            patch.object(TRIAL.AIP,"RUNTIME_SETTINGS_PATH",settings),
            patch.object(TRIAL.AIP,"provider_status",return_value={"callable":True}),
            patch.object(TRIAL.PROGRESS,"provider_receipt_recovery",
                         side_effect=lambda conn,cid,trial:{"available":True,**RECEIPTS.inspect(
                             settings.parent/"provider_receipts",key[:20])}),
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL,"_hard_errors",return_value=["explicit_opt_out"]),
        ):
            with self.db() as conn:
                self.assertEqual(TRIAL.reconcile_provider_receipts(conn)["requeued"],0)
        self.assertTrue(path.exists())
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_worker_respects_daily_receipt_retry_budget(self):
        settings,key,path=self._prepare_synthetic_orphan()
        with self.db() as conn:
            for i in range(TRIAL.MAX_AUTOMATIC_ORPHAN_RECOVERIES_PER_DAY):
                db_id="CUS-LOG-"+str(i)
                TRIAL.SV.log_change(
                    conn,"crm_intake_trial_jobs",db_id,
                    "provider_receipt_auto_recovery","orphaned","requeued",
                    reason="synthetic budget use",actor=TRIAL.ORPHAN_RECOVERY_ACTOR)
            conn.commit()
        with (
            patch.object(TRIAL.AIP,"RUNTIME_SETTINGS_PATH",settings),
            patch.object(TRIAL.AIP,"provider_status",return_value={"callable":True}),
            patch.object(TRIAL.PROGRESS,"provider_receipt_recovery",
                         side_effect=lambda conn,cid,trial:{"available":True,**RECEIPTS.inspect(
                             settings.parent/"provider_receipts",key[:20])}),
            patch.object(TRIAL.COPY,"_ai_first_touch_copy") as ai,
        ):
            with self.db() as conn:
                result=TRIAL.reconcile_provider_receipts(conn)
        self.assertEqual(result["reason"],"daily_recovery_budget_exhausted")
        self.assertTrue(path.exists())
        ai.assert_not_called()

    def test_outdated_research_hold_text_never_enters_new_first_touch_prompt(self):
        content=(
            "【旧版研究报告】\n客户继续保持待背调、已排除，自动研究不会解禁或生成销售邮件。\n"
            "官网行业分类：masterbatch\n"
            "官网来源摘要（原文截取）：\n"
            "- https://synthetic-film-polymer.com/contact：Official masterbatch film supplier.\n"
            "- https://another-domain.test/contact：Untrusted third party.\n"
        )
        out=TRIAL._official_research_excerpt(
            content,"synthetic-film-polymer.com")
        self.assertIn("Official masterbatch film supplier",out)
        self.assertNotIn("待背调",out)
        self.assertNotIn("已排除",out)
        self.assertNotIn("Untrusted third party",out)

    def test_worker_retries_rejection_caused_by_stale_research_policy_once(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                is_do_not_send=0,verified_at=? WHERE customer_id=?""",
                (db.now_str(),self.customer_id))
            c.execute("""UPDATE customers SET status='待开发',excluded=0,
                exclude_reason=NULL WHERE id=?""",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                VALUES(?,'needs_human',3,?,
                       'copy_generation:provider_copy_rejected:actual_model_risk=报告显示仍待背调，旧状态已排除',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        with (
            patch.object(TRIAL.AIP,"provider_status",return_value={"callable":True}),
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL,"_hard_errors",return_value=[]),
            patch.object(TRIAL.COPY,"_ai_first_touch_copy") as ai,
        ):
            with self.db() as c:
                res=TRIAL.reconcile_stale_profile_copy_rejections(c)
                self.assertEqual(res["requeued"],1)
                self.assertEqual(TRIAL.reconcile_stale_profile_copy_rejections(c)["requeued"],0)
        ai.assert_not_called()
        with self.db() as c:
            r=c.execute("SELECT stage,outbox_id FROM crm_intake_trial_jobs "
                        "WHERE customer_id=?",(self.customer_id,)).fetchone()
            self.assertEqual(r["stage"],"manual_first_touch_authorized")
            self.assertIsNone(r["outbox_id"])
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_stale_research_retry_still_honors_real_opt_out(self):
        self.prepare_research()
        with self.db() as c:
            c.execute("UPDATE customers SET status='待开发',excluded=0,"
                      "exclude_reason=NULL WHERE id=?",(self.customer_id,))
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,next_attempt_at,last_error,updated_at)
                VALUES(?,'needs_human',?,
                    'copy_generation:provider_copy_rejected:模型误判旧待背调状态',?)""",
                (self.customer_id,db.now_str(),db.now_str()))
            c.commit()
        with (
            patch.object(TRIAL.AIP,"provider_status",return_value={"callable":True}),
            patch.object(TRIAL.FIRST,"_facts",
                         return_value=({},{"restrictions":[],"historical_only":{}})),
            patch.object(TRIAL,"_hard_errors",return_value=["explicit_opt_out"]),
        ):
            with self.db() as c:
                self.assertEqual(TRIAL.reconcile_stale_profile_copy_rejections(c)["requeued"],0)
        with self.db() as c:
            self.assertEqual(c.execute("SELECT stage FROM crm_intake_trial_jobs "
                                       "WHERE customer_id=?",(self.customer_id,)).fetchone()[0],
                             "needs_human")

    def test_general_official_address_can_prepare_review_draft_without_sku_or_named_person(self):
        self.prepare_research()
        with self.db() as c:
            # This fake test validates only orchestration. No mail can be sent.
            c.execute("UPDATE contacts SET verify_result='通过',email_mx=1,is_do_not_send=0,verified_at=? WHERE customer_id=?",
                      (db.now_str(),self.customer_id))
            c.commit()
        synthetic_history={"restrictions":[],"historical_only":{},
                           "contacts":[],"evidence":[]}
        fake_provider={"callable":True,"mode":"codex","effective_model":"test-no-real-provider"}
        def fake_outbox(conn,customer,contact,task_id,candidate_id,state,draft,**kw):
            self.assertEqual(contact["name"],None)
            self.assertEqual(contact["email_type"],"general")
            self.assertEqual(draft["metadata"]["human_approval_required"],True)
            self.assertFalse(customer["excluded"])
            conn.execute(
                """INSERT INTO email_outbox(id,customer_id,contact_id,task_id,
                   to_addr,subject,body_text,status,approval_status,content_hash,
                   created_at,updated_at)
                   VALUES('EML-SYNTHETIC-1',?,?,?,?,?,?,'awaiting_approval',
                          'awaiting_approval','TEST_HASH',?,?)""",
                (customer["id"],contact["id"],task_id,contact["email"],
                 draft["subject"],draft["body"],db.now_str(),db.now_str()))
            return {"created":True,"outbox_id":"EML-SYNTHETIC-1"}
        with patch.object(TRIAL.FIRST,"_facts",return_value=({},synthetic_history)),\
             patch.object(TRIAL.REFERRAL,"provider_history_pack",return_value={"explicit_customer_referral":{"known":False}}),\
             patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]),\
             patch.object(TRIAL.AIP,"provider_status",return_value=fake_provider),\
             patch.object(TRIAL.COPY,"_ai_first_touch_copy",
                          return_value=("Introduction - Synthetic Film Polymer Ltd",
                                        "Hello, we supply polymer additive families. Could you please advise if they are relevant to your formulation work? Best regards,",
                                        "ai_provider")),\
             patch.object(TRIAL.AWS,"_create_email_draft",side_effect=fake_outbox),\
             patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"outbound_closing_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"mandatory_ai_source_errors",return_value=[]),\
             patch.object(TRIAL.EOS,"compute_content_hash",return_value="TEST_HASH"):
            result=TRIAL.run_once()
        self.assertEqual(result["action"],"draft_waiting_approval")
        with self.db() as c:
            cust=c.execute("SELECT excluded,status FROM customers WHERE id=?",(self.customer_id,)).fetchone()
            self.assertEqual((cust["excluded"],cust["status"]),(0,"待开发"))
            draft=c.execute("SELECT status,approval_status FROM email_outbox").fetchone()
            self.assertEqual(tuple(draft),("awaiting_approval","awaiting_approval"))
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox WHERE status='sent'").fetchone()[0],0)
            progress=PROGRESS.project(c,self.customer_id)
            self.assertEqual(progress["state"],"trial_draft_waiting_review")
            self.assertFalse(progress["ready_for_outreach"])


if __name__=="__main__":
    unittest.main()
