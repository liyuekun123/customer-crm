// Read-only Chrome contract: both staff share original 4181 UI; only Iris
// sees her personal mailbox readiness. A short-lived signed cookie is piped
// via stdin and never logged or written to disk.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {chromium}=require('playwright');

(async()=>{
  const {alex,iris}=JSON.parse(fs.readFileSync(0,'utf8'));
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    for(const [name,token] of [['Alex',alex],['Iris',iris]]) {
      const context=await browser.newContext({serviceWorkers:'block'});
      await context.addCookies([{name:'luoke_crm_session',value:token,
        domain:'127.0.0.1',path:'/',httpOnly:true,secure:true,sameSite:'Lax'}]);
      const page=await context.newPage();
      const errors=[];
      page.on('pageerror',err=>{
        // An existing sandboxed email preview intentionally lacks same-origin
        // access. Its service-worker warning is harmless and unrelated to
        // the signed personal mailbox readiness flow.
        if(/serviceWorker.*sandboxed.*allow-same-origin/.test(err.message))return;
        errors.push(err.message);
      });
      page.on('request',req=>{
        if(!['GET','HEAD','OPTIONS'].includes(req.method()))
          errors.push('Unexpected write: '+req.method()+' '+req.url());
      });
      const response=await page.goto('http://127.0.0.1:4181/',
        {waitUntil:'domcontentloaded',timeout:20000});
      assert.equal(response.status(),200);
      await page.locator('.tab[data-view="tools"]').click();
      await page.locator('.subtab[data-tool="email-signature"]').click();
      if(name==='Iris') {
        const readiness=page.locator('#personalMailboxReadiness');
        await readiness.waitFor({state:'visible',timeout:15000});
        const text=await readiness.innerText();
        assert.match(text,/iris@lanjingchemical.com/i);
        assert.match(text,/尚未设置/);
        assert.match(text,/仍处于只读|邮箱发送开关未开启|审批/);
        console.log('Iris original Tools > signature: readiness visible; sender still blocked');
      } else {
        await page.waitForTimeout(550);
        assert.equal(await page.locator('#personalMailboxReadiness').count(),0);
        console.log('Alex original Tools > signature: legacy functionality unchanged');
      }
      assert.deepEqual(errors,[],`Unexpected UI errors for ${name}`);
      await context.close();
    }
  }finally{await browser.close();}
})().catch(e=>{console.error(e.stack || e.message);process.exit(1)});
