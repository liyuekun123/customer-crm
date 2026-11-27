// Read-only Chrome proof against the ONE 4181 -> 4180 production frontend.
// A short-lived signed cookie is read from STDIN and never printed.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {chromium}=require('playwright');

(async()=>{
  const token=JSON.parse(fs.readFileSync(0,'utf8')).session;
  if(!token)throw Error('No signed test session');
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    const context=await browser.newContext({serviceWorkers:'block'});
    await context.addCookies([{name:'luoke_crm_session',value:token,
      domain:'127.0.0.1',path:'/',httpOnly:true,secure:true,sameSite:'Lax'}]);
    const page=await context.newPage();
    const unexpected=[];
    page.on('pageerror',e=>unexpected.push('JS '+e.message));
    page.on('request',r=>{
      if(!['GET','HEAD','OPTIONS'].includes(r.method()))
        unexpected.push('Unexpected business write request: '+r.method());
    });
    const pageResp=await page.goto('http://127.0.0.1:4181/?view=tools',
      {waitUntil:'domcontentloaded',timeout:25000});
    assert.equal(pageResp.status(),200);
    await page.locator('#subtabs .subtab[data-tool="email-signature"]').click();
    await page.locator('#personalMailboxReadiness').waitFor({state:'visible',timeout:20000});
    const visible=await page.locator('#personalMailboxReadiness').innerText();
    assert.match(visible,/iris@lanjingchemical\.com/i);
    assert.match(visible,/独立邮箱外发准备检查/);
    assert.match(visible,/独立邮件签名/);
    assert.match(visible,/只读\/禁止外发/);
    const sig=await page.locator('#personalSignatureText').inputValue();
    assert.equal(sig,'','Unconfigured Iris signature must not be invented');
    assert(await page.locator('#personalSignatureSave').isVisible());
    assert.deepEqual(unexpected,[],'No JS errors or background business writes');
    console.log('Live Iris 4181->4180 single original CRM: sender identity, blockers, editable signature, SMTP off; read-only Chrome PASS');
  }finally{await browser.close();}
})().catch(e=>{console.error(e.message);process.exit(1)});
