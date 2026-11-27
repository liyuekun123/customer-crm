// Synthetic only. Drives the *original* 4180 HTML, not a second employee UI.
const crypto=require('node:crypto');
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
  const {QA_URL:url,QA_SECRET:key,QA_USER:user}=process.env;
  if(!url||!key||!user)throw Error('Synthetic session required');
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    const page=await browser.newPage();
    const errors=[],writes=[];
    page.on('pageerror',e=>errors.push(e.message));
    page.on('request',r=>{if(!['GET','HEAD','OPTIONS'].includes(r.method()))writes.push(r.url());});
    await page.route('**/*',route=>{
      const request=route.request(),remote=new URL(request.url());
      if(remote.origin!==url)return route.abort();
      const raw=request.postDataBuffer()||Buffer.alloc(0),stamp=String(Math.floor(Date.now()/1000));
      const target=remote.pathname+remote.search;
      const canonical=[request.method(),target,user,stamp,crypto.createHash('sha256').update(raw).digest('hex')].join('\n');
      const mac=crypto.createHmac('sha256',key).update(canonical).digest('hex');
      return route.continue({headers:{...request.headers(),
        'x-crm-signed-user':user,'x-crm-auth-timestamp':stamp,'x-crm-auth-signature':mac}});
    });
    const response=await page.goto(url+'/?view=customers&customer=CUS-IRIS',
      {waitUntil:'domcontentloaded',timeout:20000});
    assert.equal(response.status(),200);
    await page.waitForSelector('#detail [data-email-dry-run="EML-M643"]',{timeout:12000});
    const button=page.locator('#detail [data-email-dry-run="EML-M643"]');
    assert.equal(await button.isEnabled(),true);
    assert.equal(await page.locator('#detail [data-email-approve="EML-M643"]').isDisabled(),true);
    await button.click();
    await page.waitForSelector('#dryRunClose',{timeout:12000});
    assert.match(await page.locator('#modal').innerText(),/不批准、不排程、不连接 SMTP/);
    assert.match(await page.locator('#modal').innerText(),/iris@lanjingchemical.com/);
    assert.deepEqual(errors,[]);
    assert.deepEqual(writes,[]);
    console.log('M6-43 Chrome original Iris customer draft: personal dry-run modal, no approval, no writes, no SMTP');
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
