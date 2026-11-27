"""S7 security tests: signed owner-scoped API, closed external authoring."""
import os
from types import SimpleNamespace
from unittest.mock import patch
import unittest
import tempfile
from fastapi import HTTPException
from test_ai_writing_three_layer_s1 import S1Contracts
import router_ai_writing_v1 as API
import ai_commercial_contracts as C
import ai_writing_rollout as MODES
import multi_sales_api_scope as SCOPE

class ConnectionWrapper:
    def __init__(self,conn):self.conn=conn
    def execute(self,*args):return self.conn.execute(*args)
    def close(self):pass
    def __enter__(self):return self
    def __exit__(self,*args):return False

class S7API(S1Contracts):
    def req(self,actor='usr_alex'):
        return SimpleNamespace(state=SimpleNamespace(crm_user_id=actor))
    def test_owner_signed_context_get(self):
        with patch.object(API,"_connection",lambda:ConnectionWrapper(self.c)):
            result=API.ai_writing_context("CUS-X",self.req(),contact_id="CON-X")
        self.assertEqual(result["context"]["owner_user_id"],"usr_alex")
        self.assertTrue(result["context"]["context_hash"])
        self.assertFalse(result["send_authority"])
    def test_missing_signed_identity_denied(self):
        with self.assertRaises(HTTPException) as cm:
            API.ai_writing_status(self.req(None))
        self.assertEqual(cm.exception.status_code,401)
    def test_another_employee_cannot_read_customer(self):
        with patch.object(API,"_connection",lambda:ConnectionWrapper(self.c)):
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_context("CUS-X",self.req("usr_iris"))
        self.assertEqual(cm.exception.status_code,403)
    def test_external_composition_and_review_disabled_by_default(self):
        with patch.dict(os.environ,{
            "AI_WRITING_EXTERNAL_AUTHORING_ENABLED":"0",
            "AI_WRITING_EXTERNAL_REVIEW_ENABLED":"0"},clear=False):
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_compose("CUS-X",API.ComposeIn(),self.req())
            self.assertEqual(cm.exception.status_code,423)
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_review("CUS-X",API.ReviewIn(
                  as_of="2026-11-13",draft={}),self.req())
            self.assertEqual(cm.exception.status_code,423)
    def test_authenticated_review_only_without_send(self):
        ctx=self.context()
        draft=C.DraftProposalV1(ctx.context_hash,ctx.customer_id,
              ctx.channel,ctx.stage,"MCA supply","We supply MCA.",["MCA"])
        with patch.dict(os.environ,{"AI_WRITING_EXTERNAL_REVIEW_ENABLED":"1"}),patch.object(
                API,"_connection",lambda:ConnectionWrapper(self.c)):
            result=API.ai_writing_review("CUS-X",API.ReviewIn(
              contact_id="CON-X",stage="first_touch",as_of=ctx.as_of,
              draft=draft.to_dict()),self.req())
        self.assertTrue(result["ok"])
        self.assertFalse(result["approved"])
        self.assertFalse(result["sent"])
        self.assertTrue(result["review"]["ready_for_human_review"])
    def test_cross_customer_draft_hash_rejected(self):
        ctx=self.context()
        draft=C.DraftProposalV1("f"*64,ctx.customer_id,ctx.channel,
            ctx.stage,"MCA supply","We supply MCA.")
        with patch.dict(os.environ,{"AI_WRITING_EXTERNAL_REVIEW_ENABLED":"1"}),patch.object(
                API,"_connection",lambda:ConnectionWrapper(self.c)):
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_review("CUS-X",API.ReviewIn(
                    contact_id="CON-X",stage="first_touch",
                    as_of=ctx.as_of,draft=draft.to_dict()),self.req())
        self.assertEqual(cm.exception.status_code,409)
    def test_post_route_scope_checks_exact_customer_owner(self):
        template=("/api/employee-workspace/ai-writing/v1/"
                  "customers/{customer_id}/compose")
        with patch.object(SCOPE,"_user",lambda conn,actor,role:role):
            mode=SCOPE.authorize(self.c,actor_id="usr_alex",role="admin",
                  template=template,params={"customer_id":"CUS-X"},method="POST")
            self.assertEqual(mode,"ai_draft_preview_owner")
            with self.assertRaises(SCOPE.ScopeViolation):
                SCOPE.authorize(self.c,actor_id="usr_iris",role="sales",
                  template=template,params={"customer_id":"CUS-X"},method="POST")
    def test_non_first_touch_external_compose_denied_without_provider(self):
        with patch.dict(os.environ,{"AI_WRITING_EXTERNAL_AUTHORING_ENABLED":"1"}):
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_compose("CUS-X",API.ComposeIn(stage="reply"),
                                       self.req())
            self.assertEqual(cm.exception.status_code,422)
    def test_external_compose_flag_alone_does_not_open_legacy_customers(self):
        with patch.dict(os.environ,{"AI_WRITING_EXTERNAL_AUTHORING_ENABLED":"1",
                    "AI_WRITING_PIPELINE_MODES":"{}"}),patch.object(
             API,"_connection",lambda:ConnectionWrapper(self.c)):
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_compose("CUS-X",API.ComposeIn(
                    contact_id="CON-X"),self.req())
            self.assertEqual(cm.exception.status_code,423)
    def test_external_compose_model_does_not_reinflate_compact_context(self):
        import email_ai_provider as AIP
        import luoke_business_context as LBC
        captured=[]
        def fake_provider(payload):
            captured.append(payload)
            return {"suggested_subject":"MCA additive supply",
                    "suggested_body":"We supply MCA for polymer additive sourcing.",
                    "focus_products":["MCA"]}
        old_business={"customer_copy_policy":{"mandatory":True,
                       "writing_rules":["OBSOLETE_TEMPLATE"*1000]},
                      "product_policy":{"sellable_product_catalog":[
                          {"code":"MCA","description":"OLD_DUPLICATE"*1000}]*200},
                      "expert_routing":{"required_sequence":["OBSOLETE_TEMPLATE"]}}
        with patch.dict(os.environ,{"AI_WRITING_EXTERNAL_AUTHORING_ENABLED":"1",
                    "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
                    "AI_WRITING_CANARY_OWNERS":"usr_alex",
                    "AI_WRITING_CANARY_CUSTOMERS":"CUS-X"}),patch.object(
             API,"_connection",lambda:ConnectionWrapper(self.c)),patch.object(
             AIP,"provider_status",lambda:{"callable":True,"mode":"http"}),patch.object(
             AIP,"generate_initial_outreach",fake_provider),patch.object(
             LBC,"provider_context",lambda conn,technical=False:old_business):
            result=API.ai_writing_compose("CUS-X",API.ComposeIn(
                contact_id="CON-X",guidance=""),self.req())
        self.assertTrue(result["ok"])
        self.assertFalse(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertFalse(result["sent"])
        self.assertEqual(len(captured),1)
        model=captured[0]
        self.assertEqual(model["luoke_business_context"],
                         {"customer_copy_policy":{"mandatory":True}})
        self.assertNotIn("OLD_DUPLICATE",str(model))
        self.assertNotIn("OBSOLETE_TEMPLATE",str(model))
        self.assertEqual(set(x["code"] for x in model["seller_catalogue"]),
                         set(x["code"] for x in model["allowed_products"]))
        self.assertTrue(model["human_approval_required"])
        self.assertEqual(model["company_id"],"LANJING")
    def test_ab_preview_scope_owner(self):
        template="/api/employee-workspace/ai-writing/v1/customers/{customer_id}/ab-preview"
        with patch.object(SCOPE,"_user",lambda conn,actor,role:role):
            self.assertEqual(SCOPE.authorize(self.c,actor_id="usr_alex",
                role="admin",template=template,params={"customer_id":"CUS-X"},
                method="POST"),"ai_draft_preview_owner")
            with self.assertRaises(SCOPE.ScopeViolation):
                SCOPE.authorize(self.c,actor_id="usr_iris",role="sales",
                    template=template,params={"customer_id":"CUS-X"},method="POST")

    def test_ab_preview_route_is_closed_by_default(self):
        with patch.dict(os.environ,{"AI_WRITING_AB_PREVIEW_ENABLED":"0"}):
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_ab_preview("CUS-X",API.ABPreviewIn(
                    source_email_id="EML-X",contact_id="CON-X"),self.req())
            self.assertEqual(cm.exception.status_code,423)

    def test_ab_preview_signed_owner_one_call_and_replay_budget(self):
        import email_ai_provider as AIP
        import luoke_business_context as LBC
        self.c.execute("ALTER TABLE email_outbox ADD COLUMN status TEXT")
        self.c.execute("ALTER TABLE email_outbox ADD COLUMN approval_status TEXT")
        self.c.execute("ALTER TABLE email_outbox ADD COLUMN scheduled_at TEXT")
        self.c.execute("""INSERT INTO email_outbox
            (id,customer_id,contact_id,to_addr,subject,body_text,
             status,approval_status,sent_at,scheduled_at)
            VALUES('EML-A','CUS-X','CON-X','director@synthetic.test',
                   'Old source','Existing unsent draft',
                   'awaiting_approval','awaiting_approval',NULL,NULL)""")
        captured=[]
        def fake(payload):
            captured.append(payload)
            return {"suggested_subject":"MCA supplier introduction",
                    "suggested_body":"We supply MCA for polymer compounds.",
                    "focus_products":["MCA"]}
        with tempfile.TemporaryDirectory() as root,patch.dict(os.environ,{
              "AI_WRITING_AB_PREVIEW_ENABLED":"1",
              "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
              "AI_WRITING_CANARY_OWNERS":"usr_alex",
              "AI_WRITING_CANARY_CUSTOMERS":"CUS-X",
              "AI_WRITING_AB_AUDIT_DIR":root,
              "AI_WRITING_AB_DAILY_CAP":"1"}),patch.object(
              API,"_connection",lambda:ConnectionWrapper(self.c)),patch.object(
              AIP,"provider_status",lambda:{"callable":True,"mode":"codex"}),patch.object(
              AIP,"generate_initial_outreach",fake),patch.object(
              LBC,"provider_context",lambda conn,technical=False:
              {"customer_copy_policy":{"mandatory":True}}):
            before=self.c.total_changes
            body=API.ABPreviewIn(source_email_id="EML-A",contact_id="CON-X")
            result=API.ai_writing_ab_preview("CUS-X",body,self.req())
            self.assertEqual(len(captured),1)
            self.assertTrue(result["review"]["ready_for_human_review"])
            self.assertFalse(result["sent"])
            self.assertEqual(self.c.total_changes,before)
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_ab_preview("CUS-X",body,self.req())
            self.assertEqual(cm.exception.status_code,429)
            with self.assertRaises(HTTPException) as cm:
                API.ai_writing_ab_preview("CUS-X",body,self.req("usr_iris"))
            self.assertEqual(cm.exception.status_code,403)

    def test_status_exposes_no_secrets_or_dispatch(self):
        with patch.dict(os.environ,{"AI_WRITING_PIPELINE_MODES":"{}"}):
            result=API.ai_writing_status(self.req())
        self.assertEqual(result["rollout"]["lane_modes"]["first_touch"],"legacy")
        self.assertFalse(result["send_authority"])
        self.assertFalse(result["approval_authority"])
        self.assertNotIn("password",str(result).lower())
if __name__=="__main__":unittest.main()
