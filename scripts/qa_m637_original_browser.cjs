// Browser-only smoke for the SINGLE original Alex/Iris index.html + app.js.
// Needs QA_URL and a completely synthetic CRM test backend (no real emails).
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { chromium } = require('playwright');

(async () => {
  const origin = process.env.QA_URL;
  const secret = process.env.QA_SECRET;
  const user = process.env.QA_USER;
  if (!origin || !secret || !user) throw new Error('Synthetic smoke fixture not configured');
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.origin !== origin) return route.abort();
      const body = request.postDataBuffer() || Buffer.alloc(0);
      const ts = Math.floor(Date.now() / 1000).toString();
      const canonical = [request.method().toUpperCase(), url.pathname + url.search, user,
        ts, crypto.createHash('sha256').update(body).digest('hex')].join('\n');
      const mac = crypto.createHmac('sha256', secret).update(canonical).digest('hex');
      return route.continue({ headers: {
        ...request.headers(), 'x-crm-signed-user': user,
        'x-crm-auth-timestamp': ts, 'x-crm-auth-signature': mac,
      }});
    });
    const response = await page.goto(origin + '/', { waitUntil: 'domcontentloaded', timeout: 20000 });
    assert.equal(response.status(), 200, 'Default must serve the original CRM, not redirect');
    await page.waitForSelector('#view-today.active', {timeout: 10000});
    const views = ['today', 'approvals', 'customers', 'prospects', 'tools',
      'notifications', 'attention', 'wa-inbox', 'board', 'search', 'knowledge'];
    for (const view of views) {
      await page.locator(`.tab[data-view="${view}"]`).first().click({timeout: 7000});
      await page.waitForTimeout(220);
      assert(await page.locator(`#view-${view}.active`).count(), `Original menu ${view} did not open`);
    }
    await page.locator('.tab[data-view="tools"]').first().click();
    const tabs = ['dossier','quotes','gaps','dups','country-admission','products','imports',
      'customer-intake','bounces','replies','ai-replies','ai-provider','email-signature',
      'followups','p1-history','backups'];
    for (const tool of tabs) {
      await page.locator(`.subtab[data-tool="${tool}"]`).first().click({timeout: 7000});
      await page.waitForTimeout(260);
      assert(await page.locator(`.subtab.active[data-tool="${tool}"]`).count(),
        `Original Tools subtab ${tool} is not active`);
      const content = await page.locator('#toolsBody').innerText();
      assert(!/^加载中/.test(content), `Original Tools ${tool} still stuck loading`);
    }
    assert.deepEqual(errors, [], 'Unexpected unhandled original JS errors');
    console.log('Original CRM browser smoke: 11 menus and 16 tool tabs passed (synthetic signed test backend)');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
