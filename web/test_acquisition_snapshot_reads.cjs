const assert=require('node:assert/strict');
const {test}=require('node:test');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const s=fs.readFileSync(path.join(__dirname,'app.js'),'utf8');
test('Today and prospective diagnostic reads never fetch live calculation routes',()=>{
 const today=s.slice(s.indexOf('async function renderToday()'),s.indexOf('function renderTodayContent('));
 assert.match(today,/\/api\/daily-acquisition\/today-results/);
 assert.doesNotMatch(today,/\/api\/daily-acquisition\/(?:workbench|commercial-review|report-snapshots|status)/);
 const diag=s.slice(s.indexOf('async function renderProspectAcquisitionDiagnostics()'),s.indexOf('async function renderProspects('));
 assert.match(diag,/api\("\/api\/daily-acquisition\/report-snapshots"\)/);
 assert.doesNotMatch(diag,/api\("\/api\/daily-acquisition\/(?:workbench|status|quality-conversion|source-quality|development-readiness)"\)/);
 assert.match(diag,/r\.status==="stale"/);
 assert.match(diag,/r\.status==="missing"/);
 assert.match(diag,/cohort\.data\.windows/);
 // One candidate at approval is still revalidated against the live evidence.
 assert.match(diag,/api\("\/api\/daily-acquisition\/commercial-review\/"\+encodeURIComponent\(id\)\)/);
});
test('category advisory reads only snapshot, missing or stale fails closed',async()=>{
 const code=s.slice(s.indexOf('let categoryReviewReadyCache='),s.indexOf('let prospectRenderSerial='));
 let calls=[],value={reports:{qualification:{status:'ready',data:{ids:['PRO-SYN']}}}};
 const context=vm.createContext({api:async url=>{calls.push(url);return value;},Set,Date});
 vm.runInContext(code,context);
 assert.deepEqual(Array.from(await vm.runInContext('loadCategoryReviewReadyIds()',context)),['PRO-SYN']);
 vm.runInContext('invalidateCategoryReviewReadyCache()',context);
 value={reports:{qualification:{status:'stale',data:{ids:['PRO-SYN']}}}};
 assert.equal((await vm.runInContext('loadCategoryReviewReadyIds()',context)).size,0);
 assert.deepEqual(calls,['/api/daily-acquisition/report-snapshots?kind=qualification','/api/daily-acquisition/report-snapshots?kind=qualification']);
});

test('Today restores saved candidate review and does not call full health or agent report',()=>{
 const today=s.slice(s.indexOf('async function renderToday()'),s.indexOf('function renderTodayContent('));
 assert.match(today,/\/api\/today\/owner-work/);
 assert.doesNotMatch(today,/\/api\/(?:agent-work\/queue|task-work\/overview|orchestrator\/operational-health)/);
 const content=s.slice(s.indexOf('function renderTodayContent('),s.indexOf('let boardCommercialKey'));
 assert.match(content,/review_candidates\.items/);
 assert.match(content,/data-today-category-review/);
 assert.match(content,/openProspectForCategoryReview\(b\.dataset\.todayCategoryReview\)/);
});
