// Unified maintenance panel: manually authored records and verified emails share
// one entry point; only provenance permits editing original message fields.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(__dirname + "/app.js", "utf8");
const start = source.indexOf("function openCommunicationMaintenance(e) {");
const end = source.indexOf("function openEventForm()", start);
assert(start >= 0 && end > start);
const handlers = new Map();
const modal = {
  className:"", innerHTML:"",
  addEventListener(type, fn) { handlers.set("modal:" + type, fn); },
};
const fields = new Map();
for (const id of ["me_batch","me_intent","me_outcome","me_files",
  "me_products","me_body","me_subject","me_summary","me_contact",
  "me_time","me_time_local","me_note","me_save","me_cancel"]) {
  fields.set("#" + id, {
    value: "",disabled:false,
    addEventListener(type,fn) { handlers.set(id + ":" + type,fn); },
  });
}
const submissions=[];
let refreshed=0;
const ctx = {
  currentCustomer:{name:"Synthetic Buyer",owner_user_id:"usr_test",employee_policy:{can_edit_customer:true}},
  currentSignedActorId:"usr_test",currentId:"CUS-TEST",
  currentContacts:[{id:"CON-TEST",name:"Buyer Test",email:"buyer@example.test"}],
  CH:{email:"邮件",whatsapp:"WhatsApp",other:"其他"},
  parseList:()=>[],
  esc:value=>String(value??"").replace(/&/g,"&amp;")
    .replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"),
  $:selector=>selector==="#modal" ? modal : fields.get(selector),
  patch:async(url,body)=>{submissions.push([url,body]);},
  toast(){},closeModal(){},selectCustomer:async()=>{refreshed+=1;},
};
vm.runInNewContext(source.slice(start,end) +
  "\nthis.openCommunicationMaintenance = openCommunicationMaintenance;",ctx);
async function run() {
  const manual={id:"EVT-MANUAL",source:"signed_manual_private:usr_test:whatsapp",
    channel:"other",direction:"out",body:null,occurred_at_bj:null,
    outcome:"User claims sent",summary:"Draft entry",contact_id:null,
    communication_notes:[]};
  ctx.openCommunicationMaintenance(manual);
  assert.match(modal.innerHTML,/id="me_body"/);
  assert.match(modal.innerHTML,/id="me_contact"/);
  assert.match(modal.innerHTML,/id="me_note"/);
  fields.get("#me_body").value="Actual copied message.";
  fields.get("#me_subject").value="Corrected subject";
  fields.get("#me_summary").value="Updated manual note";
  fields.get("#me_contact").value="CON-TEST";
  fields.get("#me_time").value="2026-11-10T15:12";
  fields.get("#me_time_local").value="2026-11-10T14:12";
  fields.get("#me_note").value="Procurement team mentioned future opportunity";
  await handlers.get("me_save:click")();
  assert.equal(submissions[0][0],"/api/events/EVT-MANUAL/maintenance");
  assert.equal(submissions[0][1].data.body,"Actual copied message.");
  assert.equal(submissions[0][1].data.contact_id,"CON-TEST");
  assert.equal(submissions[0][1].data.occurred_at_bj,"2026-11-10T15:12");
  assert.equal(submissions[0][1].note,"Procurement team mentioned future opportunity");
  assert(!("status" in submissions[0][1].data));

  // Same panel on an actual saved email: immutable original text, editable note.
  fields.get("#me_note").value="Correction: buyer contact was reassigned";
  ctx.openCommunicationMaintenance({
    id:"EVT-MAIL",channel:"email",source:"Mailbox delivery receipt",
    direction:"out",subject:"Old real mail",body:"Original audited email content",
    occurred_at_bj:"2026-11-10 12:00:00",
    communication_notes:[{body:"Prior business note",created_at:"2026-11-10 15:00:00"}],
  });
  assert.match(modal.innerHTML,/原始消息正文/);
  assert.match(modal.innerHTML,/readonly rows="6"/);
  assert.match(modal.innerHTML,/Prior business note/);
  assert.doesNotMatch(modal.innerHTML,/id="me_body"/);
  assert.match(modal.innerHTML,/id="me_note"/);
  await handlers.get("me_save:click")();
  assert.equal(submissions[1][0],"/api/events/EVT-MAIL/maintenance");
  assert.equal(Object.keys(submissions[1][1].data).length,0);
  assert.equal(submissions[1][1].note,"Correction: buyer contact was reassigned");
  assert(refreshed>=2);

  // A customer owned by someone else is view only.
  ctx.currentCustomer.owner_user_id="usr_other";
  ctx.openCommunicationMaintenance({
    id:"EVT-OTHER",channel:"email",source:"Imported mailbox",
    direction:"out",body:"Source-backed message"});
  assert.doesNotMatch(modal.innerHTML,/id="me_save"/);
  assert.doesNotMatch(modal.innerHTML,/id="me_note"/);
  console.log("unified communication maintenance UI: OK");
}
run().catch(e=>{console.error(e);process.exitCode=1;});
