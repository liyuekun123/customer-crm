// Offline DOM fixture executing the actual priority handlers in app.js.
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const source=fs.readFileSync(__dirname+"/app.js","utf8");
const start=source.indexOf("  const syncPriority=()=>{");
const end=source.indexOf('  $("#saveProfilePriority").onclick=',start);
assert(start>=0&&end>start);
const profiles=[{id:"codex",name:"Codex",configured:true},{id:"agnes",name:"Agnes",configured:true},{id:"third",name:"Third",configured:true}];
const rows=profiles.map((p,i)=>{
  const elements={};
  for(const name of ["rank","up","down","participate"]){
    const el={disabled:false,textContent:"",dataset:{profileUp:String(i),profileDown:String(i),profileParticipate:String(i)}};
    elements["[data-profile-"+name+"]"]=el;
  }
  return {i,querySelector(sel){return elements[sel];}};
});
let order=[...rows];
const list={querySelector(sel){return rows[Number(sel.match(/"(\d+)"/)[1])];},appendChild(row){order=order.filter(x=>x!==row);order.push(row);}};
const summary={},save={};
const ctx={profiles,initialPriority:["codex","agnes"],priorityOrder:["codex","agnes"],profileSet:{automatic_failover:true},
  $:s=>({"#profilePriorityList":list,"#profilePrioritySummary":summary,"#saveProfilePriority":save}[s]),
  body:{querySelectorAll:s=>rows.map(r=>r.querySelector(s))}};
vm.runInNewContext(source.slice(start,end),ctx);
function rank(i){return rows[i].querySelector("[data-profile-rank]").textContent;}
function button(i,name){return rows[i].querySelector("[data-profile-"+name+"]");}
function ids(){return order.map(r=>profiles[r.i].id);}
function click(i,name){const b=button(i,name);assert(!b.disabled);b.onclick();}
assert.equal(rank(0),"第 1 优先");assert(button(0,"up").disabled);
assert(button(1,"down").disabled);assert(button(2,"up").disabled);assert(save.disabled);
click(1,"up");assert.deepEqual(ids(),["agnes","codex","third"]);assert.equal(rank(1),"第 1 优先");assert(!save.disabled);assert(summary.textContent.includes("尚未保存"));
click(1,"down");assert.deepEqual(ids(),["codex","agnes","third"]);assert(save.disabled);
click(2,"participate");assert.equal(rank(2),"第 3 优先");click(2,"up");assert.deepEqual(ids(),["codex","third","agnes"]);assert.equal(rank(2),"第 2 优先");
click(0,"participate");assert.equal(rank(0),"不参与");assert.deepEqual(ids(),["third","agnes","codex"]);
click(1,"participate");assert(button(2,"participate").disabled);assert(button(2,"up").disabled);assert(button(2,"down").disabled);
assert(!source.includes("data-profile-priority=\""));
console.log("PASS: adjacent swap, reordering, boundaries, join/remove, one required, dirty state");
