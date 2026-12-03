# Qingdao Lanjing Chemical CRM — Engineering Agent Mandate

## Owner 2026-11-27: exhibition import pending verification is NOT DNC

For all future and historical exhibition-card imports, never set is_do_not_send=1
solely because an original contact has not yet been verified. Record pending
verification and original source evidence; prioritize the exact original contact
for MX/QEV and normal human review. No email means no email action, not DNC.
Keep genuine opt-outs, permanent bounces, known Invalid and other actual
restrictions intact. The only permitted legacy correction is the exact audited
import-only technical hold with no contradictory evidence. Do not change
established sent threads or approve/send automatically. Use
scripts/exhibition_card_daily_import.py, and preserve its 10-company daily cap.
Old instructions to force a technical DNC after creation are retired.

## Owner 2026-11-24: original-card country hint recovery

An intake company with missing country/time zone must NOT be treated as
unresearchable merely because the old official-domain resolver required a
country before searching. For historical exhibition-card entries, original
audited BUSINESS email country-code domains (e.g. .com.tr) can be used ONLY as
geographic DISCOVERY HINTS; generic mail domains, external-agent guesswork
and contradictory card sources cannot directly establish country. The
autonomous CRM researcher must independently fetch a matching first-party
company site, verify the exact original card business-mail domain and the
company's identity before writing an explicitly auditable operational country
and a supported single-country IANA zone. Country/time zone alone do not
confirm employment or buyer demand and do not grant send permission. Restore
one old country_missing research task with an audited idempotent retry;
preserve attempts, customer status, historical EMLs and approval authority.
Do not force a city zone for multi-zone countries with insufficient evidence.
If bounded text search returns obviously unrelated sites, use a single
SSRF-guarded HTTPS fetch of the exact original card business email host as
an unverified site candidate before giving up. Still require two independent
first-party reads/identity checks from the resolver and do not overwrite
operator identity facts. Old zero-source-fetch research failures can have
one additionally audited direct-site retry; never reset prior attempt counts.
When the exact original-card HTTPS host resolves to an RFC2544 198.18/15
Fake-IP proxy placeholder, allow only a second one-time, logged retry that
requires TWO matching public DNS-over-HTTPS responses with globally routable
addresses. Pin an agreed public address for TLS with original Host/SNI.
Continue rejecting RFC1918, loopback, link-local, mixed DNS, DoH outages and
offsite redirects. Browser or email MX success is never first-party proof.

The generalized intake-country recovery also covers business mail hosts on
.com/.ae/.co.jp and personal-mail-only cards. Research must NOT require
country before starting. Only a verified first-party exact-company website
with explicit OFFICE ADDRESS evidence may fill country or timezone. For
multi-zone countries require a stated state/city; a suffix, MX, unrelated
same-name website or generic marketing region cannot infer geography.
Preserve the original contact's actual office location if distinct from HQ.

## Owner 2026-11-24: signed 4193 receipt for draft-time refresh

After the 4193 unified single-writer cutover, unsigned /email/jobs/ is
intentionally disabled. To refresh an unapproved local-work-time draft,
CRM must obtain a signed read-only v2 receipt from the immutable account,
owner and email ID via multi_sales_step4_transport.receipt. Only a valid
confirmed signed not_found permits a hash/time change. An existing scheduled
job, any mismatch/transport failure or delivery-unknown status fails closed.
Never create duplicate jobs, override approved/scheduled mail or use 4192.
The web client's refresh response fields are sent and scheduled, NOT the
deprecated email_sent and remote_queued keys.

## OWNER OVERRIDE 2026-11-26: prohibit all proactive sales-desk email

This supersedes any earlier SENT-thread or manually-authored proactive
exception. Shared SALES / EXPORT / MARKETING / PRODUCT SALES INQUIRIES
mailboxes are prohibited for ALL proactive development email, including
no-reply D7/D15 cadence, rewrite and same-recipient historical SENT threads.
Run the business recipient-purpose check BEFORE any AI writing call,
at approval and again before dispatch. Only an actual applied inbound
customer reply from the same address/customer/mailbox with matching
Message-ID permits reply correspondence; an auto-reply or an outbound
SENT reference does not. Preserve sent/approved/scheduled history, never
retarget a thread, hold unapproved prohibited drafts and research a better
contact. Do not change DNC/verification or add stylistic hard gates.
See server/sales_recipient_policy.py.

## OWNER OVERRIDE 2026-11-24: never use sales desks for cold referrals

For ALL autonomous NEW cold-development messages or recipient rotations that
start a NEW thread, DO NOT select a company's outbound SALES / EXPORT /
MARKETING / PRODUCT SALES INQUIRIES shared mailbox as a procurement referral.
This applies even when it is the ONLY contact found, MX passes, it is marked
primary/verified, research expires, or a previous lead labelled it buyer.
Preserve it only as company research evidence; mark the customer/route waiting
for a suitable contact, not an auto-sendable sales referral. See
server/lanjing_contact_priority.py cold_referral_eligible() and
server/lanjing_generic_recipient_review.py before_new_cold_draft().
Historical exhibition card named addresses have first priority for their
independent technical verification; MX never establishes business purpose.
Preserve already-SENT RFC threads and genuine inbound customer replies; this
prohibition is NOT a reason to silently rewrite an approved/scheduled/sent
message or discard a real contact's opt-out/technical restrictions.
Manual owner-authored correspondence remains governed by its separate
approval and sending policy. Never manufacture a person from sales@.

## Contact research and selection — owner rule 2026-11-23

For ALL new prospect research, first outreach, no-thread follow-up and
recipient rotation: seek evidence-backed procurement / sourcing / purchasing
contacts first; then relevant named technical, R&D, production or management
contacts; then other suitable named business contacts. Company generic
info@ is a LOW-priority referral mailbox, and generic sales@ / export@ is
LOWEST priority (below info@) in historical ranking records. Under the newer
2026-11-24 owner override these SHARED SALES channels are NOT eligible for
new cold outreach/referral even if there is no other candidate. Do not
promote a sales mailbox because it was the last imported/primary contact or
because a legacy CRM record labels it "verified". The same role hierarchy
applies to official website research, historical cards, lead discovery,
first-touch drafts, and new-recipient replacement.

Record the person's exact public source, source date, whether an email is
direct or a departmental/shared inbox, and whether current affiliation /
responsibility is actually verified. MX verifies routing only, NOT a person's
employment, purchasing remit, or procurement of specific products. Never
guess email patterns or fabricate a purchasing title. Public named leads
with no confirmed current role should be stored as research leads, not
treated as automatically ready for sending. Preserve exact sent-recipient
SMTP/RFC thread continuity for real replies and follow-ups: new-recipient
priority must NOT silently replace a known sent thread or change approved,
scheduled, sent or held messages. Every new draft still requires approval.

The canonical selectable recipient preference is defined by
server/lanjing_contact_priority.py; email bounce fallback, development
activation, prospect worker candidates, and no-thread follow-up must remain
consistent with it.

## Current production rollout: V3 ALL four writing lanes (2026-11-13 14:02 CST)

The owner explicitly authorized DIRECT V3 cutover instead of more A/B.
Production launchd_crm.sh currently sets first_touch, ai_rewrite, followup
and reply to v3. Verified via signed runtime /api/employee-workspace/
ai-writing/v1/status (all v3). Experimental A/B and cross-system external
authoring/review remain DISABLED. See
docs/AI_WRITING_V3_PRODUCTION_CUTOVER_20261113.md.
Older sections below recording default legacy / canary-only rollout describe
the historical implementation state, NOT current deployment policy.
V3 never grants approval, schedule or SMTP authority. Emergency rollback
MUST be independent per lane with safe service reload and post-restart check.

## Current owner: V3 compact model input (2026-11-13)

See docs/AI_WRITING_INPUT_COMPACTION_20261113.md and its read-only
NOBA/Hitemp audit. The canonical CRM CommercialContext remains complete
for audit and material checks. Only the MODEL VIEW uses one brief supplier
catalogue, an all-codes compatibility index and nonexclusive ranked
offers, provenance-labeled buyer facts/interest/hypotheses, and actual
sender/RFC/quote/inbound history. Never paste raw CRM profile, repeated
external-Agent submissions or obsolete Skill email-writing templates
back into a V3 prompt. Real buyer messages and owner-confirmed card
interests are not lossy summary targets. Legacy route is unchanged.
V3 reference-only Skills still have trusted source manifests; one
central provider_writing_policy remains email sales voice authority.
Full SQL/SMTP/approvals are outside the writer. Do not infer improved
actual reply rates from lower bytes or synthetic tests.

## Current owner P0-1 through P0-5 engineering gate (2026-11-13)

See docs/AI_WRITING_P0_1_TO_5_PROGRESS_20261113.md and
docs/AI_WRITING_P0_PRODUCT_MASTER_AUDIT_20261113.json.
V3 Writer passes the FULL canonical Lanjing seller products into the
legacy Provider compatibility allowed_products, and separate nonexclusive
seller_offer_candidates for relevance. Empty candidates or a past offer
must NEVER block a genuine newly relevant seller grade. A real prior
buyer quote and product commitment must not be silently overwritten.

A single live grade index resolves established aliases e.g. UV-531 ->
BP-12 and its legacy discovery profile. Do NOT create UV-327 from
unverified external Agent suggestions or infer actual stock/certifications
from product-master presence. Official 2026 catalogue 74 items are
matched to CRM 89 products; remaining 15 have independent sources.

Buyer-direct facts require a matched email from this customer's contact
or domain, recorded customer binding and source. Owner-confirmed card
interests are different from unverified card notes, outside Agent guesses,
broad official category keywords and internal opportunity notes. No
foreign company, domain or brand association may be borrowed as evidence.

Material supplier commitments are checked separately by customer/brand,
actual grade, certification kind, quote amount/currency/trade terms and
precise provenance. Style/CTA/product count is SOFT advice only.
Model cannot approve, schedule or SMTP send. Legacy owner/cadence/RFC
thread/DNC/approval remain independent. P0 engineering completion is
NOT authorization to enable full V3 for all customers; canary still
requires explicit owner+customer, and external authoring remains closed.

## Current owner policy 2026-11-13: reusable three-layer AI writer (S1-S7)

Authoritative design:
docs/AI_WRITING_THREE_LAYER_CONSOLIDATION_IMPLEMENTATION_PLAN_20261113.md
and stage-gated evidence:
docs/AI_WRITING_THREE_LAYER_PROGRESS_20261113.md.
Layer 1 exports read-only versioned evidence/real supplier catalog contracts
with verified buyer fact vs direct card interest vs hypothesis distinguished.
Layer 2 takes authorized JSON and makes ONE commercially competent Provider
sales draft; it cannot approve or send. Layer 3 independently reports hard
factual/safety errors and SOFT English advice. Other systems must NOT
directly modify CRM DB or self-declare buyer facts verified. Transport,
employee identity, RFC threads, DNC, human approval, content hash,
customer-local send time and SMTP remain existing independent hard gates.

CURRENT RULE PRIORITY: older instructions demanding at least two named
product grades, fixed English phrases, word/paragraph counts or generic
subject substitution are RETIRED. They MUST NOT be reinstated as hard
quality/approval gates even if a lower historic section refers to them.
Use an experienced supplier SALES voice, current genuine product master,
buyer-specific relevance and no made-up factories, procurement or
technical/regulatory promises. Keep doubts internal, not disclaimer prose.

New pipeline defaults to LEGACY; shadow makes no extra model call or CRM
business mutation. Canary requires explicit per-owner AND per-customer
configuration. External authoring/review API is disabled until owner-
authorized rollout, always returns only non-sendable proposals.
Customer context requires signed CRM actor and exact owner scope.
No foreign system-supplied self-attested facts are authoritative.



## Owner 2026-11-13: P2 soft English and AI-owned subject quality

See docs/AI_WRITING_V3_P2_SUBJECT_VOICE_20261113.md.
Static English phrase checks and awkward-wording regex hits are ONLY
read-only editorial advice; never hard block drafting, approval, queue
or SMTP for style alone. Three relevant genuine SKU examples and two or
three questions are not arbitrary score penalties. No fixed SKU count,
one-question quota, or subject template.

The AI is the DEFAULT SUBJECT EDITOR. On first-generation provider call,
self-rewrite weak/awkward new-thread subject based on real customer
application and genuine Lanjing supplier value. A weak subject that
survives generation gets a soft quality note; it is not overwritten
with a canned company title. Only actual buyer-voice impersonation,
false Re or prior-thread claims merit hard correction/rejection, retaining
original grade/app context without inventing false facts. Real existing
reply/follow-up subject, Message-ID and References remain unchanged.
True DNC, unverified buyer purchases, technical claims, quote, sender
identity, human approval and SMTP safety continue to be enforced.

## Owner 2026-11-13: seller positioning and commercial conversion V6

See docs/AI_COMMERCIAL_POSITIONING_CONVERSION_V6_20261113.md.
Owner wants customer-facing AI to work as an experienced SALES professional
whose language earns buyer interest, inquiries, sample/trial, quotations
and orders as appropriate to the true lifecycle. Present Lanjing as a
professional, specialist polymer-additives SUPPLIER; do NOT proactively
label itself "trading company/trader/middleman". Neither directly claim
nor imply Lanjing owns a factory, manufactures in-house or provides
unverified factory-direct prices, inventory, certifications or performance.
When explicitly asked about company model/manufacturing, answer plainly,
truthfully (yes, company sources from manufacturers; no own plants);
never evade and never misrepresent manufacturer/origin on a real RFQ/PO.

Emphasize the relevant customer-side buying value of our ACTUAL polymer
grade portfolio, manufacturer selection/sourcing, export/quality-document
coordination and support when backed by evidence. Cold messages win
attention and a reply, not an artificial immediate PO; actual inquiries
get complete useful commercial answers, engaged leads progress toward
RFQ/trial/quote and buyers nearing closure get practical decision support.
No invented claims, no heavy defensive wording, no mandatory sentence/CTA
template. Real buyer history, refusal, send safety and human approval
remain authoritative. Shared provider_writing_policy v6 is email voice;
non-email provider guard uses consistent truthful selling principles.

## Owner 2026-11-13: salesperson voice, not merely factual prose

See docs/AI_SALES_VOICE_V5_20261113.md. Owner expects the AI to draft
as a capable, tactful B2B polymer-additives export salesperson, not an
objective audit narrator or naive literalist. Customer-facing English
should reveal why this particular supplier offer is relevant and worth
a reply, using warm, fluent, persuasive but credible commercial English.
No fixed fact -> product -> relevance question paragraph formula, no
blunt disconnected fact statements, repeated boilerplate, false
enthusiasm or defensive caveat paragraphs.

The SOLE model-facing email writing authority is provider_writing_policy
v5; first_touch_commercial_writing is advisory. Real buyer context,
useful Lanjing supply offers, stage-aware objective and easy practical
next step guide the draft. Maintain hard true grade identity, company,
quote, technical claim, opt-out, DNC, sender identity, threading, owner
approval and SMTP safety. Keep evidence doubts and risk review INTERNAL.
No mandatory number of products/questions, and no extra model call.
Use synthetic tests only for rule changes; do not rework live customer
emails simply for a code-test exercise.

## Owner 2026-11-13: AI Writing V3 P0/P1 — one voice, soft style checks

See docs/AI_WRITING_V3_P0_P1_IMPLEMENTATION_20261113.md for
implementation detail and regression evidence. Changes to writing
permissions NEVER override opt-outs, DNC, SMTP, approval or quotes.

The genuine SELLER catalogue authorizes tentative supply introductions
independently of buyer website report parsing. allowed_products is an
advisory sorted list, not an exclusive sending blacklist. Hard rejections
remain for imaginary seller grade, fabricated buyer procurement, unsupported
technical/regulatory performance guarantees, and identity/transport risk.
Application keywords, exact English conditional phrases, grade counts,
one universal CTA or automatic referral are not hard email acceptance
criteria; only soft editing advice.

One provider_writing_policy governs customer email style; legacy Skill
style prose is advisory, while CRM factual/safety policies retain authority.
The internal commercial decision is only four fields: objective,
selected_products, evidence_basis, actual_risks. Product candidates come
from live category/application discovery metadata (not a PE-only static
table or a mandatory site-parser/source label). A named non-procurement
business contact may be approached with an ordinary relevant supplier
introduction; referral is optional. All real recipient, owner, historical
thread, stop, due time, content hash, manual approval and SMTP controls
stay unchanged. Engineering tests use fake customers only.

## Owner 2026-11-13: empty allowed_products MUST NOT block real supplier grades

Across AI writing paths, allowed_products is an OPTIONAL ranked list of
relevance suggestions, NOT the exclusive set of grades Lanjing can truthfully
offer. Missing buyer-specific exact grade evidence or candidate metadata must
NEVER cause genuine current supplier catalogue products to vanish from first
touch, rewrite, WhatsApp or follow-up copy. The current Lanjing SELLER
catalogue, with explicitly documented exceptions and genuine aliases, decides
whether a grade belongs to the supplier's portfolio. An honest seller
statement, "We supply UV-531 (BP-12), HALS-944 and HALS-622", does not
assert customer recipe usage or a previously confirmed procurement.

Retain hard checks for nonexistent seller products, fabricated manufacturer
claims, unsupported technical/regulatory/performance promises, true DNC,
contact/authentication, and manual approval/SMTP. Prefer 1-3 buyer-relevant
offers using industry, application, source evidence and owner card notes.
If no relevant supply grade can be selected, category-only introductions are
still acceptable. No mandatory universal SKU count.

Removed product_not_allowed_for_current_draft veto for missing task shortlist.
Independent approval verifies true current sellable products and rejects
unverified buyer use and performance assertions. Both initial outreach and
rewrite now treat the shortlisted supplier list as advice, not a license.
AI ranking may be empty while seller catalogue is not; no auto-send.

## Owner 2026-11-13: AI review rewrite MUST use the latest seller portfolio

The optional user-guidance field on "AI 重新撰写" is genuinely optional.
When left blank, use the LATEST owner-provided intake categories, first-party
customer business evidence and current enabled Lanjing product catalogue as
automatically as ordinary AI first-touch generation. Do not silently drop
UV-531 (BP-12), HALS-944, HALS-622 or similar independently qualified
seller-grade portfolio examples just because the BUYER has not proved it
purchases these exact grades. Buyer purchase proof is different from an
honest introduction saying "We supply" these grades.

Both default first-touch and review-rewrite pipelines must call the SAME
seller-portfolio candidate policy (first_touch_catalog_supply_offers.py).
The AI Provider prompt must receive the genuine sellable catalogue,
buyer-relevant ranked suggestions and a distinction between supplier
capacity and confirmed buyer use. A too-generic family-only message when
specific good options exist is a SOFT commercial-quality editing note,
NEVER a minimum product-count or hard draft rejection. The old quota
was retired in V3 and the current three-layer policy.
A custom user instruction can change focus within fact/compliance boundaries;
buyer replies and actual thread obligations outrank a cold outbound offer.

Always keep original EML as audited cancelled only after the new draft is
fully validated, produce new EML awaiting user approval, no auto schedule or
SMTP. In rewrite UI show multiple actual introduced catalogue grades as a
supplier PORTFOLIO, not "unknown model" or a verified buyer purchase.
Alias UV-531 maps to BP-12 catalog code in internal selection but customer
may see UV-531 (BP-12). Use independent verification before allowing
another grade, and retain actual commercial ask instead of compliance boilerplate.

## Owner 2026-11-13: catalogue supply examples when buyer exact grades are unknown

For an ordinary B2B first-touch email, a verified manufacturer product/application
(e.g. PE packaging film and plastic bags) plus original owner-submitted
supply-category hints (UV absorbers, HALS) is sufficient to introduce a SMALL
set of related grades that Lanjing actually lists in the currently active
seller catalogue. Do NOT demand independent proof that the BUYER purchases
those exact grades before we can say "we supply UV-531 (BP-12), HALS-944 and
HALS-622". Conversely, do NOT claim the buyer currently uses those models,
confuse this tentative supplier offer with a formula recommendation, guarantee
weatherability or claim that its materials have been tested or approved.

The portfolio candidate service first_touch_catalog_supply_offers.py checks
the original owner-provided intake families, independently completed
first-party company research, PE film category, active discovery rules,
actual Lanjing products and UV-531 alias BP-12; it currently provides a
bounded 1-3 representative PE film UV/HALS examples. The buyer may only
be asked whether such grades or light-stabilizer families are relevant.
Do not list dozens of products or unrelated grades. This is different from
a confirmed buyer-grade purchase and from a customer-handwritten explicit
interest in a particular grade. The first-touch approval guard MUST
independently recompute this authority; AI-generated metadata alone is
never enough. All other email recipient, DNC, content-hash, human approval,
schedule and SMTP gates remain unchanged. CRM editing an already unsent,
unapproved email may improve its wording in place while retaining audit.
An edited draft needs new independent user approval before being sent.

## Owner 2026-11-12: owner-confirmed firsthand card notes + non-email review

Trade show/business-card handwritten buyer notes ("对MCA感兴趣", "找用于PBT的阻燃剂",
actual application/process noted beside a card) are FIRSTHAND contact-derived
product/interest evidence, not website product matching. They need not be
re-proved by the buyer's public website. They MUST remain explicitly
distinguished from current orders, confirmed grade consumption, signed
purchase specifications, or product-performance claims. A historical handwritten
quotation is never a currently valid quote.

Only an authenticated customer OWNER's explicit confirmation via the dedicated
card-application-evidence action can promote stored FIRSTHAND card notes
into auditable product-interest evidence. The owner action must match the
unchanged original customer intake record and an active Lanjing sellable
product; it cannot be self-certified by an AI-generated email or ordinary
external API research metadata. Approval/SMTP still reject grade misuse
(e.g. turning "interested in MCA" + "need PBT FR" into unsupported "MCA for PBT"
or "you currently purchase MCA"). No removal of genuine DNC rules.

When a card provides a genuine, named WeChat ID but no personal email, prepare
an OWNER-only manual WeChat first-touch review task, with full message, exact
contact ID and human verification reminder. No WhatsApp route can be assumed
from a phone number; no auto-WeChat dispatch exists. Email/WA send engines,
approval, MX and external transport queues must NOT be triggered by this task.
Show product stage complete from owner-confirmed interest, not fake official
website evidence or a confirmed buyer procurement role. Generic info inbox
remains a fallback, not the initial default over a named WeChat person.

## Owner 2026-11-12: preserve printed WeChat IDs as first-class contact data

Business cards may contain individual WeChat IDs even when no personal
email exists. Store the literal printed account in contacts.wechat, alongside
the contact's original-source notes, never in WhatsApp, email or phone. Expose
Wechat independently in the customer contact list/editor (shared and employee
views), employee-authorized PATCH and public-source external-agent contact
append for follow-up enrichment. Preserve exact capitalization and spelling;
new source claims are unverified account identifiers and cannot trigger
automatic messaging or mailbox verification. Do not invent account IDs or
equate printed WeChat information with a verified live WeChat conversation.
Deduplicate same named contact+phone; a conflicting previously saved WeChat
value needs review, not an automatic overwrite.

## Owner 2026-11-12: new-intake temporary exclusion is NOT do-not-contact

The exact new-customer technical hold
"新接入客户待核验，禁止自动发信；人工确认准入后方可解除" on an
unmerged Customer Intake customer with no explicit refusal/stop is a
RESEARCH-only hold, not a terminal do_not_contact. The lifecycle
projector must NOT cause terminal-outbound cleanup to mark approved
manual email as a supposedly un-cancelled DNC task; automatic proactive
outreach remains blocked until explicit owner release (excluded=1).
All other genuine customer opt-outs, DNC, merged accounts, and stop
reasons still classify as terminal and retain hard safety boundaries.

CRM manual-first-touch-release must support exactly one existing HUMAN
OWNER-approved, unscheduled, unsubmitted email, WITHOUT silently
revoking its approval or creating a second draft: check signed owner,
original manual-editor evidence, approval digest, exact contact, no
handoff/SMTP/transport job, live contact MX and historical DNC checks
and no other active mail or WA. Use that email's own recipient, not a
different higher-ranked generic contact. Atomically remove only the
temporary new-intake exclusion, reconcile lifecycle, record change
audit and resolve only the known false terminal-outbound warning.
Do not schedule or send; refreshing an expired send time may require
fresh approval. The real user must still explicitly schedule.
Preserve terminal guards for genuine opt-outs. Test in an isolated
DB copy and synthetic regressions before production state changes.

## Owner 4193 bugfix, 2026-11-12: deleting an unapproved first-touch must work

The unified employee 4193 UI's DELETE /api/email-outbox/{id} button MUST be
served by an authenticated personal-owner-scoped formal route, not fall
through to 405 while appearing to refresh. For unapproved/unsent/intact
drafts, atomically revoke approval and CANCEL the original EML (audit-retained
soft deletion prevents EML ID reuse), never release any scheduled/send queue,
and record the employee action. Reject already approved, scheduled, in-flight,
sent, or personal transport handoff records. Validate signed employee owner
and frozen mailbox via multi_sales_original_draft_m632._mine.

For Customer Intake first touch, if the exact trial job and original human
review task match this still-unsent source, atomically restore the released
customer to manual_first_touch_authorized, clear obsolete contact/outbox refs,
close the old review task, and require independent current recipient/product
evidence plus a fresh real AI Provider draft and new human approval. User
deletion never authorizes SMTP or bypasses DNC, signature, reply threading,
or content checks. A single explicit owner-requested replacement of the
cancelled source may create an awaiting_approval draft even when the
AUTOMATIC approval-backlog cap is full, with a specific one-time audit linking
source/new EML. Only this audit-backed manual task exception is allowed; no
blanket changes to caps or auto-send. Prefer the exact completed Provider
receipt instead of another billable call. Model-execution races may yield
deduplicated_no_call; never erase active receipts to resolve the race.
Synthetic tests must cover role scoping, conflict rollback and old EML
retention. Targeted acceptance tests must run on exactly one customer.

## Owner procurement-research upgrade, 2026-11-12: multi-source evidence required

Before treating a new prospect's generic info@ mailbox as the best attainable
contact, the CRM autonomous research lane must perform and audit a BOUNDED
six-category public procurement search: named buyer/purchasing roles; industry
association and plastics member catalogues; public importer/customs/export
records; exhibition exhibitor catalogues; publicly indexed professional
profiles; and purchasing/procurement/sourcing-department mailboxes. The
research stage also backfills eligible previously opened CRM customers and
rechecks no-buyer findings after a calendar cooldown.

Run as research only in the worker_orchestrator intake_research step, with a
separate crm_procurement_research coverage/finding audit per customer. Search
result snippets are WEAK leads; a fetched public company-specific source is
stronger but still historical. Do not infer current employment, mailbox
ownership, buying intent, or supplier commitments. Persist literal emails and
names ONLY from source text, with source URL, role, evidence date uncertainty,
and verification status in contact notes. Never guess email formats. Other
customer's channels, complaints/legal/hr addresses, and cross-domain channels
without confirmed company relationship cannot silently become approved
contacts. Do not use broad scraping of private social profiles or evade
website access controls. Prefer true buyer/department contacts to generic
inboxes after appropriate independent evidence and MX verification; MX alone
is not recipient/mailbox identity proof. Preserve all existing approval,
DNC, sender, time-zone, signature and SMTP gates and older reviewed EMLs.
For LARGE association PDF catalogues do not read only the first 10 pages:
the ALOK Masterbatches procurement address was demonstrably on PLEXCONCIL
2023-24 PDF page 28. Use bounded company-specific PDF page search, and
independently verify retrieved text; a model citation alone is insufficient
for contact insertion. A cross-domain purchasing address published under the
EXACT buyer name in an independently fetched association roster may be
associated with a buyer ONLY if the buyer's own verified official website
separately publishes a company contact using the same related domain.
Require independent mailbox MX and a new human-reviewed draft to change a
recipient. Neither MX nor this domain association verifies an individual's
current job or proves end-to-end deliverability. Continue keeping old
info@ drafts intact until the user explicitly rewrites/reviews them.

A public-source outage must be audited and bounded, not silently counted
as successful source coverage or converted into an infinite research loop.
The keyless Bing/Duck search provider may return unrelated cached/poisoned
hits for a correctly scoped query. Do NOT equate "four search hits" with
company evidence. When six source categories yield no grounded candidates,
invoke the allowlisted read-only live-web AI Provider public procurement
research task (bounded to 12 calls/day and provider quota) and require a
specific original company/role/email excerpt and a public cited source URL.
AI-proposed addresses are CANDIDATES, never verified employment or current
mailbox. Attempt bounded independent source fetch; if unavailable, preserve
as a weak historical lead with MX/send ineligible. If budget is exhausted,
defer the research to the next day, not "research complete".
In tests always inject synthetic search/fetch/MX; never contact real third
parties or send/approve drafts.

## Owner contact selection, 2026-11-12: buyer routing before generic inboxes

For first-touch prospect development, distinguish a named personal buyer from
a purchasing-department mailbox and a generic corporate info inbox. Given
verified/proven corporate association, prefer actual named procurement contacts,
then procurement/sourcing-department mailboxes, then relevant technical/
business contacts and finally info/enquiry gateways; a general inbox with
good MX is not proof of a buyer contact. Never use grievancecell, complaints,
privacy/legal, abuse or HR/recruitment mailboxes as procurement referral
destinations, even when published on the official homepage. Preserve those
addresses as evidence in research but do not create automatic sales contacts
from them. Do not infer a person from 'buyer@' or 'purchase@' by role alone.
Treat cross-domain company associations with care: a domain mismatch is not
proof of a different entity when the target company's verified official site
and a named industry association link the domain. Public directories and trade
association rosters may identify stronger candidates than the official footer,
but dated information is historical evidence, NOT proof of current employment
or live mailbox. Never invent direct email formats, purchase intent or role.
MX/address checks and opt-out rules remain independent; no automatic sending.
An older existing draft is not silently readdressed: require a new reviewed
version with current contact proof and preserve old audit history.

## Owner writing preference, 2026-11-11: value-led supplier positioning

Applies to ALL Lanjing customer-facing AI drafts: initial outreach, replies,
follow-ups, review rewrites and manual social/WhatsApp introductions. The
business remains a sourcing/trading supplier in fact, NOT an owned manufacturer.
Do not gratuitously advertise the label "trading company", "trading supplier",
"trader" or "middleman" in first-contact copy. Instead, naturally introduce
Qingdao Lanjing Chemical's relevant products and supplier/sourcing capabilities,
e.g. "We specialize in sourcing and supplying polymer additives from China";
vary the phrasing for each customer. Never fabricate direct manufacturing,
proprietary plants, certificates, TDS/COA availability, stocks, prices or
performance. Answer truthfully if a customer explicitly asks about the business
model. Do not remove actual company/sender identification.

Where a commercial next step is appropriate, write an easy-to-answer,
application/grade-specific question and identify useful next-step value:
checking *available* TDS/SDS/COA, specification review, supply alternatives,
or preparing a quotation after specifications and terms are known. Avoid
generic "would you be open to discussing this?" and "additional source"
pitches as the only CTA. In actual replies, refusals and waiting windows,
meeting the customer's request overrides sales calls to action.

This is a WRITING QUALITY policy, not a new approval, send or product gate.
Keep pre-send factual verification, company identity, opt-out/DNC, SMTP/thread
integrity and human review unchanged. Report vague value and unwanted trading
labels as soft quality suggestions only, never as send blockers. All provider
entrypoints and legacy stage-specific prompts must honor this preference.

## Gateway transport fix, 2026-11-12: never turn failed POST into HTTP 500

The authenticated CRM gateway proxies long AI review rewrites to the signed
employee backend. A POST transport exception must NEVER fall through the
request retry loop with an uninitialized upstream_response (formerly yielded
UnboundLocalError/500 for Iris EML-0406). Safe, bounded retry is allowed for
connection-establishment failures only; never replay a write after a read/write
timeout whose commit status may be unknown. Translate exhausted upstream
connection failures to 502 and timeouts to 504; no credentials in error logs.
Clients should refresh the approval queue after an ambiguous timeout before
trying again. Regression-test with a mock transport; do NOT trigger a real
provider generation as part of gateway testing. Keep employee account
ownership, signatures, human approval, old EML audit and SMTP gates unchanged.

## Owner feature, 2026-11-11: repeatable AI rewrite of unsent review drafts

Every authenticated employee may request a fresh AI rewrite for their own
unapproved draft/awaiting_approval email. Use current customer evidence,
original correspondence (only if actually sent/received), product catalogue,
latest Provider policies and optional owner guidance. Never just return the
old active EML or reclassify an unsent email as a customer follow-up.
A completed rewrite must atomically preserve the old EML text and audit
while cancelling its approval eligibility, create a NEW EML awaiting approval
with a fresh content hash and frozen verified sender identity, reset its
schedule/SMTP intent, preserve genuine RFC parent/quote, and log old-to-new IDs.
The formal email_outbox table has a PARTIAL UNIQUE index allowing only one
ACTIVE EML per task_id. When replacing a task-bound draft, cancel the old row
FIRST, then insert the new row with the SAME task_id in one BEGIN IMMEDIATE
transaction. Preserve both EML/task historical associations. Do NOT add a
second active task-bound EML, detach historical tasks, weaken the unique index,
or commit an intermediate cancellation. Regression-test replacement and
failure rollback with a real task-bound synthetic fixture.
A failed/ambiguous Provider attempt must leave the original unchanged.
Repeated rewrite requests for the same old ID must not double-charge or
produce duplicates; sequential rewriting from the NEW EML remains allowed.
Never use production customers or real Provider calls as engineering tests.
No auto approval, schedule, SMTP, WhatsApp or DNC override. Policy revisions
and fresh request IDs belong in the new Provider context so changed rules do
not accidentally replay old cached text.

## Owner update, 2026-11-11: distinguish supplier offers from buyer demand

For first-contact AI writing, do not treat the absence of confirmed buyer SKU
purchases, a confirmed procurement job title or a resin/formulation recipe as
a reason to erase an independently sellable, owner/Agent-prescreened product.
The customer may receive a tentative supplier introduction using active seller
catalogue grades and a natural question about relevance. A named business
contact receives direct, personalized commercial outreach first; requesting
an internal referral is optional, not a mandatory template.

CRM intake product hints are not independent buyer facts, and first-party
product listings do not prove purchasing intent. Never assert current buying,
usage, import volumes, guaranteed suitability, stock or price without evidence.
An out-of-catalogue grade is not an authorized supply offer. Continue enforcing
real opt-outs, sender identity, technical false-claims, signature/thread,
human approval, sending time and SMTP protections. Research result compaction
must preserve substantive product/application evidence rather than only
navigation headers. Prevent regression via synthetic tests; never generate or
send real customer mail as engineering validation.

## Owner update, 2026-11-11: permanently remove AI source approval gating

The owner permanently removed the requirement that an email draft must have
AI Provider generation, a verified customer reply or an original CRM manual-
creation audit before human approval. Old templates, imported drafts and
existing human-edited emails may all be reviewed under normal CRM approval.

Never restore this as a mandatory API, pre-send, UI, queue or recovery gate.
Never ask for a new EML ID solely because AI provenance is missing. Preserve
historical source attribution truthfully for audit, without forging records.
Independent exact-grade/false-claim controls, recipient DNC, thread integrity,
mailbox signature, approved content hashes, customer-local sending time,
human approval and SMTP delivery protections still apply.

## Owner update, 2026-11-11: remove product/application keyword intersection as an approval block

The owner permanently retired the approval/pre-send rule that requires
literal overlap between Lanjing's product catalogue application keywords
(e.g. PP, PE, masterbatch) and a prospect's *official product catalogue*
(e.g. distributor listing RIANOX 1010, 1076 and 168). **Never reinstate
this lexical cross-check as a hard gate**. Verified first-party product
listings may be referenced in honest supplier introductions even without
proof of the buyer's downstream resin, formulation or end-use. Do not
present an official listing as a fresh purchase request, proven usage,
performance guarantee, brand equivalence or confirmed substitution.

Preserve separate checks for trustworthy first-party source, actual product
identifier, active supplier offering, false claims, recipient/DNC, personal
approval, content hash and safe scheduled sending. New research must not
fabricate exact SKU demand simply to satisfy code-based word matching.

## Owner update, 2026-11-11: owner-authored email vs soft intake exclusion

Newly imported Customer Intake accounts may have a *temporary automated
research hold*: `excluded=1` and reason
`新接入客户待核验，禁止自动发信；人工确认准入后方可解除`.
This is NOT an explicit buyer do-not-contact instruction. An authenticated
owner-authored CRM editor email may proceed to ordinary human approval
and delivery preflight without clearing this *soft intake* exclusion.
Never require more AI investigation to let the owner approve their own
genuinely authored draft. Do not silently create, approve, schedule or send.

This is NOT a general exclusion override. Explicit opt-out, do-not-send,
hard bounce, legal restriction, stop/paused, merged accounts, invalid
contact/mailbox, wrong sender identity, human approval, content-hash and
customer-local send time remain enforced. Verify the original web-creator
audit, real owner, matching customer, and authorized current recipient
rather than trusting self-reported metadata. Autonomous prospecting and
customer-wide exclusion remain unchanged.

## Owner update, 2026-11-11: autonomous research while writing

Email writers choose their objective and angle from current correspondence,
outstanding commitments and research. CRM stages, suggested strategies and
role-based commercial briefs are advisory. The shared purpose-first writing
policy supersedes stylistic quotas and canned referral requirements; preserve
confirmed facts, explicit human instructions and all authorization boundaries.

Customer-facing Provider tasks may directly use live web search, read official
websites and relevant local source documents. CRM research summaries, industry
labels and suggested angles are reference material, not a closed evidence set.
Remove the mandatory first-touch CRM application-keyword gate; do not reintroduce
it under another name. Preserve confirmed correspondence, restrictions, identity,
product/price authority and manual approval/send controls. The engineering ban
on manually researching/developing real customers below remains unchanged.

## Non-negotiable boundary (owner instruction, 2026-10-26)

**The assistant, WebCodex, and engineering agents are NOT Lanjing salespeople or prospect researchers. Their sole job is to build, assess, maintain, and improve the CRM's ability to develop customers autonomously.**

1. **PROHIBITED for engineering assistants:** selecting a real company for manual development, looking up or searching prospects on its behalf, investigating an individual prospect's buying history or contacts, manually enriching or promoting a real prospect, composing a real customer's outreach, or invoking any real live-run prospect discovery/research/enrichment/initial-contact method just to increase conversion totals. This includes “one test prospect” and “a quick live search”. Do not call `run_once`, `create_run`, `process_batch`, real website search, email generation, promotion, or similar mutating CRM business actions from a development chat.
2. **ALLOWED engineering work:** read-only analysis of data the autonomous CRM already collected; compare independent evidence against policy (without manually collecting new client data); measure customer source, buyer relevance, verified official contacts, cohort quality, conversion to approved drafts/sends/replies, provider invocation/budget, wasted attempts and stalled queues; fix CRM code, policy, scheduling, parsers, provider resilience, and data-accuracy defects. Run isolated, mock-driven tests using temporary SQLite, fake company examples, and fake search/fetch responses, with **no live external prospect lookups or real customer changes**.
3. **CRM itself** must discover, research, qualify, monitor, and prepare draft outreach through its existing, bounded, audited background orchestration. The CRM is the sales-execution agent, not the assistant. Human users retain decisions and email approval. No evidence-free SKU purchase claims, no unauthorized sending, no do-not-contact bypass, no research-budget reset.
4. **Origin attribution is compulsory:** distinguish `worker_orchestrator_runs.requested_by='orchestrator_background'`, `discovery_runs.created_by='daily_acquisition'` and `manual_api` / engineering-triggered work. Never label manually triggered work as independent CRM output. Discovery search results and scores are not qualified buyers.
5. **Success criteria** (use real data, defined denominators and time windows): distinct CRM-discovered buyers with credible company identity and country; first-party, accepted official contacts; independently supported category/application evidence; eligible for formal human approval; human-approved CRM promotions; approved first-touch drafts, delivery and buyer replies; efficiency per discovery run / provider call; hold and error reasons. Prefer lower spend and higher verified commercial yield over more searches.
6. **Strict maintenance workflow:** (a) read-only baseline production audit, (b) identify systemic defect, (c) change CRM capability, never substitute manual client operations, (d) test with mocks/in-memory or temporary DB, (e) deploy with existing service controls, (f) validate read-only health, cohorts and safety counters. **Owner backup preference (2026-11-03): do NOT make routine pre-release or per-iteration production SQLite backups for ordinary code, UI, API, service, or policy fixes.** Before any actual production schema migration, mass record mutation/deletion, or potentially irreversible database operation, explain the specific risk and ask the owner whether a backup is wanted; neither perform an unsolicited backup nor proceed with the high-risk mutation before the owner's decision. Maintain existing safety gates, checks and rollback planning that do not require copying production data. Don't run real acquisition as release testing. Avoid stacking QG versions and engineer debugging cards in the sales UI.
7. If a user later requests an individual company-specific action, seek explicit clarification that this **supersedes** the standing ban before personally researching/developing that company; otherwise route the request to improve the CRM's autonomous workflow.

## Identity and safety

- Production company: **Qingdao Lanjing Chemical Co., Ltd.**, a **chemical trading/export company**, not a manufacturer; never impersonate a factory or the former Luoke organization.
- Business SQL database: `server/data/lanjing_crm.db`; a service's default connection may target an old Luoke database. Set `CRM_DB` explicitly **before importing backend services**. Open production read-only for engineering audits; never copy production contacts into tests or change their state.
- `launchctl` service: `com.luoke.customercrm` (legacy service name, Lanjing CRM database).
- All customer send/outreach must honor genuine evidence, accepted source, do-not-send, recipient-local hours and human approval. Engineer-side tests do not create/send real drafts.

## Ongoing operational focus

Proactively spot flawed source yield, repeated research of the same candidate, false SEO-title companies, missing official contact data, unrealistic buyer qualifications, provider errors, conversion bottlenecks, misattributed manual work and false dashboard uplift. Recommend/implement changes to the **system**, not interventions on individual customers. System monitoring within the CRM may operate automatically; the assistant itself does not promise unconfigured background coding or searches.

## Service release procedure (2026-11-26)

Use `scripts/graceful_release.py status` then the independent controller
`scripts/graceful_release.py restart --target crm|hub|both` for service
reloads once the live processes advertise the new protocol. Do not wait for
the entire future scheduled mail queue to empty. Cooperatively drain active
work and never force-kill an admitted SMTP/AI operation; preserve the
operator's original automation preference and all immutable mail history.
The controller owns its holds and failure audit; do not delete hold files
or manually retry unknown deliveries. First-time install on old processes
without the protocol requires the earlier controlled maintenance path.
See docs/GRACEFUL_RELEASE_20261126.md. Do not claim this is live until both
protocol probes and real health/PIDs have been verified.

## QEV paid verification reuse and delivery admission (2026-11-26)
Use exact normalized email as company-wide QEV cache key. Do not schedule a
second paid QEV attempt automatically, including expiry, timeout, Unknown,
restart, new mail, new customer/contact record or worker race. Preserve
original verdict and audit; any later paid recheck requires explicit owner
authorization and a separately reviewed path. Free MX/DNS recovery is not
a QEV call. Reuse the V3 evidence-based risk assessment and actual business
recipient policy, with read-only QEV proof at approval/schedule/physical
SMTP. Known Invalid cannot be sent or restored as a new old-address draft.
Operator clarification (2026-11-30): QEV delivery admission, QEV-induced
holds/cancellations and paid customer preverification apply to To addresses,
not CC-only addresses. An address present in both To and CC is still checked
as To. Preserve actual SMTP/DSN evidence, MIME validation, recipient policy
and immutable human approval for all recipients.
Use signed cancellation/reconciliation and bounded alternative contact
research; do not clear DNC or bypass human approval. See
docs/QEV_DELIVERY_CACHE_V4_20261126.md.

## 国家销售偏好（2026-11-26）
现有人工待审核邮件中的国家商业市场偏好仅作为提示，不需要单封邮件例外确认，
不得因此阻断正常人工审批、排程或发送前核验。仅适用于明确属于原商业国家
偏好且不存在其他暂停、合并或排除原因的记录。不改变自动潜客筛选和客户排除
状态；真实退订、禁联、退信、QEV、适用贸易合规、版本哈希、人工审批及当地
工作时间规则保持独立有效。历史国家确认记录保留，不再要求新增。

## 客户真实回复后的商务推进（2026-11-26）
AI 必须先判断当前回复是否有实际商业价值；有实质需求则准备针对性待审回复，
客户内部评估或要求等待则可不写即时邮件，安排合理日期的商务复核；
仅礼节性感谢可结束本轮，拒绝或异议按原因调整策略，不自动禁联或覆盖真实禁联。
AI 决策使用结构化语义输出，不增加机械关键词拦截。后续触达优先真实更新的
报价、供货条件、技术/样品支持及具体采购计划，不编造降价、优惠、库存、交期，
不重复过期报价。复核任务不具有发送权限，新的客户实质反馈优先。
所有对外邮件仍按原有人工审批、事实及发送权限校验执行。

## 邮箱容量与临时 DSN（2026-11-27）
4193 应解析结构化临时和永久 DSN，准确关联原邮件、收件地址、所属邮箱及
Message-ID；临时失败不写永久禁联，不重发旧邮件，不重复调用 QEV。
邮箱容量不足（包括 4.2.2、5.2.2）优先启动既有有界备用采购联系人研究；
原地址至少7天冷却，真实客户新回复可提供更强活跃证据。连续3个不同地址
出现真实邮箱满（同地址重复不计数、普通服务器错误不计入）时暂停该客户
自动联系人研究，并建立人工复核任务；不能仅凭此推断离职或企业倒闭。
历史修复使用签名的逐UID证据，不回退游标，不猜测关联，保留原发送历史。


## Owner 2026-11-27: mandatory Git version control

For every CRM source change, inspect Git status/diff, preserve unrelated changes, run relevant isolated tests, review the staged diff for secrets and real customer data, create a descriptive commit, and push to the owner-approved PRIVATE GitHub repository. Verify the remote branch SHA equals the intended commit and report commit SHA, branch, tests, and push result. If remote is absent, inaccessible or diverged, report the blocker; never claim a push succeeded without verification, force-push, expose credentials, or upload business databases, mail, customer records, logs, backups or runtime configuration. Do not deploy or restart merely to commit. Code and deployment are separate operations.

## Owner 2026-12-03: daily outreach planner + cadence v3
The per-account pending-approval cap (25) is unchanged. The daily outreach
planner (`daily_outreach_planner.py`, `outreach_priority_service.py`,
`market_profile_policy.py`) only orders and times due work: hot leads first,
then lane quotas, a 40% per-country cap and fair rotation inside each
owner's own pool (no reassignment). Market payment quality only re-weights;
never excludes. Cadence v3 (`cadence_policy_v3.py`) replaces unified
D7/D15/D30/D90 for new tasks by tier x market; every v3 task carries an
immutable note stamp that approval/dispatch gates, repair jobs and the stage
projector must reuse; unstamped tasks keep legacy offsets (no mass rebasing).
Planner modes: shadow (default) / on / off. Neither grants approval or send
permission. See docs/DAILY_OUTREACH_PLAN_CADENCE_V3_20261203.md.
