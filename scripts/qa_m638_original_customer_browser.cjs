// Synthetic end-to-end browser coverage of the EXACT original Alex CRM.
// The program signs each request as the fictional Iris test user only.
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { chromium } = require('playwright');

(async () => {
  const origin=process.env.QA_URL;
  const secret=process.env.QA_SECRET;
  const user=process.env.QA_USER;
  if (!origin || !secret || !user) throw Error('Synthetic QA URL, key, user required');
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    const context=await browser.newContext({serviceWorkers:'block'});
    const page=await context.newPage();
    const errors=[];
    page.on('pageerror',error=>errors.push(error.stack || error.message));
    await page.route('**/*',route=>{
      const request=route.request(),url=new URL(request.url());
      if(url.origin!==origin)return route.abort();
      const body=request.postDataBuffer()||Buffer.alloc(0);
      const ts=Math.floor(Date.now()/1000).toString();
      const target=url.pathname+url.search;
      const canonical=[request.method().toUpperCase(),target,user,ts,
        crypto.createHash('sha256').update(body).digest('hex')].join('\n');
      const mac=crypto.createHmac('sha256',secret).update(canonical).digest('hex');
      return route.continue({headers:{...request.headers(),
        'x-crm-signed-user':user,'x-crm-auth-timestamp':ts,
        'x-crm-auth-signature':mac}});
    });
    const response=await page.goto(origin+'/?view=customers&customer=CUS-FAKE',
                                   {waitUntil:'domcontentloaded',timeout:20000});
    assert.equal(response.status(),200);
    await page.waitForSelector('#detail .customer-detail-titlebar h1',{timeout:12000});
    assert.match(await page.locator('#detail h1').first().innerText(),/Alex-owned fictional/);
    for(const selector of ['#statusSel','#btnQuote','#btnAddContact','#btnCustomerLocation',
                           '#btnEmailDraft','#btnAddOpportunity']) {
      assert.equal(await page.locator('#detail '+selector).isDisabled(),true,
                   `Foreign customer's ${selector} must be disabled`);
    }
    // The exact same original customer detail should be editable only on
    // one's own record, with no email sending or worker actions available.
    await page.goto(origin+'/?view=customers&customer=CUS-IRIS',
                    {waitUntil:'domcontentloaded',timeout:15000});
    await page.waitForSelector('#detail h1',{timeout:12000});
    assert.match(await page.locator('#detail h1').first().innerText(),/Iris-owned fictional/);
    assert.equal(await page.locator('#btnAddContact').isEnabled(),true);
    assert.equal(await page.locator('#btnQuote').isEnabled(),true);
    for(const selector of ['#btnAdd','#btnEmailDraft','#btnAddOpportunity','#btnVerifyAll']) {
      assert.equal(await page.locator('#detail '+selector).isDisabled(),true,
                   `Uncommissioned employee action ${selector} must stay disabled`);
    }
    await page.locator('#btnAddContact').click();
    await page.locator('#c_name').fill('Fictional Procurement Person');
    await page.locator('#c_role').fill('Purchasing Manager');
    await page.locator('#c_email').fill('fictitious@example.test');
    await page.locator('#c_dnd').check();
    await page.locator('#c_save').click();
    await page.waitForTimeout(700);
    assert.match(await page.locator('#contactsBox').innerText(),/Fictional Procurement Person/);
    await page.locator('#btnQuote').click();
    await page.locator('#q_code').fill('AO-168');
    await page.locator('#q_price').fill('2.75');
    await page.locator('#q_save').click();
    await page.waitForTimeout(900);
    assert.match(await page.locator('#quotesBox').innerText(),/AO-168/);
    const detail=await page.evaluate(async()=>{
      const a=await fetch('/api/customers/CUS-IRIS');
      const b=await fetch('/api/quotes?customer=CUS-IRIS');
      return {a:await a.json(),b:await b.json()};
    });
    assert.equal(detail.a.contacts.length,1);
    assert.equal(detail.a.contacts[0].is_do_not_send,1);
    assert.equal(detail.b.items.length,1);
    assert.equal(detail.b.items[0].product_code,'AO-168');
    const noEmail=await page.evaluate(async()=>{
      const r=await fetch('/api/customers/CUS-IRIS/email-outbox');return r.json();
    });
    assert.equal(noEmail.total,0);
    assert.deepEqual(errors,[],'No unhandled JavaScript errors in original customer page');
    console.log('M6-38 real Chrome synthetic original customer page: foreign readonly, Iris contact + quote saved, no outbound');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
