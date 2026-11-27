// Chrome test using a signed fake Iris identity and a disposable SQLite CRM.
// It never opens a production customer, sends mail or uses real passwords.
const assert=require('node:assert/strict');
const crypto=require('node:crypto');
const {chromium}=require('playwright');

(async()=>{
  const origin=process.env.QA_URL, uid=process.env.QA_USER,secret=process.env.QA_SECRET;
  if(!origin||!uid||!secret)throw new Error('Synthetic CRM browser settings missing');
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    const page=await browser.newPage({serviceWorkers:'block'});
    const failures=[];
    page.on('pageerror',e=>failures.push(e.message));
    await page.route('**/*',route=>{
      const req=route.request(),url=new URL(req.url());
      if(url.origin!==origin)return route.abort();
      const data=req.postDataBuffer()||Buffer.alloc(0);
      const ts=Math.floor(Date.now()/1000).toString();
      const target=url.pathname+url.search;
      const stamp=[req.method().toUpperCase(),target,uid,ts,
        crypto.createHash('sha256').update(data).digest('hex')].join('\n');
      return route.continue({headers:{...req.headers(),
        'x-crm-signed-user':uid,'x-crm-auth-timestamp':ts,
        'x-crm-auth-signature':crypto.createHmac('sha256',secret).update(stamp).digest('hex')}});
    });
    const home=await page.goto(origin+'/?view=customers&customer=CUS-IRIS',
      {waitUntil:'domcontentloaded',timeout:20000});
    assert.equal(home.status(),200);
    await page.waitForSelector('#detail [data-email-preview="EML-IRIS"]',
      {timeout:15000});
    const preview=page.locator('#detail [data-email-preview="EML-IRIS"]');
    assert.equal(await preview.isEnabled(),true,'Personal email preview disabled');
    assert.equal(await page.locator('#detail [data-email-approve="EML-IRIS"]').isDisabled(),
      true,'Personal uncommissioned approval must remain disabled');
    await preview.click();
    await page.waitForSelector('#emailPreviewFrame',{timeout:10000});
    const modal=await page.locator('#modal').innerText();
    assert.match(modal,/Synthetic buyer reply/);
    assert.match(modal,/testbuyer@example\.test/);
    assert.match(modal,/待批准/);
    const frame=page.frameLocator('#emailPreviewFrame');
    await frame.locator('body').waitFor({timeout:10000});
    const message=await frame.locator('body').innerText();
    assert.match(message,/Synthetic body for Iris only/);
    // Chromium may report the expected ServiceWorker denial from the
    // deliberately sandboxed, script-inert email preview iframe. That is a
    // security success, not an application crash. Any other JS error fails.
    const unexpected=failures.filter(error=>!
      error.includes("Service worker is disabled because the context is sandboxed"));
    assert.deepEqual(unexpected,[],`Unexpected page errors: ${failures}`);
    console.log('M6-41 Chrome original CRM: Iris owns draft, preview opens body, approval disabled, no JS errors');
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
