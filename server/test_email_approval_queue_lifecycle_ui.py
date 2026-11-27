"""Approval queue lifecycle presentation tests: no real mail or customer writes."""
import pathlib
import subprocess
import unittest


APP = pathlib.Path(__file__).resolve().parent.parent / "web" / "app.js"
CSS = pathlib.Path(__file__).resolve().parent.parent / "web" / "styles.css"


class ApprovalQueueLifecycleUiTests(unittest.TestCase):
    def test_approval_moves_to_visible_next_action_without_sending(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const begin = source.indexOf('function revealApprovedEmailNextAction(body, emailId) {');
const end = source.indexOf('\nlet approvalsRenderBusy', begin);
if (begin < 0 || end < 0) throw Error('approved-action locator missing');
const reveal = vm.runInNewContext('(' + source.slice(begin, end).trim() + ')',
  {CSS:{escape:value=>String(value)}});
const events = [];
const classes = {add:name=>events.push('class:'+name)};
const schedule = {disabled:false,classList:classes,
  focus:options=>events.push('focus:'+options.preventScroll),
  scrollIntoView:options=>events.push('scroll:'+options.block)};
const card = {classList:classes,
  querySelector:selector=>selector==='[data-approval-schedule]'?schedule:null,
  scrollIntoView:()=>events.push('wrong-card-scroll')};
const body = {querySelector:selector=>selector==='[data-approval-card="EML-FAKE"]'?card:null};
if (!reveal(body,'EML-FAKE')) throw Error('did not locate schedule action');
if (!events.includes('scroll:center') || !events.includes('focus:true'))
  throw Error('did not center and focus the scheduling button');
if (events.includes('wrong-card-scroll')) throw Error('scrolled to card instead of action');
events.length=0;
const expired = {disabled:true};
const reschedule = {disabled:false,classList:classes,
  focus:()=>events.push('reschedule-focus'),
  scrollIntoView:()=>events.push('reschedule-scroll')};
const expiredCard = {classList:classes,
  querySelector:s=>s==='[data-approval-schedule]'?expired:
    (s==='[data-approval-reschedule]'?reschedule:null)};
const expiredBody = {querySelector:()=>expiredCard};
if (!reveal(expiredBody,'EML-FAKE') || !events.includes('reschedule-scroll'))
  throw Error('expired email did not reveal time correction');
if (reveal({querySelector:()=>null},'EML-MISSING'))
  throw Error('unknown email should not scroll anywhere');
console.log('PASS approved email focuses next manual action');
"""
        result = subprocess.run(["node", "-e", script, str(APP)],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout+"\n"+result.stderr)
        self.assertIn("PASS", result.stdout)
        js = APP.read_text(encoding="utf-8")
        self.assertIn("approvalsNextActionToReveal = anchorId", js)
        self.assertIn("{ revealApprovedAction: approvedSuccessfully }", js)
        self.assertIn("refreshApprovalsAfterAction(m.id, { revealApprovedAction: true })", js)

    def test_real_uncertain_is_attention_and_finished_tests_audit_only(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const text = fs.readFileSync(process.argv[1], 'utf8');
const begin = text.indexOf('function classifyDeliveryReviewItems(items) {');
const end = text.indexOf('\n// Approval moves an email', begin);
if (begin < 0 || end <= begin) throw Error('lifecycle function missing');
const fn = vm.runInNewContext('(' + text.slice(begin,end).trim() + ')');
const data = [
  {id:'EML-0373',status:'delivery_unconfirmed',customer_name:'test',
   subject:'CRM 4193 End-to-End Test #3 — Scheduled Delivery'},
  {id:'EML-0371',status:'delivery_unconfirmed',customer_name:'test',subject:'test'},
  {id:'EML-0367',status:'delivery_unconfirmed',customer_name:'Kenpoly Manufacturers Limited'},
  {id:'EML-0368',status:'delivery_unconfirmed',customer_name:'Lanya Chem Industries'},
  {id:'EML-0362',status:'delivery_unconfirmed',customer_name:'SOLTEX'},
  {id:'EML-0329',status:'delivery_unconfirmed',customer_name:'STAVIAN'},
  {id:'EML-0051',status:'delivery_unconfirmed',customer_name:'Indo SA'},
  {id:'EML-0009',status:'delivery_unconfirmed',customer_name:'MAXSUN'},
  {id:'EML-0223',status:'sent',customer_name:'Ordinary sent'},
  {id:'EML-PROD',status:'delivery_unconfirmed',customer_name:'Real customer',
   subject:'CRM 4193 End-to-End Test #3 — Scheduled Delivery'},
];
let result = fn(data);
if (result.auditOnly.map(x=>x.id).join(',') !== 'EML-0373,EML-0371') throw Error('synthetic tests not archived');
if (result.actionable.length !== 7) throw Error('real uncertain hidden or test mixed: '+result.actionable.length);
if (!result.actionable.some(x=>x.id==='EML-0367')) throw Error('Kenpoly lost from warning');
if (!result.actionable.some(x=>x.id==='EML-PROD')) throw Error('real with test-like subject misclassified');
data.push({id:'EML-OLD',status:'delivery_unconfirmed',customer_name:'Already contacted',
 ai_metadata:{delivery_sent_reconciliation:{conclusion:'replacement_sent_confirmed'}}});
result = fn(data);
if (!result.auditOnly.some(x=>x.id==='EML-OLD')) throw Error('confirmed replacement did not exit active queue');
if (result.actionable.length !== 7) throw Error('real pending results changed');
console.log('PASS 4193 test archives, 6 production pending, real lookalike safe, replacement classified');
"""
        result = subprocess.run(
            ["node", "-e", script, str(APP)],
            check=False, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout+"\n"+result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_terminal_and_uncertain_history_are_not_persistent_sections(self):
        js = APP.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        self.assertIn('id="approvalAuditPanel" hidden', js)
        self.assertIn('#approvalAuditPanel[hidden] { display:none !important; }', css)
        self.assertIn('id="openApprovalAudit"', js)
        self.assertIn('id="reviewUncertainDelivery"', js)
        self.assertIn('id="closeApprovalAudit"', js)
        self.assertIn('实际客户投递尚未确认', js)
        self.assertIn('actionableUncertain.map(approvalCardHtml)', js)
        self.assertIn('auditOnlyUncertain.map(approvalCardHtml)', js)
        self.assertIn('terminalFailureHistory.items || []', js)
        self.assertIn('if (auditParent) auditParent.hidden = false;', js)
        self.assertIn('if (auditPanel && openAuditPanel) auditPanel.hidden = false;', js)
        self.assertNotIn('投递待核实 · ${uncertain.length}（已移出定时队列）', js)
        result = subprocess.run(
            ["node", "--check", str(APP)],
            check=False, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
