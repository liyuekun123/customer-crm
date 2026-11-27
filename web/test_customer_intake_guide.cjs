"use strict";
// Pure prompt contract tests; never call production.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const src = fs.readFileSync(path.join(__dirname, "customer_intake_guide.js"), "utf8");
const sandbox = {URL};
vm.runInNewContext(src, sandbox, {filename: "customer_intake_guide.js"});
const fields = {
  base: "https://crm.example.net:8443", company: "Fictional Films A.S.",
  website: "https://fictional-films.example/products", country: "Turkey",
  notes: "Film masterbatch; no verified purchases",
  products: "HALS-770, AO-168; UV-531",
  evidence: "https://fictional-films.example/products,https://fictional-films.example/contact",
  email: "info@fictional-films.example",
  contactPage: "https://fictional-films.example/contact"
};
const payload = JSON.parse(JSON.stringify(sandbox.intakeGuidePayload(fields)));
assert.equal(payload.company_name, fields.company);
assert.equal(payload.country, "Turkey");
assert.deepEqual(payload.products, ["HALS-770", "AO-168", "UV-531"]);
assert.equal(payload.idempotency_key, "curated-fictional-films.example");
assert.equal(payload.official_contact_url, fields.contactPage);
const prompt = sandbox.intakeGuidePrompt(fields);
assert.ok(prompt.includes("POST https://crm.example.net:8443/api/v1/integrations/customers"));
assert.ok(prompt.includes("LANJING_CRM_INTAKE_TOKEN"));
assert.ok(prompt.includes('"company_name": "Fictional Films A.S."'));
assert.ok(prompt.includes("created_hold") && prompt.includes("pending"));
assert.ok(prompt.includes("existing") && prompt.includes("possible_duplicate"));
assert.ok(prompt.includes("429") && prompt.includes("人工审批"));
assert.ok(!prompt.includes("ljint_tP6Oqftf5jlY"));
const blank = JSON.parse(JSON.stringify(sandbox.intakeGuidePayload({})));
assert.match(blank.company_name, /填写/);
assert.match(blank.idempotency_key, /幂等键/);
assert.ok(!("official_contact_email" in blank));
console.log("Customer intake guide tests: OK");
