import test from "node:test";
import assert from "node:assert/strict";
import worker from "./index.mjs";

const publishSecret="P".repeat(48);
const ingestSecret="I".repeat(48);
const openToken="O".repeat(43);
const clickToken="C".repeat(43);
const hashToken=async token=>[...new Uint8Array(await crypto.subtle.digest(
  "SHA-256",new TextEncoder().encode(token)))].map(x=>x.toString(16).padStart(2,"0")).join("");
function mockD1() {
  const rows=new Map();
  const meta=new Map();
  const db={rows,meta,failWrites:false,prepare(sql){return {
    async run(){
      if(db.failWrites)throw Error("D1 unavailable");
      if(sql.includes("CREATE TABLE IF NOT EXISTS worker_meta"))return {success:true,meta:{changes:0}};
      throw Error("Unmocked unbound SQL: "+sql);
    },
    bind(...args){return {
    async run(){
      if(db.failWrites)throw Error("D1 unavailable");
      if(sql.includes("INSERT INTO worker_meta")){
        const [k,v,updated_at_utc]=args;
        meta.set(k,{key:k,value:v,updated_at_utc});
      }else if(sql.includes("INSERT OR IGNORE")){
        const [event_id,token_hash,kind,observed_at_utc,method,bot_suspected,captured_at_utc]=args;
        if(!rows.has(event_id))rows.set(event_id,{event_id,token_hash,kind,observed_at_utc,
          method,bot_suspected,captured_at_utc,sync_status:"pending",attempt_count:0,next_retry_at:0});
      }else if(sql.includes("SET sync_status='synced'")){
        const [synced_at_utc,event_id]=args;
        const row=rows.get(event_id);if(row&&row.sync_status!=="synced")
          Object.assign(row,{sync_status:"synced",synced_at_utc,last_error_code:null});
      }else if(sql.includes("SET sync_status='failed'")){
        const [attempt_count,next_retry_at,last_error_code,event_id]=args;
        const row=rows.get(event_id);if(row&&row.sync_status!=="synced")
          Object.assign(row,{sync_status:"failed",attempt_count,next_retry_at,last_error_code});
       }else if(sql.includes("DELETE FROM engagement_events")) {
         const [before,limit]=args;
         const expired=[...rows.values()].filter(r=>r.sync_status==="synced"&&
           r.synced_at_utc<before).sort((a,b)=>a.synced_at_utc.localeCompare(b.synced_at_utc))
           .slice(0,limit);
         for(const row of expired)rows.delete(row.event_id);
         return {success:true,meta:{changes:expired.length}};
       }else throw Error("Unmocked SQL: "+sql);
       return {success:true,meta:{changes:1}};
    },
    async first(){
      if(sql.includes("FROM worker_meta WHERE key=?")){
        const row=meta.get(args[0]);
        return row?{value:row.value}:null;
      }
      throw Error("Unexpected bound first: "+sql);
    },
    async all(){if(!sql.includes("next_retry_at<=?"))throw Error("Unexpected select");
      return {results:[...rows.values()].filter(r=>r.sync_status!=="synced"&&
        r.next_retry_at<=args[0]).sort((a,b)=>a.observed_at_utc.localeCompare(b.observed_at_utc))
        .slice(0,args[1])};},
  };},
  async all(){if(!sql.includes("GROUP BY sync_status"))throw Error("Unexpected aggregate");
    const counts={};for(const r of rows.values())counts[r.sync_status]=(counts[r.sync_status]||0)+1;
    return {results:Object.entries(counts).map(([sync_status,amount])=>({sync_status,amount}))};},
  async first(){
    if(sql.includes("oldest_utc")) {
      const outstanding=[...rows.values()].filter(r=>r.sync_status!=="synced");
      return {outstanding:outstanding.length,oldest_utc:outstanding.map(r=>r.observed_at_utc).sort()[0]||null,
        failures:outstanding.filter(r=>r.sync_status==="failed").length};
    }
    if(!sql.includes("oldest_pending_utc"))throw Error("Unexpected first");
    const outstanding=[...rows.values()].filter(r=>r.sync_status!=="synced").map(r=>r.observed_at_utc);
    const synced=[...rows.values()].map(r=>r.synced_at_utc).filter(Boolean);
    return {oldest_pending_utc:outstanding.sort()[0]||null,last_synced_utc:synced.sort().at(-1)||null};}
  };}};
  return db;
}
function env() {
  const records=new Map(),events=[];
  const stats={kvPuts:0,kvGets:0};
  return {PUBLISH_SECRET:publishSecret,INGEST_SECRET:ingestSecret,
    CRM_INGEST_URL:"https://crm.lanjingchemical.com/track/internal/ingest",
    ENGAGEMENT_LEDGER:mockD1(),
    TRACKING_ROUTES:{
      get:async k=>{stats.kvGets++;return records.get(k)||null;},
      put:async(k,v)=>{stats.kvPuts++;records.set(k,v);}},
    EVENT_QUEUE:{send:async v=>{events.push(v);}},
    records,events,stats};
}
async function signature(secret,stamp,body) {
  const key=await crypto.subtle.importKey("raw",new TextEncoder().encode(secret),
    {name:"HMAC",hash:"SHA-256"},false,["sign"]);
  const result=await crypto.subtle.sign("HMAC",key,new TextEncoder().encode(stamp+"."+body));
  return [...new Uint8Array(result)].map(b=>b.toString(16).padStart(2,"0")).join("");
}
async function signed(url,body,secret=publishSecret) {
  const raw=JSON.stringify(body),stamp=String(Math.floor(Date.now()/1000));
  const sig=await signature(secret,stamp,raw);
  return new Request(url,{method:"POST",body:raw,headers:{
    "X-Engagement-Timestamp":stamp,"X-Engagement-Signature":sig}});
}
const context=()=>{const waiting=[];return {waitUntil:p=>waiting.push(p),waiting};};

test("publish, pixel and click with low-confidence asynchronous observations",async()=>{
  const e=env(),expires=Math.floor(Date.now()/1000)+3600;
  const routes=[
    {token:openToken,kind:"open",destination:null,collect_until:expires},
    {token:clickToken,kind:"click",destination:"https://lanjingchemical.com/products/hals-944/",collect_until:expires}
  ];
  const published=await worker.fetch(await signed("https://track.lanjingchemical.com/admin/routes",{routes}),e,context());
  assert.equal(published.status,200);
  assert.equal((await published.json()).published,2);
  const ctx=context();
  const pixel=await worker.fetch(new Request("https://track.lanjingchemical.com/o/"+openToken),e,ctx);
  assert.equal(pixel.status,200);
  assert.equal(pixel.headers.get("content-type"),"image/gif");
  assert.ok((await pixel.arrayBuffer()).byteLength>0);
  const click=await worker.fetch(new Request("https://track.lanjingchemical.com/c/"+clickToken),e,ctx);
  assert.equal(click.status,302);
  assert.equal(click.headers.get("location"),"https://lanjingchemical.com/products/hals-944/");
  await Promise.all(ctx.waiting);
  assert.equal(e.events.length,2);
  assert.equal(e.events[1].kind,"click");
  assert.equal(e.events[1].bot_suspected,false);
  assert.equal(e.events[0].token_hash,await hashToken(openToken));
  assert.equal(e.events[0].token,undefined);
});

test("no open redirects, unsigned registry updates or leaked external URLs",async()=>{
  const e=env(),expires=Math.floor(Date.now()/1000)+3600;
  const bad={routes:[{token:clickToken,kind:"click",
    destination:"https://attacker.example/steal",collect_until:expires}]};
  assert.equal((await worker.fetch(await signed("https://track.lanjingchemical.com/admin/routes",bad),e,context())).status,422);
  assert.equal(e.records.size,0);
  assert.equal((await worker.fetch(await signed("https://track.lanjingchemical.com/admin/routes",bad,"bad-secret"),
    e,context())).status,401);
  assert.equal((await worker.fetch(new Request("https://track.lanjingchemical.com/c/"+clickToken),e,context())).status,404);
});

test("revocation stops observations but preserves previously emailed links",async()=>{
  const e=env(),expires=Math.floor(Date.now()/1000)+3600;
  await worker.fetch(await signed("https://track.lanjingchemical.com/admin/routes",{
    routes:[{token:clickToken,kind:"click",destination:"https://lanjingchemical.com/catalogue/",collect_until:expires}]
  }),e,context());
  const stopped=await worker.fetch(await signed("https://track.lanjingchemical.com/admin/revoke",{
    tokens:[clickToken]}),e,context());
  assert.equal(stopped.status,200);
  const ctx=context();
  const click=await worker.fetch(new Request("https://track.lanjingchemical.com/c/"+clickToken),e,ctx);
  assert.equal(click.status,302);
  await Promise.all(ctx.waiting);
  assert.equal(e.events.length,0);
});

test("queue persists to D1 once even when Mac CRM is offline",async()=>{
  const e=env(),event={event_id:"E".repeat(32),kind:"open",token_hash:await hashToken(openToken),
    occurred_at_utc:new Date().toISOString(),method:"GET",bot_suspected:true};
  const previous=globalThis.fetch;
  try{
    globalThis.fetch=async()=>new Response("mac sleeping",{status:503});
    const ack=[];const message={body:event,ack:()=>ack.push(1),retry:()=>{throw Error("unexpected retry");}};
    await worker.queue({messages:[message,message]},e);
    assert.equal(ack.length,2);
    assert.equal(e.ENGAGEMENT_LEDGER.rows.size,1);
    await worker.scheduled({},e);
    const row=e.ENGAGEMENT_LEDGER.rows.get(event.event_id);
    assert.equal(row.sync_status,"failed");
    assert.equal(row.attempt_count,1);
    assert.equal(row.last_error_code,"http_503");
    // A 503 from CRM never causes the Queue event to disappear from D1.
    assert.equal(e.ENGAGEMENT_LEDGER.rows.size,1);
  }finally{globalThis.fetch=previous;}
});

test("after Mac recovers, signed hash-only replay marks synced exactly once",async()=>{
  const e=env(),event={event_id:"F".repeat(32),kind:"click",token_hash:await hashToken(clickToken),
    occurred_at_utc:new Date().toISOString(),method:"GET",bot_suspected:false};
  await worker.queue({messages:[{body:event,ack:()=>{}}]},e);
  const previous=globalThis.fetch;let calls=0;
  try{
    globalThis.fetch=async(url,opts)=>{
      calls++;assert.equal(url,e.CRM_INGEST_URL);
      const when=opts.headers["X-Engagement-Timestamp"];
      assert.equal(opts.headers["X-Engagement-Signature"],
        await signature(ingestSecret,when,opts.body));
      const body=JSON.parse(opts.body);
      assert.equal(body.token_hash,event.token_hash);
      assert.equal(body.token,undefined);
      return Response.json({ok:true,accepted:true,duplicate:calls>1});
    };
    await worker.scheduled({},e);
    assert.equal(e.ENGAGEMENT_LEDGER.rows.get(event.event_id).sync_status,"synced");
    await worker.scheduled({},e);
    assert.equal(calls,1);
  }finally{globalThis.fetch=previous;}
});

test("queue D1 outage retries; producer falls back to D1 on Queue outage",async()=>{
  const e=env(),event={event_id:"G".repeat(32),kind:"open",token_hash:await hashToken(openToken),
    occurred_at_utc:new Date().toISOString(),method:"GET",bot_suspected:false};
  e.ENGAGEMENT_LEDGER.failWrites=true;
  const retries=[];
  await worker.queue({messages:[{body:event,ack:()=>{throw Error("unexpected ack");},
    retry:opts=>retries.push(opts),attempts:2}]},e);
  assert.equal(retries.length,1);
  assert.equal(retries[0].delaySeconds,120);
  e.ENGAGEMENT_LEDGER.failWrites=false;
  e.EVENT_QUEUE.send=async()=>{throw Error("Queue unavailable");};
  const expires=Math.floor(Date.now()/1000)+3600;
  await worker.fetch(await signed("https://track.lanjingchemical.com/admin/routes",{
    routes:[{token:openToken,kind:"open",destination:null,collect_until:expires}]
  }),e,context());
  const pixel=await worker.fetch(new Request("https://track.lanjingchemical.com/o/"+openToken),e,context());
  assert.equal(pixel.status,200);
  assert.equal(e.ENGAGEMENT_LEDGER.rows.size,1);
});

test("pre-migration queued payloads are hash-normalized without losing events",async()=>{
  const e=env();const ack=[];
  const event={event_id:"L".repeat(32),kind:"open",token:openToken,
    occurred_at_utc:new Date().toISOString(),method:"GET",bot_suspected:false};
  await worker.queue({messages:[{body:event,ack:()=>ack.push(1)}]},e);
  assert.equal(ack.length,1);
  const saved=e.ENGAGEMENT_LEDGER.rows.get(event.event_id);
  assert.equal(saved.token_hash,await hashToken(openToken));
  assert.equal(saved.token,undefined);
});

test("signed sync status excludes unrelated unauthenticated readers",async()=>{
  const e=env();const url="https://track.lanjingchemical.com/admin/sync-status";
  assert.equal((await worker.fetch(new Request(url),e,context())).status,401);
  const stamp=String(Math.floor(Date.now()/1000));
  const sig=await signature(publishSecret,stamp,"");
  const result=await worker.fetch(new Request(url,{headers:{
    "X-Engagement-Timestamp":stamp,"X-Engagement-Signature":sig}}),e,context());
  assert.equal(result.status,200);
  const status=await result.json();
  assert.equal(status.oldest_pending_utc,null);
  assert.deepEqual(status.health,{state:"unverified",oldest_unsynced_age_seconds:null,
    outstanding:0,cron_state:"unknown",last_cron_utc:null,cron_age_seconds:null});
});

test("backlog severity is based on oldest unsynced age, not misleading request count",async()=>{
  const e=env();const url="https://track.lanjingchemical.com/admin/sync-status";
  e.ENGAGEMENT_LEDGER.rows.set("stale",{event_id:"stale",sync_status:"failed",
    observed_at_utc:new Date(Date.now()-5*3600*1000).toISOString()});
  const stamp=String(Math.floor(Date.now()/1000));
  const sig=await signature(publishSecret,stamp,"");
  const result=await worker.fetch(new Request(url,{headers:{
    "X-Engagement-Timestamp":stamp,"X-Engagement-Signature":sig}}),e,context());
  const status=await result.json();
  assert.equal(status.health.state,"critical");
  assert.equal(status.health.outstanding,1);
  assert.ok(status.health.oldest_unsynced_age_seconds>=5*3600-5);
});

test("synced event retention is disabled until explicitly configured and never erases backlog",async()=>{
  const e=env();const db=e.ENGAGEMENT_LEDGER;
  const daysAgo=n=>new Date(Date.now()-n*86400000).toISOString();
  db.rows.set("old_synced",{event_id:"old_synced",sync_status:"synced",
    observed_at_utc:daysAgo(111),synced_at_utc:daysAgo(101)});
  db.rows.set("recent_synced",{event_id:"recent_synced",sync_status:"synced",
    observed_at_utc:daysAgo(22),synced_at_utc:daysAgo(20)});
  db.rows.set("old_unsynced",{event_id:"old_unsynced",sync_status:"failed",
    observed_at_utc:daysAgo(111),next_retry_at:Math.floor(Date.now()/1000)+86400,
    attempt_count:3});
  await worker.scheduled({},e);
  assert.equal(db.rows.size,3);
  e.ENGAGEMENT_SYNCED_RETENTION_DAYS="7"; // invalid, below the floor
  await worker.scheduled({},e);
  assert.equal(db.rows.size,3);
  e.ENGAGEMENT_SYNCED_RETENTION_DAYS="90";
  await worker.scheduled({},e);
  assert.equal(db.rows.has("old_synced"),false);
  assert.equal(db.rows.has("recent_synced"),true);
  assert.equal(db.rows.has("old_unsynced"),true);
});

test("cron heartbeat writes to D1 with zero KV writes and detects stopped scheduler",async()=>{
  const e=env(),url="https://track.lanjingchemical.com/admin/sync-status";
  const read=async()=>{
    const stamp=String(Math.floor(Date.now()/1000));
    return (await worker.fetch(new Request(url,{headers:{
      "X-Engagement-Timestamp":stamp,
      "X-Engagement-Signature":await signature(publishSecret,stamp,"")}}),e,context())).json();
  };
  await worker.scheduled({},e);
  assert.equal(e.stats.kvPuts,0,"scheduled cron must never burn KV write quota");
  assert.ok(e.ENGAGEMENT_LEDGER.meta.has("__engagement_last_cron_utc"));
  let status=await read();
  assert.equal(status.health.state,"healthy");
  assert.equal(status.health.cron_state,"running");
  assert.ok(status.health.last_cron_utc);
  e.ENGAGEMENT_LEDGER.meta.set("__engagement_last_cron_utc",{
    key:"__engagement_last_cron_utc",
    value:new Date(Date.now()-20*60*1000).toISOString(),
    updated_at_utc:new Date().toISOString(),
  });
  status=await read();
  assert.equal(status.health.cron_state,"stale");
  assert.equal(status.health.state,"critical");
  assert.equal(status.health.outstanding,0);
});

test("idempotent route publish and revoke skip redundant KV writes",async()=>{
  const e=env(),expires=Math.floor(Date.now()/1000)+3600;
  const payload={routes:[{token:openToken,kind:"open",destination:null,collect_until:expires}]};
  assert.equal((await worker.fetch(await signed("https://track.lanjingchemical.com/admin/routes",payload),e,context())).status,200);
  assert.equal(e.stats.kvPuts,1);
  // Repeating identical publish must not trigger a second KV put
  assert.equal((await worker.fetch(await signed("https://track.lanjingchemical.com/admin/routes",payload),e,context())).status,200);
  assert.equal(e.stats.kvPuts,1);
  // First revoke updates KV; second revoke skips redundant KV put
  assert.equal((await worker.fetch(await signed("https://track.lanjingchemical.com/admin/revoke",{tokens:[openToken]}),e,context())).status,200);
  assert.equal(e.stats.kvPuts,2);
  assert.equal((await worker.fetch(await signed("https://track.lanjingchemical.com/admin/revoke",{tokens:[openToken]}),e,context())).status,200);
  assert.equal(e.stats.kvPuts,2);
});

test("self-ignore cookie suppresses operator opens and clicks while serving pixel and redirect",async()=>{
  const e=env(),openTok="S".repeat(42),clickTok="T".repeat(42);
  e.records.set(openTok,JSON.stringify({kind:"open",destination:null,collect_until:Math.floor(Date.now()/1000)+3600,collect:true}));
  e.records.set(clickTok,JSON.stringify({kind:"click",destination:"https://lanjingchemical.com/products/ao-1010",collect_until:Math.floor(Date.now()/1000)+3600,collect:true}));
  const enable=await worker.fetch(new Request("https://track.lanjingchemical.com/self-ignore?action=on"),e,context());
  assert.equal(enable.status,200);
  const setCookie=enable.headers.get("set-cookie")||"";
  assert.match(setCookie,/lj_self_ignore=1.*SameSite=None/i);
  const pixel=await worker.fetch(new Request("https://track.lanjingchemical.com/o/"+openTok,{headers:{cookie:"lj_self_ignore=1"}}),e,context());
  assert.equal(pixel.status,200);
  assert.equal(pixel.headers.get("content-type"),"image/gif");
  const click=await worker.fetch(new Request("https://track.lanjingchemical.com/c/"+clickTok,{headers:{cookie:"lj_self_ignore=1"}}),e,context());
  assert.equal(click.status,302);
  assert.equal(click.headers.get("location"),"https://lanjingchemical.com/products/ao-1010");
  assert.equal(e.events.length,0);
  const normal=await worker.fetch(new Request("https://track.lanjingchemical.com/o/"+openTok),e,context());
  assert.equal(normal.status,200);
  assert.equal(e.events.length,1);
});
