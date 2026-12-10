// Lanjing opt-in email engagement edge. Cloudflare Worker + KV + Queue.
// No CRM credentials, mail sending, or customer identity data are exposed here.
const PIXEL = Uint8Array.from(atob("R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs="), c => c.charCodeAt(0));
const JSON_HEADERS = {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"};
const TOKEN = /^[A-Za-z0-9_-]{30,100}$/;
const TOKEN_HASH = /^[a-f0-9]{64}$/;
const MAX_SYNC_BATCH = 100;
const MAX_SYNC_DELAY_SECONDS = 3600;
const MAX_RETENTION_BATCH = 100;
const CRON_HEARTBEAT_KEY = "__engagement_last_cron_utc";
const CRON_STALE_SECONDS = 15 * 60; // Three missed five-minute ticks.

function headers(contentType) {
  return {"content-type": contentType, "cache-control": "no-store", "x-content-type-options": "nosniff"};
}
function validDestination(input) {
  try {
    const u = new URL(input);
    const path = u.pathname.toLowerCase();
    return u.protocol === "https:" && !u.username && !u.password &&
      (u.hostname === "lanjingchemical.com" || u.hostname === "www.lanjingchemical.com") &&
      (u.port === "" || u.port === "443") && !/unsubscribe|privacy|login|payment|checkout/.test(path) &&
      !u.search && !u.hash &&
      (/^\/(product|products|catalogue|catalog|downloads?)\b/.test(path) ||
       /\.(pdf)$/.test(path));
  } catch { return false; }
}
async function digestHex(secret, value) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
    {name:"HMAC",hash:"SHA-256"}, false, ["sign"]);
  const signature = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(value));
  return [...new Uint8Array(signature)].map(b=>b.toString(16).padStart(2,"0")).join("");
}
async function tokenHash(token) {
  const digest = await crypto.subtle.digest("SHA-256",new TextEncoder().encode(token));
  return [...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,"0")).join("");
}
function normalizeEvent(event) {
  if(!event || !/^[A-Za-z0-9_-]{8,100}$/.test(String(event.event_id||"")) ||
     !TOKEN_HASH.test(String(event.token_hash||"")) ||
     !["open","click"].includes(event.kind) ||
     !["GET","HEAD"].includes(event.method) ||
     !Number.isFinite(Date.parse(event.occurred_at_utc)))
    throw new Error("Invalid engagement event");
  return {event_id:event.event_id,token_hash:event.token_hash,kind:event.kind,
    occurred_at_utc:event.occurred_at_utc,method:event.method,
    bot_suspected:!!event.bot_suspected};
}
async function persistEvent(event,env) {
  if(!env.ENGAGEMENT_LEDGER)throw new Error("D1 ledger binding unavailable");
  const e=normalizeEvent(event);
  await env.ENGAGEMENT_LEDGER.prepare(
    `INSERT OR IGNORE INTO engagement_events
       (event_id,token_hash,kind,observed_at_utc,method,bot_suspected,captured_at_utc)
     VALUES(?,?,?,?,?,?,?)`
  ).bind(e.event_id,e.token_hash,e.kind,e.occurred_at_utc,e.method,
    Number(e.bot_suspected),new Date().toISOString()).run();
}
async function captureEvent(event,env) {
  try {
    if(!env.EVENT_QUEUE)throw new Error("Queue producer unavailable");
    await env.EVENT_QUEUE.send(event);
  } catch(error) {
    console.error("ENGAGEMENT_QUEUE_SEND_FAILED",String(error?.message||error));
    try { await persistEvent(event,env); }
    catch(fallbackError) {
      console.error("ENGAGEMENT_CAPTURE_NOT_PERSISTED",event.event_id,
        String(fallbackError?.message||fallbackError));
    }
  }
}
function constantTimeHex(a,b) {
  if (typeof a!=="string"||typeof b!=="string"||a.length!==64||b.length!==64)return false;
  let x=0;
  for(let i=0;i<a.length;i++)x|=a.charCodeAt(i)^b.charCodeAt(i);
  return x===0;
}
const SELF_IGNORE_COOKIE = "lj_self_ignore";
function hasSelfIgnoreCookie(req) {
  const raw = req.headers.get("cookie") || "";
  return /(?:^|;\s*)lj_self_ignore=1(?:;|$)/.test(raw);
}
function selfIgnorePage(req, url) {
  if (req.method !== "GET") return new Response("Method not allowed", {status: 405});
  const action = (url.searchParams.get("action") || "").trim().toLowerCase();
  const h = new Headers(headers("text/html; charset=utf-8"));
  let active = hasSelfIgnoreCookie(req);
  if (action === "on") {
    h.append("set-cookie", `${SELF_IGNORE_COOKIE}=1; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=None`);
    active = true;
  } else if (action === "off") {
    h.append("set-cookie", `${SELF_IGNORE_COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=None`);
    active = false;
  }
  const statusText = active
    ? "已开启本机忽略：此浏览器打开邮件（含发件箱/退信/转发）均不计入客户打开或点击。"
    : "未开启本机忽略：此浏览器加载追踪图片会按普通请求记录。";
  const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Lanjing 邮件追踪本机排除</title><style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;max-width:520px;margin:48px auto;padding:0 20px;color:#1f2937;line-height:1.6}h2{margin:0 0 12px}.box{border:1px solid #d1d5db;border-radius:10px;padding:20px;background:#f9fafb}.ok{color:#065f46;font-weight:600}.off{color:#92400e;font-weight:600}.btn{display:inline-block;margin-top:16px;padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600;color:#fff;background:#111827}.btn.off{background:#dc2626}</style></head><body><div class="box"><h2>邮件追踪本机忽略设置</h2><p class="${active ? "ok" : "off"}">${statusText}</p><p>${active ? '<a class="btn off" href="/self-ignore?action=off">关闭本机忽略</a>' : '<a class="btn" href="/self-ignore?action=on">开启本机忽略</a>'}</p></div></body></html>`;
  return new Response(html, {status: 200, headers: h});
}
function isBot(req) {
  const ua=(req.headers.get("user-agent")||"").toLowerCase();
  return req.method==="HEAD"||/scanner|proofpoint|mimecast|barracuda|safelinks|bot\b|crawler|curl\//.test(ua)||
    /prefetch/i.test(req.headers.get("purpose")||req.headers.get("sec-purpose")||"");
}
async function register(req,env) {
  if (!env.TRACKING_ROUTES || !env.PUBLISH_SECRET || env.PUBLISH_SECRET.length<32)
    return new Response("Unavailable",{status:503});
  const timestamp=req.headers.get("X-Engagement-Timestamp")||"";
  const sec=Number(timestamp);
  if(!/^\d{10}$/.test(timestamp)||Math.abs(Date.now()/1000-sec)>300)
    return new Response("Unauthorized",{status:401});
  const raw=await req.text();
  if(raw.length>32768)return new Response("Too large",{status:413});
  const signature=await digestHex(env.PUBLISH_SECRET,timestamp+"."+raw);
  if(!constantTimeHex(req.headers.get("X-Engagement-Signature"),signature))
    return new Response("Unauthorized",{status:401});
  let body;
  try{body=JSON.parse(raw);}catch{return new Response("Invalid JSON",{status:400});}
  if(!Array.isArray(body?.routes)||body.routes.length<1||body.routes.length>100)
    return new Response("Invalid routes",{status:422});
  const entries=[];
  for(const r of body.routes) {
    if(!TOKEN.test(r?.token||"") || !["open","click"].includes(r?.kind) ||
       (r.kind==="click"&&!validDestination(r.destination)) ||
       (r.kind==="open"&&r.destination!==null) ||
       !Number.isInteger(r.collect_until)||r.collect_until<=Math.floor(Date.now()/1000))
      return new Response("Invalid route",{status:422});
    entries.push(r);
  }
  if(new Set(entries.map(x=>x.token)).size!==entries.length)
    return new Response("Duplicate token",{status:422});
  for(const r of entries) {
    // Do not set a 180-day KV TTL: expired tracking must not break an old link.
    const value=JSON.stringify({kind:r.kind,destination:r.destination,
      collect_until:r.collect_until,collect: true});
    const previous=await env.TRACKING_ROUTES.get(r.token);
    if(previous){
      if(previous!==value)return new Response("Conflict",{status:409});
      continue;
    }
    await env.TRACKING_ROUTES.put(r.token,value);
  }
  return new Response(JSON.stringify({ok:true,published:entries.length}),{
    status:200,headers:JSON_HEADERS});
}
async function unregister(req,env) {
  if(!env.TRACKING_ROUTES || !env.PUBLISH_SECRET || env.PUBLISH_SECRET.length<32)
    return new Response("Unavailable",{status:503});
  const timestamp=req.headers.get("X-Engagement-Timestamp")||"";
  if(!/^\d{10}$/.test(timestamp)||Math.abs(Date.now()/1000-Number(timestamp))>300)
    return new Response("Unauthorized",{status:401});
  const raw=await req.text();
  if(raw.length>32768)return new Response("Too large",{status:413});
  const signature=await digestHex(env.PUBLISH_SECRET,timestamp+"."+raw);
  if(!constantTimeHex(req.headers.get("X-Engagement-Signature"),signature))
    return new Response("Unauthorized",{status:401});
  let body;
  try{body=JSON.parse(raw);}catch{return new Response("Invalid JSON",{status:400});}
  if(!Array.isArray(body?.tokens)||body.tokens.length>100||
     body.tokens.some(t=>!TOKEN.test(t)))
    return new Response("Invalid tokens",{status:422});
  for(const token of body.tokens) {
    const rawRoute=await env.TRACKING_ROUTES.get(token);
    if(!rawRoute)continue; // Revocation is idempotent; no broken redirect.
    const route=JSON.parse(rawRoute);
    if(route.collect===false)continue; // Already revoked: avoid redundant KV write.
    route.collect=false;
    await env.TRACKING_ROUTES.put(token,JSON.stringify(route));
  }
  return new Response(JSON.stringify({ok:true,revoked:body.tokens.length}),{
    status:200,headers:JSON_HEADERS});
}
async function publicRequest(req,env,ctx,path) {
  const match=path.match(/^\/(o|c)\/([A-Za-z0-9_-]{30,100})$/);
  if(!match||!["GET","HEAD"].includes(req.method))return new Response("Not found",{status:404});
  const kind=match[1]==="o"?"open":"click",token=match[2];
  const responsePixel=()=>new Response(req.method==="HEAD"?null:PIXEL,{
    status:200,headers:headers("image/gif")});
  let route=null;
  try {
    const raw=await env.TRACKING_ROUTES?.get(token);
    if(raw)route=JSON.parse(raw);
  }catch{}
  if(!route||route.kind!==kind)return kind==="open"?responsePixel():new Response("Not found",{status:404});
  if(kind==="click"&&!validDestination(route.destination))
    return new Response("Unsafe destination",{status:404});
  // A persistence error cannot change the approved redirect destination.
  // Requests carrying the operator's self-ignore cookie never record an open/click.
  if(!hasSelfIgnoreCookie(req)&&route.collect&&Date.now()/1000<route.collect_until&&
     (env.EVENT_QUEUE||env.ENGAGEMENT_LEDGER)) {
    const event={event_id:crypto.randomUUID().replaceAll("-",""),
      token_hash:await tokenHash(token),kind,occurred_at_utc:new Date().toISOString(),
      method:req.method,bot_suspected:isBot(req)};
    await captureEvent(event,env);
  }
  if(kind==="open")return responsePixel();
  return Response.redirect(route.destination,302);
}
async function flushQueue(batch,env) {
  // Queue acknowledgement happens only after an independent D1 commit.
  for(const msg of batch.messages) {
    try {
      let e=msg.body;
      // Drain any pre-ledger messages safely during the cutover.
      if(e && !e.token_hash && TOKEN.test(String(e.token||"")))
        e={...e,token_hash:await tokenHash(e.token)};
      await persistEvent(e,env);
      msg.ack();
    } catch(error) {
      console.error("ENGAGEMENT_D1_WRITE_FAILED",String(error?.message||error));
      msg.retry({delaySeconds:Math.min(MAX_SYNC_DELAY_SECONDS,
        60*2**Math.min(Math.max(Number(msg.attempts||1)-1,0),6))});
    }
  }
}
function pinnedIngestURL(env) {
  if(!env.CRM_INGEST_URL || !env.INGEST_SECRET || env.INGEST_SECRET.length<32)
    throw new Error("Ingest endpoint not commissioned");
  const u=new URL(env.CRM_INGEST_URL);
  if(u.origin!=="https://crm.lanjingchemical.com"||
     u.pathname!=="/track/internal/ingest"||u.search||u.hash)
    throw new Error("Ingest URL is not pinned");
  return env.CRM_INGEST_URL;
}
async function syncPending(env) {
  if(!env.ENGAGEMENT_LEDGER)return;
  const due=Math.floor(Date.now()/1000);
  const pending=await env.ENGAGEMENT_LEDGER.prepare(
    `SELECT event_id,token_hash,kind,observed_at_utc,method,bot_suspected,
            attempt_count FROM engagement_events
      WHERE sync_status IN ('pending','failed') AND next_retry_at<=?
      ORDER BY observed_at_utc,event_id LIMIT ?`
  ).bind(due,MAX_SYNC_BATCH).all();
  for(const row of pending.results||[]) {
    let errorCode="";
    try {
      const url=pinnedIngestURL(env);
      const body=JSON.stringify({event_id:row.event_id,token_hash:row.token_hash,
        kind:row.kind,occurred_at_utc:row.observed_at_utc,
        method:row.method,bot_suspected:!!row.bot_suspected});
    const when=String(Math.floor(Date.now()/1000));
    const signature=await digestHex(env.INGEST_SECRET,when+"."+body);
      const response=await fetch(url,{
      method:"POST",headers:{"content-type":"application/json",
        "user-agent":"LanjingCRM-EngagementConsumer/1.0",
        "X-Engagement-Timestamp":when,"X-Engagement-Signature":signature},
        body,signal:AbortSignal.timeout(6000)});
      if(!response.ok) {
        errorCode="http_"+response.status;
        throw new Error("CRM returned "+response.status);
      }
      const payload=await response.json();
      if(payload.ok!==true||payload.accepted!==true) {
        errorCode="ingest_not_accepted";
        throw new Error("CRM did not accept observation");
      }
      await env.ENGAGEMENT_LEDGER.prepare(
        `UPDATE engagement_events SET sync_status='synced',synced_at_utc=?,
          last_error_code=NULL WHERE event_id=? AND sync_status!='synced'`
      ).bind(new Date().toISOString(),row.event_id).run();
    } catch(error) {
      errorCode=errorCode||(error?.name==="TimeoutError"?"timeout":"network_or_runtime");
      const attempts=Number(row.attempt_count||0)+1;
      const delay=Math.min(MAX_SYNC_DELAY_SECONDS,60*2**Math.min(attempts-1,6));
      await env.ENGAGEMENT_LEDGER.prepare(
        `UPDATE engagement_events SET sync_status='failed',attempt_count=?,
          next_retry_at=?,last_error_code=? WHERE event_id=? AND sync_status!='synced'`
      ).bind(attempts,Math.floor(Date.now()/1000)+delay,errorCode,row.event_id).run();
      console.error("ENGAGEMENT_CRM_SYNC_FAILED",row.event_id,errorCode);
      // During Mac sleep/network outage, avoid sending 99 more failed requests.
      if(errorCode==="timeout"||errorCode==="network_or_runtime"||errorCode.startsWith("http_5"))
        break;
    }
  }
}
async function warnIfStale(env) {
  if(!env.ENGAGEMENT_LEDGER)return;
  const health=await env.ENGAGEMENT_LEDGER.prepare(
    `SELECT COUNT(*) AS outstanding, MIN(observed_at_utc) AS oldest_utc,
            SUM(CASE WHEN sync_status='failed' THEN 1 ELSE 0 END) AS failures
       FROM engagement_events WHERE sync_status IN ('pending','failed')`).first();
  if(!health?.outstanding)return;
  const age=Math.max(0,Math.floor((Date.now()-Date.parse(health.oldest_utc))/1000));
  if(age>=3600)console.error("ENGAGEMENT_BACKLOG_STALE",
    "outstanding="+health.outstanding,"failed="+(health.failures||0),"oldest_seconds="+age);
}
function syncedRetentionDays(env) {
  // An absent or invalid policy is a hard no-op. Production data must never
  // be erased merely because a newly deployed Worker starts running.
  const value=String(env.ENGAGEMENT_SYNCED_RETENTION_DAYS||"").trim();
  if(!/^\d+$/.test(value))return 0;
  const days=Number(value);
  return Number.isSafeInteger(days)&&days>=30&&days<=365?days:0;
}
async function pruneSyncedEvents(env) {
  const days=syncedRetentionDays(env);
  if(!days||!env.ENGAGEMENT_LEDGER)return;
  const before=new Date(Date.now()-days*86400000).toISOString();
  // Pending and failed records are never purged. Limit each cron tick to
  // avoid a long-running D1 operation and preserve audit during an outage.
  const result=await env.ENGAGEMENT_LEDGER.prepare(
    `DELETE FROM engagement_events WHERE event_id IN (
       SELECT event_id FROM engagement_events
       WHERE sync_status='synced' AND synced_at_utc<?
       ORDER BY synced_at_utc,event_id LIMIT ?)`
  ).bind(before,MAX_RETENTION_BATCH).run();
  if(result.meta?.changes)console.log("ENGAGEMENT_SYNCED_RETENTION_PRUNED",
    "count="+result.meta.changes,"retention_days="+days);
}
async function ensureWorkerMetaTable(env) {
  await env.ENGAGEMENT_LEDGER.prepare(
    `CREATE TABLE IF NOT EXISTS worker_meta (
       key TEXT PRIMARY KEY,
       value TEXT NOT NULL,
       updated_at_utc TEXT NOT NULL
     )`
  ).run();
}
async function recordCronHeartbeat(env) {
  if(!env.ENGAGEMENT_LEDGER)throw new Error("Heartbeat D1 binding unavailable");
  const now=new Date().toISOString();
  await ensureWorkerMetaTable(env);
  await env.ENGAGEMENT_LEDGER.prepare(
    `INSERT INTO worker_meta (key, value, updated_at_utc) VALUES (?, ?, ?)
     ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at_utc=excluded.updated_at_utc`
  ).bind(CRON_HEARTBEAT_KEY,now,now).run();
}
async function syncStatus(req,env) {
  if(!env.ENGAGEMENT_LEDGER||!env.PUBLISH_SECRET||env.PUBLISH_SECRET.length<32)
    return new Response("Unavailable",{status:503});
  const stamp=req.headers.get("X-Engagement-Timestamp")||"";
  if(!/^\d{10}$/.test(stamp)||Math.abs(Date.now()/1000-Number(stamp))>300)
    return new Response("Unauthorized",{status:401});
  const expected=await digestHex(env.PUBLISH_SECRET,stamp+".");
  if(!constantTimeHex(req.headers.get("X-Engagement-Signature"),expected))
    return new Response("Unauthorized",{status:401});
  const [counts,oldest]=await Promise.all([
    env.ENGAGEMENT_LEDGER.prepare(
      `SELECT sync_status,COUNT(*) AS amount FROM engagement_events GROUP BY sync_status`).all(),
    env.ENGAGEMENT_LEDGER.prepare(
      `SELECT MIN(CASE WHEN sync_status!='synced' THEN observed_at_utc END) AS oldest_pending_utc,
              MAX(synced_at_utc) AS last_synced_utc FROM engagement_events`).first(),
  ]);
  const amounts=Object.fromEntries((counts.results||[]).map(r=>[r.sync_status,r.amount]));
  const oldestPending=oldest?.oldest_pending_utc||null;
  const age=oldestPending?Math.max(0,Math.floor((Date.now()-Date.parse(oldestPending))/1000)):null;
  const backlogAge=Number.isFinite(age)?age:null;
  let cronLast=null,cronUnavailable=false;
  try {
    await ensureWorkerMetaTable(env);
    const meta=await env.ENGAGEMENT_LEDGER.prepare(
      `SELECT value FROM worker_meta WHERE key=?`
    ).bind(CRON_HEARTBEAT_KEY).first();
    const raw=meta?.value||null;
    if(raw&&Number.isFinite(Date.parse(raw)))cronLast=raw;
  } catch {cronUnavailable=true; }
  if(!cronUnavailable&&cronLast===null&&env.TRACKING_ROUTES) {
    try {
      const legacy=await env.TRACKING_ROUTES.get(CRON_HEARTBEAT_KEY);
      if(legacy&&Number.isFinite(Date.parse(legacy)))cronLast=legacy;
    } catch {}
  }
  const cronAge=cronLast?Math.max(0,Math.floor((Date.now()-Date.parse(cronLast))/1000)):null;
  const cronState=cronUnavailable?"unavailable":cronLast===null?"unknown":
    cronAge>=CRON_STALE_SECONDS?"stale":"running";
  const health=(cronState==="stale"||cronState==="unavailable"||backlogAge>=14400)?"critical":
    backlogAge>=3600?"warning":cronState==="unknown"?"unverified":
    backlogAge===null?"healthy":"catching_up";
  return new Response(JSON.stringify({ok:true,
    counts:amounts,
    health:{state:health,oldest_unsynced_age_seconds:backlogAge,
      outstanding:Number(amounts.pending||0)+Number(amounts.failed||0),
      cron_state:cronState,last_cron_utc:cronLast,
      cron_age_seconds:cronAge},
    oldest_pending_utc:oldestPending,
    last_synced_utc:oldest?.last_synced_utc||null}),
    {headers:JSON_HEADERS});
}
export default {
  async fetch(request,env,ctx) {
    const u=new URL(request.url);
    if(u.pathname==="/admin/routes"&&request.method==="POST")return register(request,env);
    if(u.pathname==="/admin/revoke"&&request.method==="POST")return unregister(request,env);
    if(u.pathname==="/admin/sync-status"&&request.method==="GET")return syncStatus(request,env);
    if(u.pathname==="/self-ignore")return selfIgnorePage(request,u);
    return publicRequest(request,env,ctx,u.pathname);
  },
  async queue(batch,env){await flushQueue(batch,env);},
  async scheduled(_controller,env){
    await syncPending(env);
    await warnIfStale(env);
    await pruneSyncedEvents(env);
    await recordCronHeartbeat(env);
  },
};
