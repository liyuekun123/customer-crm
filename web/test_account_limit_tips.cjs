// Execute the actual tooltip handlers against a small DOM fixture.
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const src=fs.readFileSync(__dirname+"/app.js","utf8");
const section=src.slice(src.indexOf("async function loadAccountLimitPanel()"),src.indexOf("async function loadToolAIProvider()"));
const start=section.indexOf("  const tipButtons=");
const end=section.indexOf("  const explain=",start);
assert(start>=0&&end>start);
const keys=["email","whatsapp","procurement_daily","prospect_daily"];
let focused=null;
const rows=Object.fromEntries(keys.map(k=>["#limitTip-"+k,{hidden:true}]));
const buttons=keys.map(k=>({dataset:{limitTip:k},state:"false",getAttribute(){return this.state},setAttribute(n,v){this.state=v},focus(){focused=k}}));
const close=keys.map(k=>({dataset:{limitTipClose:k}}));
const panel={querySelectorAll(s){return s==="[data-limit-tip]"?buttons:close},querySelector(s){return rows[s]}};
vm.runInNewContext(section.slice(start,end),{panel});
for(let i=0;i<keys.length;i++){
  buttons[i].onclick();
  assert.equal(buttons[i].state,"true");
  assert.equal(rows["#limitTip-"+keys[i]].hidden,false);
  assert.equal(Object.values(rows).filter(r=>!r.hidden).length,1);
}
buttons[3].onclick();assert(Object.values(rows).every(r=>r.hidden));
buttons[2].onclick();close[2].onclick();assert.equal(focused,"procurement_daily");
buttons[0].onclick();panel.onkeydown({key:"Escape",stopPropagation(){}});assert.equal(focused,"email");
assert(Object.values(rows).every(r=>r.hidden));
assert(section.includes("aria-controls=")&&section.includes("colspan=\"3\""));
assert(section.includes("Prospect Research V2 / Contact V2"));
console.log("PASS: four tips, click toggles, single panel, close, Escape, accessible labels and scope boundary");
