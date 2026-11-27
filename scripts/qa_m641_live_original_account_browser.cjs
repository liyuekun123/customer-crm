// Read-only browser check of the ONE formal 4181 -> 4180 CRM, both employees.
// Receives two very short-lived HMAC test cookies over STDIN (never logged).
// No real customer edit, no POST, no approval, no SMTP or acquisition actions.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {chromium}=require('playwright');

(async()=>{
  const {alex,iris}=JSON.parse(fs.readFileSync(0,'utf8'));
  if(!alex || !iris)throw Error('Read-only test sessions are required');
  const browser=await chromium.launch({channel:'chrome',headless:true});
  const original='http://127.0.0.1:4181';
  try {
    for(const [username,token,kind] of [
      ['alexli',alex,'admin'],['iris@lanjingchemical.com',iris,'sales']
    ]) {
      const context=await browser.newContext({serviceWorkers:'block'});
      await context.addCookies([{name:'luoke_crm_session',value:token,
          domain:'127.0.0.1',path:'/',httpOnly:true,secure:true,sameSite:'Lax'}]);
      const page=await context.newPage();
      const unexpected=[];
      page.on('pageerror',e=>unexpected.push(e.message));
      page.on('request',r=>{
        if(!['GET','HEAD','OPTIONS'].includes(r.method()))
          unexpected.push('Unexpected background write method: '+r.method());
      });
      const resp=await page.goto(original+'/?view=customers',
        {waitUntil:'domcontentloaded',timeout:20000});
      assert.equal(resp.status(),200);
      const identity=page.locator('#sessionIdentity');
      await identity.waitFor({state:'visible',timeout:12000});
      assert.match(await identity.getAttribute('title'),
        new RegExp('当前账号：'+username));
      assert.match(await identity.innerText(),
        kind==='admin'?/管理员/:/业务员/);
      assert(await page.locator('#sessionLogout').isVisible());
      assert.equal(await page.locator('#sessionLogout').getAttribute('href'),'/_auth/logout');
      await page.locator('.tab[data-view="approvals"]').click();
      assert(await page.locator('#view-approvals.active').count());
      await page.locator('.tab[data-view="customers"]').click();
      assert(await page.locator('#view-customers.active').count());
      await page.locator('.tab[data-view="tools"]').click();
      assert(await page.locator('#view-tools.active').count());
      assert.equal(unexpected.length,0,JSON.stringify(unexpected.slice(0,4)));
      console.log(username+': original header identity, logout, approvals, customers, tools: PASS');
      await context.close();
    }
  } finally{await browser.close();}
})().catch(e=>{console.error(e.message);process.exit(1)});
