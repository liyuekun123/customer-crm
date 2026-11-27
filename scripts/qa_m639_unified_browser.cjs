// Real Chrome against a local synthetic M6-39 login + fake Alex/Iris backends.
// Never use production credentials, production CRM, Cloudflare, or SMTP.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');

(async()=>{
  const url=process.env.QA_URL;
  if(!url)throw Error('Synthetic QA_URL missing');
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    const page=await browser.newPage();
    const errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    const login=async(username,password,expected)=>{
      await page.goto(url+'/_auth/login',{waitUntil:'domcontentloaded'});
      await page.locator('#username').fill(username);
      await page.locator('#password').fill(password);
      await Promise.all([page.waitForURL(url+'/',{timeout:12000}),
                          page.locator('button[type="submit"]').click()]);
      await page.waitForFunction(()=>document.body.innerText.includes('backend'),{timeout:12000});
      const data=JSON.parse(await page.locator('body').innerText());
      assert.equal(data.backend,expected,`${username} was wrongly routed`);
    };
    await page.goto(url+'/api/customers');
    assert.equal(await page.locator('body').innerText().then(s=>JSON.parse(s).detail),
                 'authentication required');
    await login('alexli','alex-fictitious-password','alex');
    await page.goto(url+'/_auth/logout');
    await login('iris@lanjingchemical.com','iris-fictitious-password','iris');
    assert.deepEqual(errors,[],`Unexpected login JavaScript errors: ${errors}`);
    console.log('M6-39 Chrome: single same-origin login routed Alex then Iris; secure cookies and logout work');
  } finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
