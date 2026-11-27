"""Approval queue AI rewrite button: synthetic DOM-free UI regression."""
from pathlib import Path
import subprocess
import unittest

APP = Path(__file__).resolve().parents[1] / "web" / "app.js"

class ApprovalRewriteButtonTests(unittest.TestCase):
    def test_rewrite_modal_inherits_prior_owner_guidance_without_submitting(self):
        node = r"""
const fs=require('fs'),vm=require('vm');
const code=fs.readFileSync(process.argv[1],'utf8');
const begin=code.indexOf('async function openAIRewriteModal(draft) {');
const end=code.indexOf('\nasync function showEmployeeContentReview(',begin);
if(begin<0||end<begin)throw Error('rewrite modal not found');
const modal={innerHTML:'',className:'',addEventListener(){}};
const guidance={value:''},cancel={addEventListener(){}},
      apply={addEventListener(){}};
const $=key=>({
  '#modal':modal,'#emailRewriteGuidance':guidance,
  '#emailRewriteBack':cancel,'#emailRewriteApply':apply
})[key]||null;
let detailCalls=0;
const previous='重新比较HALS-770与AO-1010，不做同义改写，优先真实证据。';
const fn=vm.runInNewContext('('+code.slice(begin,end).trim()+')',{
  $,toast(){throw Error('unexpected modal blocker')},esc:x=>String(x),
  closeModal(){},
  loadEmailPreviewDraft:async id=>{
    detailCalls++;
    return {id,status:'awaiting_approval',
      ai_metadata:{review_rewrite:{user_guidance:previous}}};
  },
});
(async()=>{
  await fn({id:'EML-SYNTH',status:'awaiting_approval',
      subject:'Synthetic old message',
      ai_metadata:{review_rewrite:{user_guidance:previous}}});
  if(guidance.value!==previous || detailCalls!==0 ||
      !modal.innerHTML.includes('已带入上一版写作要求'))
   throw Error('existing guidance must be shown without redundant GET');
  guidance.value='';
  await fn({id:'EML-SYNTH2',status:'awaiting_approval',
      subject:'Synthetic list card missing metadata'});
  if(guidance.value!==previous || detailCalls!==1)
   throw Error('missing list-card metadata did not trigger scoped GET');
  console.log('PASS owner rewrite instructions inherited from preview or scoped GET');
})().catch(e=>{console.error(e);process.exit(1)});
"""
        result=subprocess.run(["node","-e",node,str(APP)],capture_output=True,
                              text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+"\n"+result.stderr)
        self.assertIn("PASS",result.stdout)

    def test_preview_explains_rewrite_selection_and_escapes_strategy(self):
        node = r"""
const fs=require('fs'),vm=require('vm');
const code=fs.readFileSync(process.argv[1],'utf8');
const begin=code.indexOf('function emailRewriteAuditHtml(mail) {');
const end=code.indexOf('\nfunction engagementBeijingTime(',begin);
if(begin<0||end<begin)throw Error('rewrite preview audit helper missing');
const fn=vm.runInNewContext('('+code.slice(begin,end).trim()+')',{
  esc:x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;')
                       .replaceAll('>','&gt;')
});
const fake={
 id:'EML-NEW',
 ai_metadata:{review_rewrite:{source_email_id:'EML-OLD'},
   buyer_product_decision:{primary_product:'HALS-770',
     pre_model_primary_product:'AO-1010'},
   buyer_product_provider_strategy:'DGTR listing; no confirmed orders <script>alert(1)</script>',
   review_rewrite_impact:{same_product_focus:true,
     description:'Only cosmetic changes; review commercial usefulness'}}
};
const html=fn(fake);
if(!html.includes('EML-OLD') || !html.includes('HALS-770')
 || !html.includes('AO-1010') || !html.includes('与旧稿推广的产品一致')
 || !html.includes('Only cosmetic changes')
 || html.includes('<script>'))
 throw Error('rewrite summary is missing, misleading or not escaped');
if(fn({id:'EML-X',ai_metadata:{}})!=='')
 throw Error('legacy draft must not show a fake rewrite summary');
console.log('PASS: rewritten draft preview shows provenance and meaningful-change advisory');
"""
        result=subprocess.run(["node","-e",node,str(APP)],capture_output=True,
                              text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+"\n"+result.stderr)
        self.assertIn("PASS",result.stdout)

    def test_button_is_only_visible_for_eligible_unsent_drafts(self):
        node = r"""
const fs=require('fs'),vm=require('vm');
const code=fs.readFileSync(process.argv[1],'utf8');
const begin=code.indexOf('function approvalCardHtml(m) {');
const end=code.indexOf('\nfunction heldApprovalCardHtml(',begin);
if(begin<0||end<begin)throw Error('approval card code not found');
const fn=vm.runInNewContext('('+code.slice(begin,end).trim()+')',{
  esc:x=>String(x??''),
  parseList:x=>Array.isArray(x)?x:[],
  isLongText:()=>false,
  detailButton:()=>'',
  needsFollowupThreadRepair:()=>false,
  needsSupplierSubjectReview:()=>false,
  approvalSourceHtml:()=>'',
  replyContextPreviewHtml:()=>'',
  approvalAttachmentHtml:()=>'',
  immediateSendOps:new Map(),
});
const base={id:'EML-SYNTH',customer_id:'CUS-SYNTH',customer_name:'Synthetic Co',
 to_addr:'test@synthetic.invalid',subject:'Sample draft',body_text:'Dear Buyer',
 content_hash:'examplehash',approval_status:'awaiting_approval'};
const cases=[
  [{status:'awaiting_approval'},true],
  [{status:'draft'},true],
  [{status:'approved',approval_valid:true},false],
  [{status:'scheduled'},false],
  [{status:'sent'},false],
  [{status:'awaiting_approval',review_held_at:'2026-11-11 11:00'},false],
  [{status:'awaiting_approval',approved_at:'2026-11-11 11:00'},false],
  [{status:'draft',approved_content_hash:'approvedhash'},false],
  [{status:'awaiting_approval',smtp_message_id:'<sent@example.invalid>'},false],
  [{status:'draft',email_mcp_msgid:'<queued@example.invalid>'},false],
  [{status:'draft',mailbox_account_id:'ACC-SYNTH',personal_handoff_state:'prepared'},false],
];
for(const [changes,expected] of cases){
  const html=fn({...base,...changes});
  const visible=html.includes('data-approval-ai-rewrite="EML-SYNTH"');
  if(visible!==expected)throw Error(JSON.stringify(changes)+': expected '+expected+', got '+visible);
}
const handler=code.slice(code.indexOf('function bindApprovalActions() {'),code.indexOf('\nfunction ',code.indexOf('function bindApprovalActions() {')+12));
if(!handler.includes('[data-approval-ai-rewrite]'))throw Error('approval action handler not bound');
if(!handler.includes('openAIRewriteModal(m)'))throw Error('not using existing rewrite modal');
if(!code.includes('if (currentView === "approvals")'))throw Error('does not preserve review view');
if(!code.includes('await refreshApprovalsAfterAction(result.new_id)'))throw Error('review list not refreshed');
console.log('PASS 11 approval rewrite visibility cases and shared handler');
"""
        result = subprocess.run(
            ["node","-e",node,str(APP)],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+"\n"+result.stderr)
        self.assertIn("PASS",result.stdout)

if __name__=="__main__":
    unittest.main()
