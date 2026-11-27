"""Frozen selection provenance is advisory-only and safe for legacy drafts."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import communication_v2_quality_preview as PREVIEW


class ReviewEvidencePreviewTests(unittest.TestCase):
    def fake_review(self, meta):
        quality={
            "policy_version":"synthetic", "decision":"PASS_REVIEW",
            "score_total":75,"score_detail":{"product_truth":12},
            "reasons":[],"hard_blockers":[],"product_code_provenance":{"MDH":"seller_catalog_only"},
            "fix_instructions":[],"observed_stage":"first_touch",
            "copy_scoring_stage":"first_touch","snapshot_hash":"sha256:synthetic"}
        saved={"id":"EML-SYNTH","customer_id":"CUS-SYNTH","contact_id":None,
               "ai_metadata_json":meta}
        with patch.object(PREVIEW.SHADOW,"evaluate_saved_draft",return_value=quality),\
             patch.object(PREVIEW.SNAP,"build",return_value={
                 "source_refs":[],"applications":[]}):
            return PREVIEW.review(None,saved,as_of="2026-11-12T12:00:00+08:00")

    def test_frozen_decision_is_visible_but_not_send_permission(self):
        decision={"version":"buyer-product-decision-v1","primary_product":"MDH",
                  "ranking":[{"code":"MDH","score":75}],"comparisons":[]}
        out=self.fake_review(json.dumps({"buyer_product_decision":decision,
                                          "buyer_product_provider_strategy":"Grade comparison"}))
        self.assertEqual(out["buyer_product_alignment"],"named_in_draft")
        self.assertEqual(out["buyer_product_decision"]["primary_product"],"MDH")
        self.assertEqual(out["buyer_product_provider_strategy"],"Grade comparison")
        self.assertFalse(out["approval_granted"])
        self.assertEqual(out["send_permission"],"none")
        self.assertTrue(out["content_review_only"])

    def test_legacy_and_invalid_metadata_never_invent_decision(self):
        for value in ("{}", "not-json", json.dumps({"buyer_product_decision":{
                "version":"unrecognized","primary_product":"MDH"}})):
            out=self.fake_review(value)
            self.assertIsNone(out["buyer_product_decision"])
            self.assertEqual(out["buyer_product_alignment"],"no_frozen_decision")

    def test_first_touch_voice_review_flags_workflow_jargon_not_send_gate(self):
        saved={
            "id":"EML-SYNTH","customer_id":"CUS-SYNTH","contact_id":None,
            "subject":"AO-1010 for synthetic antioxidant masterbatches",
            "body_text":(
                "Dear Purchasing Team, for an AO-1010 supplier evaluation "
                "we can compare manufacturer specifications against your "
                "purchasing requirements and highlight differences for review. "
                "Is AO-1010 among your sourced grades?"),
            "ai_metadata_json":"{}",
        }
        fake={
            "policy_version":"synthetic","decision":"PASS_REVIEW",
            "score_total":85,"score_detail":{"style":8},"reasons":[],
            "hard_blockers":[],"product_code_provenance":{},
            "fix_instructions":[],"copy_scoring_stage":"FIRST_TOUCH",
            "snapshot_hash":"sha256:synthetic"}
        with patch.object(PREVIEW.SHADOW,"evaluate_saved_draft",return_value=fake),\
             patch.object(PREVIEW.SNAP,"build",return_value={
                 "source_refs":[],"applications":[]}):
            result=PREVIEW.review(None,saved,as_of="2026-11-12T12:00:00+08:00")
            self.assertIn("premature_supplier_evaluation_opening",[
                x["code"] for x in result["human_voice_quality"]["notices"]])
            self.assertIn("bureaucratic_specification_comparison",[
                x["code"] for x in result["human_voice_quality"]["notices"]])
            self.assertEqual(result["score"],85)
            self.assertEqual(result["send_permission"],"none")
            self.assertFalse(result["approval_granted"])
            self.assertTrue(result["human_voice_quality"]["natural_business_english_not_guaranteed"])

    def test_browser_quality_panel_renders_frozen_reason_and_escapes_evidence(self):
        app=Path(__file__).resolve().parents[1]/"web"/"app.js"
        script=r"""
const fs=require('fs'), vm=require('vm');
const code=fs.readFileSync(process.argv[1],'utf8');
const begin=code.indexOf('function emailQualityShadowHtml(report) {');
const end=code.indexOf('\nfunction emailRewriteAuditHtml(',begin);
if(begin<0||end<begin)throw Error('quality panel function not found');
const esc=v=>String(v??'').replaceAll('&','&amp;').replaceAll('<','&lt;')
  .replaceAll('>','&gt;').replaceAll('"','&quot;');
const fn=vm.runInNewContext('('+code.slice(begin,end).trim()+')',{esc});
const decision={
 version:'buyer-product-decision-v1',
 primary_product:'AO-168',
 pre_model_primary_product:'HALS-770',
 provider_override:{from:'HALS-770',to:'AO-168',
   why:'New model-reported source suggests AO-168. Not verified.'},
 provider_claimed_sources:[{title:'Synthetic trade report',
   url:'https://research.example/record',finding:'Not a current purchase'}],
 selection_reason:'Synthetic 2021 trade is historical, not current demand',
 why_now:'Current first contact; current purchase date unknown',
 ranking:[{code:'AO-168',score:80,
   evidence:[{kind:'historical_trade',
     source_url:'https://public-trade.example/record',
     summary:'Synthetic historical import <script>alert(1)</script>',
     claim_scope:'historical_import_not_current_demand',
     event_date:'2021-06-14'}]}],
 comparisons:[{code:'HALS-770',why_not_first:'Official application only'}],
 unconfirmed_opportunities:[{code:'MDH'}]
};
const r={score:72,score_breakdown:[],issues:[],safety_blockers:[],
 product_provenance:[],buyer_product_decision:decision,
 buyer_product_alignment:'named_in_draft'};
const html=fn(r);
if(!html.includes('AI 产品推荐依据')||!html.includes('2021-06-14')
 ||!html.includes('HALS-770')||!html.includes('MDH')
 ||!html.includes('AI 调整理由')||!html.includes('Synthetic trade report')
 ||html.includes('<script>'))throw Error('Rendered evidence panel malformed or unsafe');
const old=fn({...r,buyer_product_decision:null});
if(!old.includes('历史草稿没有冻结的产品决策依据'))
 throw Error('Legacy panel silently fabricated a decision');
console.log('PASS V1 buyer-product decision browser quality panel and escaping');
"""
        result=subprocess.run(["node","-e",script,str(app)],capture_output=True,
                              text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+"\n"+result.stderr)
        self.assertIn("PASS",result.stdout)


if __name__=="__main__":
    unittest.main()
