# A04 Native Antigravity Agent transport — 2026-12-02

Owner target: Neon primary for all important CRM AI tasks, Codex fallback,
Agnes lightweight route. Alex/Iris are both used by the owner. No raw inference
proxy, credential extraction, shared entitlement or API fallback.

Official docs reviewed: https://antigravity.google/docs/faq?authuser=1
https://antigravity.google/docs/cli/headless/
https://antigravity.google/docs/permissions?tab=cli

Baseline agy 1.5.21: SUCCESS/OK and exit 0 confirmed previously; public
research trials with 45s and 100s limits timed out without final output.
Do not claim research acceptance.

A04 adds dormant transport and mock executable tests: one complete named
Agent assignment, stdin NDJSON, pinned Neon, local schema validation,
sanitized failures, bounded timeout, reported usage, no retry after
uncertain execution. All tools denied for this sealed stage; actual permission
enforcement and stream-schema compatibility are NOT yet proven. No production
configuration, router, business data or service changes.

Remaining: A04 real protocol/isolation acceptance on synthetic input; A05
full existing task policy/schema integration; A06 verified public research
and SSRF-safe evidence tools; A07 native profile/UI and routes; A08/A09
admission, durable receipts, quota and safe fallback; A10 full mock-driven
business regressions; A11 safe production rollout. Preserve QEV, approvals,
database engine, outbound policy, and task semantics. No live customer data
or business operations in engineering tests. No production A/B.

## A04 real protocol acceptance — 2026-12-02

Observed with installed agy 1.5.21, synthetic inputs only:

- Combining --mode plan with --disable-slash-commands emits a warning
  that the former has no effect. An initial transport run timed out.
- A direct stream trial returned SUCCESS and exit 0 but two user turns
  and nested/mismatched response JSON. This is not an accepted result.
- Stream/Plan trial returned exit 0 and SUCCESS with finished_reason
  print_timeout, no structured result. Single-prompt Plan trial also
  timed out (exit 3). Terminal status alone is not authoritative.
- Working command: stream-json stdin/stdout, JSON schema, pinned Neon
  High, sandbox, explicit deny rules, disabled slash expansion, no Plan
  override. Direct isolated synthetic call returned the expected schema
  result in one turn (12.52604s, exit 0).
- Actual run_assignment on a fresh temporary workspace with restricted
  environment returned {"answer":"fixture"} in 10.544474s (exit 0).
  Reported usage: input 10521, output 331, thinking 314, total 10852.
- Synthetic permission canaries: read_file rejected by user-configured
  deny rule, marker did not appear in output; write_file and run_command
  likewise denied, no synthetic output file created. These trials prove
  local read/write/command rule enforcement, not every tool boundary.
- Transport checks the initialized model and permission mode, session
  continuity, single input step, no tool calls in the sealed stage,
  explicit timeout/error markers, and terminal schema/result consistency.
  No production routing or business mutation introduced.

A04 core live protocol and local permissions pass. Remaining before
production: prove MCP/browser/network isolation and conversation-retention
behavior, implement authorized public research in A06, and all A05-A11
integration, admission, receipt, UI and regression gates. Do not equate a
passing synthetic fixture with complete CRM readiness.

## Owner requirement — manual Provider switching (A07 mandatory)

Owner 2026-12-02: CRM must permit manual switching to any configured,
accepted/enabled Provider at any time, not only Neon. Default automatic
mode remains Neon primary, Codex fallback, Agnes lightweight. "Manual"
means the administrator explicitly chooses, not randomized routing.

Acceptance contract for A07:
- Provide a clear Manual / Automatic selector in the existing Provider UI.
- Manual selection is global for subsequent CRM tasks (both task groups),
  takes precedence over automatic priorities and task routes, and applies
  to Alex and Iris. It does not silently reenable a globally paused system.
- Preserve saved automatic priority and per-task routes; restoring Auto
  restores those exact routes, not defaults. No code edit or service restart.
- New admissions use the selected, configured and ready Provider; already
  admitted/in-flight work and durable receipts retain original attribution.
  Reject invalid/unconfigured selections; do not silently choose another
  Provider in Manual mode. Surface unavailable/quota wait explicitly.
- Existing signed admin authorization, external data confirmation,
  per-provider quota, business policies, audit, QEV and no-replay rules remain.
- Test manual switching in both directions with automatic routes present,
  restore Auto, global pause, in-flight receipts and unavailable providers.

Current gap: activate() rejects configured priority mode, and task_routes
can override active_id. The requirement is recorded, not implemented yet.

## A05 shared business task contract

Extract the existing sealed compatible-provider prompt assembly without
changing its semantic policy, original-source Skills, model view or schemas.
Native Agent isolated preparation uses exactly that shared contract with
existing provider-enabled, task allowlist, mandatory customer-copy policy
and QEV gates. All current task families are covered by synthetic tests.
Transport failures propagate without a second invocation; no model result
grants send or state mutation authority.

The A05 sealed contract is intentionally not live research. A06 must keep
the original native research policy, public-source evidence and permissions
for the owner-authorized research-capable tasks, not silently downgrade
them to sealed evidence-only execution. A08/A09 must add durable receipts,
admission and safe fallback before routing actual business data. No
production activation, configuration or database changes in this stage.

Acceptance: 12 registered task contracts exercised with synthetic inputs
and a mocked Agent transport (including actual task schemas and routed
Skill sources). 81 isolated unit/regression tests passed using the CRM
Python environment: A05/A04 transport, protocol, profiles, priority
failover, writing policy and usage policy. This is sealed-contract
acceptance only; autonomous research, routing, durable receipts and
production eligibility remain outstanding.

## A06 public research and evidence — partial acceptance 2026-12-02

Live isolated agy 1.5.21 test with public non-customer IANA documentation:
- Native search_web ACTIVE -> DONE observed, one search; final success,
  23.922407s. The model located the official Example Domains URL but
  explicitly reported read_url_content unavailable. Search is discovery,
  never independently verified original evidence.
- A separate single-URL probe declared read_url_content at initialization,
  but no page-read tool event occurred; model again reported unavailable.
  Final success/exit 0 does not establish a completed original read.
- A workspace-local .agents/hooks.json PreToolUse deny canary intercepted
  search_web before execution. Actual hook invocation and tool ERROR
  (denied by pre-tool hook) were observed. No global settings changed.
- Existing global MCP configuration is present; Python environment does
  not have the MCP package. Do not enable unrestricted MCP or change global
  servers. Workspace-scoped safe reader integration and isolation remain
  required. A06 does not authorize sending CRM data to untested tools.
- Exact synthetic conversation ID clean --dry-run matched a 576 KiB
  persisted conversation, without deleting anything. Temporary workspace
  removal alone does not imply conversation deletion. Retention policy
  and safe cleanup remain production gates.

Implemented server/antigravity_research_evidence.py: native search stream
activity validator with session/model/terminal status/exit-code checks,
bound ACTIVE-to-DONE/ERROR events, retrospective budget accounting,
and a separate task-scoped public original reader with exact host scope,
bounded reads, cached originals, content SHA-256, literal quote matching.
Model citations and completed search are never treated as original reads.
Reuse agent_web_tools.PublicHTTPS and the existing provider_profiles
verified public DNS resolver (all-Fake-IP-only authenticated DoH fallback;
private or mixed DNS answers denied; real public IP pinned to TLS).
No changes to existing shared networking or production routes.

Live independent HTTPS test initially rejected nonpublic_dns. After
reusing the existing verified resolver it successfully fetched the IANA
page (body SHA-256 3b8669627aee51b99102e51348e1d9c0b17fe949a481f3272b8f350b2a075c5f).
Literal original quote verified, unsupported quote rejected, cached repeat
verified. This is a successful standalone CRM public-reader test, NOT
evidence of an end-to-end Neon tool call.

108 isolated tests passed including 7 A06 tests plus existing public
web, transport, task contract, profile, priority, writing and usage tests.
Still required: workspace-local allowlisted read tool invoked by Neon in
the same full Agent assignment, enforce budget before calls (not just
retrospective audit), prove global MCP/browser/subagent isolation and
retention controls, integrate the existing native research prompt/evidence
contract, and then A07-A11. A06 remains in progress. A07 manual switching
requirement unchanged. No production data, settings, or service restart.

## A06 workspace public-tool integration — 2026-12-02

Official CLI MCP and hook references:
https://antigravity.google/docs/mcp?tab=cli
https://antigravity.google/docs/hooks?tab=cli
https://antigravity.google/docs/permissions?tab=cli

Rechecked the global MCP config: the file exists but is empty (0 bytes);
agy mcp list reports no configured servers. No global configuration edited.
New isolated module antigravity_public_tool.py exposes exactly one stdio
MCP tool (read_public_original), no resource or prompt access. Trusted
caller provides allowed host scope, exact public probe queries and budgets.
Workspace PreToolUse gate admits only the specified native search and
exact eager MCP tool, validates arguments, reserves budget before calls,
and denies browser, file, shell, delegation and other MCP tool requests.
The MCP tool independently enforces URL scope, pinned public HTTPS,
read budget, original evidence ledger and no credentials. A separate
workspace ledger retains read budget across MCP server reconnection.
Unknown or malformed gate requests deny. The CLI may ignore failing hooks;
therefore hook alone is not considered a proven production isolation
boundary. The exact-query allowlist is for this isolated probe, not a
replacement for autonomous business research.

Live probe 1: native search succeeded, eager MCP read was denied because
agy adds toolSummary to hook args. A synthetic deny-only probe captured
the actual argument envelope; the gate now strips only this bounded
string metadata field, preserving strict validation of real tool args.
Live probe 2: both search_web and mcp_lanjing_public_read_public_original
completed in the SAME agy conversation. The CRM reader opened the IANA
original, SHA-256 matches the previous independent fetch. Search took
2.733s; original read took 2.443s; gate budget recorded search/read once
each. One original ledger row. However CLI terminal SUCCESS/exit 0
reported num_turns=4, structured_output=null, elapsed 64.924s.
Consequently end-to-end business result acceptance FAILED; no verified
final model quote, no production routing. Do not confuse tool rounds
with independent user messages until exact stream semantics are verified.
The sealed transport remains unchanged.

114 isolated unit/regression tests pass, including 6 new public tool
tests, with read-budget reconnect regression. The reconnect change was
unit-tested after the live tool probe. A06 remains open: verify terminal
result contract for multi-tool research, full autonomous task input and
evidence binding, bounded dynamic research scope, hook failure isolation,
conversation retention and then A07-A11. Manual switching remains a
mandatory A07 deliverable. No production activation or API usage.

## A06 single-result native research acceptance — 2026-12-02

Live single-prompt (-p) test with CLI --json-schema reproduced the
problem: both tools completed, but CLI inserted three additional user
inputs and concatenated five JSON objects in response, num_turns=4,
no structured_output. Exit 0/SUCCESS alone is insufficient.
Official headless documentation:
https://antigravity.google/docs/cli/headless/

Successful alternative: one stdin NDJSON user assignment, no internal
--json-schema repair, explicit existing schema in the assignment, local
strict single-object JSON parsing and schema validation. Native agent
remains responsible for the whole assignment and its own tools. No
extra inference calls, proxy, recovery of fragments, or duplicate
JSON extraction. Real public probe: one native search, one MCP original
read, one user input, exit 0, final JSON valid, verified literal quote,
26.312172s. Hook budget and independent original ledger agreed.

Implemented antigravity_research_transport.py with isolated workspace
MCP and hook configuration, exact public scope, timeout, strict
terminal/session/model and local schema validation, tool-event and
budget/ledger reconciliation, plus explicit original quote validation.
Existing sealed transport unchanged. 118 isolated unit/regression
tests passed (4 new transport tests).

Actual new Python adapter live acceptance: 26.615386s, one completed
native search, one completed original read, literal final quote verified,
input 17144, output 980, total 18124, cache_read 19326, exit 0.
Both live tests used public IANA documentation, no actual CRM customers.

Scoped native research execution and final result contract pass.
This does NOT yet approve unrestricted dynamic research or production
activation. Remaining critical path: apply full existing task context
and bounded dynamic public research policy, independently verify
hook failure and MCP isolation, retain/clean only CRM-owned sessions;
implement A07 native profile and manual selection/restore Auto, A08/A09
admission/durable receipts/quota/failover, A10/A11 acceptance and rollout.
Owner wants earliest safe activation; no unrelated feature expansion.
Do not alter database migration or commercial policy.

## Owner override: manual-only Provider selection (supersedes automatic routing plan)

Owner explicitly requires manual activation only: one selected Provider for
all task families, no automatic priority/failover, no Agnes task split, no
automatic return to Neon. Neon is the intended first selection; Codex, Agnes
and any configured eligible API remain alternatives selected by the owner.
Quota failure waits for recovery or explicit operator selection. Preserve
global pause, independent quota state, prior receipts and in-flight attribution.
Retire previous auto settings atomically on explicit manual selection and keep
their configuration as historical metadata. Do not change current production
configuration in an engineering test. Before release require explicit single
Provider selection; legacy configuration compatibility exists only to avoid
an unintended switch during migration. No restore-auto UI or API.

A07 manual selector for existing configured profiles implemented first.
Native Antigravity profile type, production invocation and remaining dynamic
research/admission gates still require integration before enabling Neon.
Acceptance: 121 Python regression tests and 3 frontend selection tests
passed (Node 22; system Node 14 lacks node --test). Manual mode retires
automatic configuration, rejects automatic management API requests, and
selects the same profile for both task groups. Quota wait cannot invoke
another provider; pause and previous result receipts remain protected.
Frontend source has no automatic configuration or restore control.
This is development acceptance only; production settings are unchanged.

## A07 native Neon profile and administrator connectivity acceptance

Built-in antigravity-neon profile registered separately from HTTP API
profiles. Default model gemini-4-neon-high, owner-local official agy path,
no API key or URL configuration, no editing/deleting the built-in profile.
CLI presence and business activation readiness are distinct. UI and
backend refuse activation until native business admission and research
contracts are accepted. Saved-profile test uses one isolated synthetic
Agent assignment and a separate quota scope, honors the global pause,
reports actual model usage, never changes the selected Provider, and
never falls through to HTTP. Native production invocation remains gated.

126 backend tests and 4 frontend tests passed. Real saved-profile test
using isolated settings: MODEL_OK, 10.83s, total 10798 tokens, actual
model gemini-4-neon-high, selected profile and settings bytes unchanged.
No production database or customer context used. A07 management registration
and test entry accepted; activation remains a production integration gate.
Next: integrate existing admission, durable receipts and full dynamic
research scope; no automatic fallback stage (owner superseded A09).

## A08 native admission and durable semantic-task receipts

Implemented antigravity_business_runtime.py, reusing the existing quota
admission and atomic exact-input result receipt mechanisms. A separate
native execution lock serializes real CLI calls, including manual
connectivity tests, across processes. Initial limit: one concurrent Neon
execution, not a claimed Google subscription concurrency limit.
Per-provider quota state remains isolated. No model fallback.

One named assignment uses the existing task prompt, Skills, QEV and
business gate preparation and exact schema. Before returning, validate
the original business result, model, usage and session metadata and
commit a private durable receipt. Exact cached results retain their
original usage but are never counted as new calls. A definitive local
no-call can be rearmed; ambiguous post-start failures remain uncertain.
The nine existing research-enabled task types are explicitly refused by
this sealed lane, not silently downgraded. The three semantic tasks
are exercised in isolated fixtures. No production activation or routing
changes; native-specific receipt scope is separate from the shared
cross-provider logical receipt, which must be integrated before release.
Actual upstream quota-refusal classification still requires verified
Antigravity error evidence; a generic timeout is not quota exhaustion.

Live isolated task using existing classify_prospect_relevance_v1 schema
and synthetic company evidence: Neon High, relevant_buyer, 31.941004s,
input 13373, output 2946, total 16319. Exact subsequent request returned
the saved result with the same receipt ID, no second model call.
No CRM DB or actual customer accessed. 134 backend regression tests,
including manual probe/business execution lock and sealed task contracts,
plus 4 frontend tests. Remaining critical path: integrate the existing
logical receipt, native task-specific audit, bounded dynamic research and
worker evidence/budget accounting, then full regression and deployment.
No automatic fallback or unrelated features.

## A08 nine native research and writing contracts

All nine research-enabled task schemas now have an isolated native
research preparation and execution path, sharing the existing business
task instructions, central writing policy, original Skill excerpts,
QEV gates and durable admission/receipt mechanism. The prepared public
scope is explicit and trusted-caller supplied, not inferred from private
messages or supplied by model output. In dynamic mode the Agent can
combine approved public words with an identity anchor, within existing
budget ceilings and the independent exact-host public reader. Fixed
public probes keep their prior semantics. Source/search attempts,
actual successful reads, original excerpts and checksums persist in
private receipts; only source metadata and counts are exposed in
returned activity. Research.sources claims are checked against the
originals actually opened, not search snippets. Prospect and procurement
candidate evidence still needs the existing worker's verification/QEV.
No-tool downgrading of research-enabled tasks remains prohibited.

Live acceptance using public non-customer IANA documentation, actual
research_prospect_business_v2 business schema: Neon High, 66.458897s,
not_fit, two original page reads, three literal evidence matches,
input 21661, output 5178, total 26839 tokens; outbound_authorized=false.
Exact repeat reused the persisted result. No search was needed on this
particular run because the Agent followed known public URLs first.
Dynamic query vocabulary/budget behavior is unit-tested; prior A06
live probe separately verified native search and MCP read together.

All twelve task contracts now execute through the isolated durable
runtime (nine research/writing plus three semantic), with synthetic
transport tests for each. This is NOT production readiness. Native
research still requires trusted scope construction from public business
facts, approved local reference retrieval, worker-level budget and
evidence accounting, cross-provider logical receipt/audit integration,
actual CLI quota-refusal evidence and session retention/isolation gates.
Do not claim unrestricted research or live acceptance of all nine
business tasks. No production settings/data touched, no auto fallback.

## Unified native Provider dispatch and audit integration

The existing manual-only profile configuration can represent the built-in
native profile (never an HTTP credential record). A dedicated source-code
release gate, native_activation_ready(), remains False. Even a persisted
native selection cannot call the model while that gate is closed, and no
other model is selected in its place. Isolated tests explicitly patch the
gate, use temporary configuration and receipts, and mock model transport
and audit persistence. Selecting Neon requires explicit external-context
confirmation. Native profile mode and readiness are distinct from HTTP.

The existing _codex_request logical-receipt boundary invokes the native
route, which prepares the original business contract, uses native admission
and the exact-result receipt, and maps real usage and tool counts into the
existing audit fields. Replaying a completed result does not re-invoke the
model; switching Provider cannot replay a result of a different profile.
New native execution is recognized by first-touch, procurement, mail
validation and provider-usage statistics. Prospect Worker no longer routes
native profiles into the HTTP prefetch branch.

The initial trusted public scope builder reads only structured company
identity fields (company_name/name and official_domain/domain), not contact
emails, private correspondence or model-discovered URLs. It rejects
conflicting or invalid domains, uses the recorded domain and www counterpart,
and enforces the supplied search/source budget and remaining source attempts.
For contexts lacking a budget, the provisional ceiling is two searches and
four reads. This is an implementation limit, not a new commercial rule.
Missing domain or exhausted scope currently yields a definitive no-call;
optional research for writing without a known domain still needs a proper
zero-network scope. No arbitrary local-reference pointer is dereferenced.

Acceptance: 165 native/provider/audit unit tests, 108 existing prospect,
first-touch and procurement regressions, plus frontend selection tests.
Existing tests emitted unclosed SQLite connection ResourceWarnings, not
test failures. No actual CRM customer was used; no production setting was
changed. Remaining release blockers: durable Worker reservation of native
source attempts including interrupted requests; reuse actual originals
under the existing prospect/contacts verification policy; optional-research
contexts without known domains, safe discovery of additional public hosts
and full approved local context retrieval; session ownership/retention,
hook isolation and authoritative quota-refusal classification. Complete
these before opening the release gate. No automatic failover stage.

## Prospect Worker source-budget and original-receipt integration

The native prospect research path now reserves the bounded source allowance
in the existing owner-scoped task note before starting the Agent. Settlement
uses the validated receipt's actual read-attempt count and releases unused
capacity only after a confirmed outcome (zero on a definitive no-start).
Interrupted or uncertain calls retain the reserved maximum conservatively.
Reservation and settlement use conditional updates against the existing
claimed task; no database schema or migration change. Settlement is
idempotent and a changed owner/claim cannot authorize another call.

The Worker retrieves the completed private native receipt, verifies its
checksum, schema, scope and exact candidate evidence binding, and uses
the stored original excerpt with the existing first-party/secondary
verifiers. It neither fetches the page again nor charges a second source
attempt. Missing or corrupted evidence receipts require review. The
native reservation ledger survives normal task-note persistence.

Four existing context-oriented writing lanes (reply analysis, follow-up,
WhatsApp reply and opportunity WhatsApp) can now execute with a zero
search/read budget when the official domain is absent or the budget is
exhausted. They do not expose the workspace public reader and cannot
claim newly researched sources or completed research. Required research
and first-contact tasks retain the existing no-call gate. This is a
bounded code-level policy; actual CLI isolation and hook failure behavior
still require release acceptance.

Acceptance: 276 backend tests passed, including an isolated prospect
Worker end-to-end fixture with the real admission, receipt and database
note logic but simulated native transport. One original read charged
exactly once and the second network fetch was not called. The tests also
cover owner mismatch, unresolved reservation, idempotent settlement,
and rejection of fabricated completed research in a zero-network lane.
Existing SQLite ResourceWarnings remain; no failures. No live customer
data, production settings, QEV purchases, sends or restart.

Remaining release blockers include procurement-side evidence/budget
integration, approved local-reference retrieval, safe additional public
host discovery, actual CLI isolation/session retention, quota refusal
classification and final live acceptance. Native activation remains
closed; manual-only Provider selection remains the owner requirement.

## Procurement native research integration

Read the existing public_company identity projection and preserve the
procurement original-document ceiling (MAX_DOCUMENT_FETCH) for the native
research assignment. Existing local source discovery stays unchanged.
The procurement verifier receives original excerpts from the completed,
checksum-verified, task/schema/contacts-bound native receipt rather than
fetching model citations again. A missing original remains an unverified
hint; existing person/role/email association, contact purpose, QEV and
outreach authorization rules are unchanged. Persist native activity
counts in the current coverage structure and existing audit, without
database schema changes.

Before a new procurement native launch, persist an owner-attributed
running provider audit using the same audit ID that the terminal update
will replace. Record the authorized search/read ceiling. Failure to
record admission blocks the model call. Started-but-unconfirmed requests
count conservatively toward the existing daily model budget; completed
receipt replay does not take another slot. Fix known pre-launch quota
refusals to rearm rather than mark an unstarted native request uncertain.

Acceptance: 323 backend tests, including two new simulated native
procurement integration tests, passed with process-local CRM_TEST_MODE=1
required by the existing isolated finalization test module. Initial
expanded run without that flag failed the existing isolation gate; no
gate was removed. The new tests verify real request/receipt routing,
budget calculation against a temporary audit table, original text reuse,
name-only evidence, tampered candidate rejection and no second fetch.
Audit persistence in these tests is injected; live database and actual
Neon procurement model acceptance remain release gates. No customer data,
paid QEV, production configuration, sends, restart, or automatic switch.

Remaining release blockers: approved local-reference retrieval, safe
additional public host discovery, actual CLI isolation/session retention,
authoritative quota refusal, live full-task acceptance and release.

## Reference scope and live acceptance batch

Use the original, existing customer-scoped context projection inline, not
arbitrary local filesystem references. Record its content hash and byte
count in the native audit. Regression verifies a synthetic 120KB history
is delivered without dropping any records. Unresolved local references
remain rejected; inputs exceeding the native transport ceiling are not
silently truncated. No additional mailbox/database access is authorized.

Previously independently verified secondary prospect originals may be
reopened by exact safe HTTPS URL, under the existing source budget. The
native pre-tool gate, actual reader, redirect check and result verifier
share the same scope. Other pages on that secondary host, model-reported
links and private/query URLs remain unauthorized. This does not authorize
arbitrary newly discovered third-party domains or change buyer evidence
standards.

Live native procurement assignment (IANA public documentation, not a
customer): one original read, one verified source, no invented contacts,
valid existing CRM business schema, 28.460073s and 20310 total tokens.
No real contact or QEV purchase. The 326 backend and 4 frontend regression
tests pass. Live synthetic customer-reply analysis also passed: 41.65966s,
15729 total tokens, no network tool calls, research.status=not_needed,
history source hash present. The new conversation's exact UUID matched
one conversation in official CLI cleanup dry-run; no conversation deleted.
The native production activation gate is still closed pending
session-retention/isolation acceptance and reliable quota refusal handling.

## Final acceptance: error handling, credit guard and session isolation

Official references:
https://antigravity.google/docs/settings
https://antigravity.google/docs/changelog
https://antigravity.google/docs/permissions
https://antigravity.google/docs/subagents?tab=cli

Both native transports pass useG1Credits=false as a per-invocation
setting, not a change to the owner's global settings. Private bounded
stderr handling recognizes a single structured nonzero AGY_ERROR with
canonical status; raw stderr is not logged or returned. RESOURCE_EXHAUSTED
places only Neon in a conservative resource wait, not a claim that Ultra
subscription credits are exhausted. The started request remains uncertain,
not automatically retried or switched. Generic timeouts, arbitrary prose
and malformed or contradictory error envelopes do not trip the quota
guard. Synthetic tests cover the structured error format; an actual
upstream exhaustion response has NOT been observed.

Live synthetic MCP canary: the normal workspace pre-tool gate intercepted
one unauthorized tool attempt (ACTIVE -> ERROR); the canary did not write
its own harmless marker. A separate deliberately failing hook fixture,
with the explicit CLI deny rule mcp(fixture_canary/*), also blocked the
canary (ACTIVE -> ERROR), with no marker. This proves two specific
denial paths, NOT that all inherited global MCP tools are isolated.

Official custom primary Agent allowlist trial using search_web and the
workspace reader FAILED on installed agy: exit 3/ERROR, 60 exposed tools,
the workspace reader was not present, no tool execution or original read.
Do not treat the documented custom agent tool list as a proven primary
Agent allowlist in this installed version. The production gate remains
closed until inherited MCP/delegation and hook-failure isolation are
independently verified using a supported restriction. No permissions
bypassed, no global configuration modified, no customer data used.

Receipt-bound session preview now verifies a completed native receipt,
checksum, model and exact UUID, and calls only official clean --dry-run
with that exact ID under the native execution lock. No arbitrary session
ID or global age-based deletion is accepted. Retention/deletion remains
an explicit operator policy, no automatic deletion has been enabled.
Live synthetic relevance judgment passed in 13.971912s with credits
disabled in the invocation, and its own completed receipt matched one
conversation in the CLI cleanup preview. No session was deleted.

329 backend and 4 frontend tests passed. No production configuration,
customer records, database structure, PostgreSQL migration, or service
restart. Remaining release decision: actual global tool isolation,
bounded additional-host discovery, observed native quota error contract,
retention policy and remaining live business acceptance. Keep manual-only
selection; do not bypass the release gate or silently downgrade research.

## Owner scope reduction: focus on capabilities and essential release gates

Owner requests fewer artificial restrictions to preserve autonomous model
quality. Supersedes exhaustive CLI feature acceptance: actual subscription
exhaustion, automated conversation deletion, new third-party source
features and per-tool exhaustive testing are not first-release gates.
Do not deliberately exhaust Ultra or build unrelated functionality.
Existing manual-only selection, business/QEV rules, private data boundary,
authorized public research budgets, and durable single-result validation
remain mandatory. Do not use a hidden downgrade or automatic fallback.

Both transports now perform a before-payload CLI initialization check,
verify the empty inherited MCP/plugin/custom agent inventory, and use
the workspace pre-tool policy. Removed the provisional hardcoded CLI
1.5.21 version and exact 60 built-in-tool manifest requirements; native
built-in inventory changes alone are not rejection reasons. Unexpected
external MCP entries, inherited customizations, wrong workspace/model or
permission mode still block before business input is sent. These checks
are not proof of universal isolation if a native tool bypasses a hook.

Sealed classification tasks now use the already proven single terminal
JSON contract with CRM-side schema validation instead of CLI schema
repair, which had produced four turns and no structured result even on
simple synthetic tasks. No fragment extraction or model retry. Live
synthetic sealed result accepted in 4.163794s with a single JSON object.
Public search accepts either the known domain or the full authorized
company name as anchor, and expands the public purchasing/industry
vocabulary. It no longer requires the domain in every query. The public
vocabulary boundary and existing HTTPS URL authorization remain; arbitrary
private-context queries and untrusted URL egress are not newly authorized.

Live research with the public company-name anchor, one search and one
verified original, passed in 22.944353s. 330 backend regressions and
4 frontend tests passed. The first release is still gated by
essential isolation and stable actual result delivery; no further
nonessential features should be added before release. No production
configuration/database change, real-customer test, send or restart.

## Preserve normal output and existing public research context

Owner reiterates that normal model output and autonomous business judgment
must not be impaired by artificial restrictions. Keep the CRM's existing
business rules, evidence and approval authority; avoid additional lexical
or stylistic quality gates. Both native transports accept a complete
schema-valid JSON object enclosed in a single Markdown fence, without
rewriting any content or extracting fragments. Multiple objects, extra
prose, invalid JSON and wrong field types remain rejected. Procurement
research may use the existing public company aliases and country and
reopen the exact original URLs already opened by its trusted Worker,
including third-party pages. These sources are not automatically verified
contact or purchase evidence. Unopened model leads do not grant arbitrary
third-party egress. Public query vocabulary and safe URL constraints
remain in the current implementation.

Live synthetic follow-up using generate_customer_followup_v1: 42.945252s,
18041 total tokens, send_candidate, research.status=not_needed, AO-1010
focus, natural English follow-up asking whether technical specifications
would be useful, without invented price or lead time. No network tool
calls and no real email/customer. 333 backend and 4 frontend tests passed.
No production activation, settings changes, send or restart. This is
writing-quality acceptance on one synthetic fixture, not proof of full
production isolation or every writing scenario.

## Independent research capabilities and missing-domain discovery

Native search and original-page reads now use their independent existing
budgets. Exhausting one does not discard the other. Dedicated prospect
and procurement research may search a known public company name when
its domain is not yet known, or reopen previously authorized exact URLs.
Unknown newly discovered URLs are still leads, not original evidence.
The existing first-contact writing identity prerequisite and optional
context-only writing behavior are unchanged. Zero-read reservations are
valid and settle to zero; no additional source budget or schema change.
The name-only anchor requires a full approved company name, and ordinary
website-discovery vocabulary includes website/homepage/site. The prompt
describes only the available research capabilities. Do not count search
snippets as verified original evidence or bypass the CRM's contact and
outreach gates.

An initial live public IANA search was rejected by the prior vocabulary
constraint on "website"; fixed and repeated on the synthetic fixture.
Live search-only with no known domain or read allowance: passed, 23.363118s,
one search, zero original reads. Live original-read-only with zero search
allowance: passed, 18.541306s, one verified original, zero searches.
335 backend and 4 frontend tests passed; the final targeted 43-test
rerun passed after the vocabulary correction. No actual customer, send,
production settings, DB schema change, migration or service restart.
Native activation remains gated on essential production isolation;
do not add nonessential restrictions or pretend arbitrary public query
and newly discovered URL access are already fully supported.

## A10/A11 initial manual release decision

Owner requests fast activation and a reduced initial acceptance scope.
Existing mandatory business policy, manual-only selection, result receipts,
source budgets, independent HTTPS reader, native deny rules, workspace
pre-tool gate and before-payload inventory check remain unchanged.
No new lexical or stylistic output rules.

Actual CLI negative canaries, synthetic files and public IANA query only:
with a deliberately failing hook, native read_file and run_command both
reported ERROR, no test file contents exposed and no marker written.
First assertion incorrectly expected view_file; corrected run exited 0.
The separate failing-hook public search_web canary also reported ERROR,
not DONE, and exited 0. Together with previously passed explicit MCP deny,
scoped reader, actual search, business JSON, and Worker regressions,
these meet the reduced essential first-release acceptance. They do not
prove every possible future CLI behavior or universal sandbox isolation.
Real upstream quota exhaustion, automatic conversation deletion, and
unrestricted new third-party discovery are not first-release gates.

Open the built-in Neon profile for explicit manual selection only.
No production Provider selection is made by the release; operator
confirmation remains necessary and runtime admission may still block
an invalid local CLI state. All twelve contracts have isolated coverage;
only representative task families have real CLI acceptance. Continue
evaluating quality and operational behavior after manual selection.

## Production follow-up: execution time, audit recovery and budget reconciliation

Initial production monitoring after manual activation found valid semantic
and follow-up results alongside unconfirmed results. Several uncertain
receipts took approximately 120–130 seconds; the old audit error text
discarded detailed transport reasons, so not every historic error can
be attributed to a timeout. Set the default production semantic allowance
to 180 seconds and research-enabled assignments to 300 seconds. Retain
the original no-replay policy for uncertain outcomes. Persist transport
failure codes in native receipts and terminal audit metadata; distinguish
process timeout from I/O failure.

Terminal native audit metadata is durably written to a private local
outbox before the database write, and replayed by exact audit ID on
subsequent native calls and orchestrator notification cleanup. A temporary
SQLite write lock must no longer silently lose newly generated terminal
audit records. No model invocation or business task is performed by
replaying the audit. Historical audit gaps are not guessed or rewritten.

Reconcile tool attempts using the trusted hook's per-argument fingerprint
and allow/deny decisions. A rejected tool proposal does not consume a
research allowance or invalidate an otherwise valid final result.
Approved search attempts remain conservatively charged; actual original
reader attempts are counted at the independent reader boundary. Continue
requiring explicit approval for every successful tool event and exact
original-page evidence. No private query or arbitrary URL authorization
is added.

Acceptance: 339 backend regressions and 4 frontend tests passed. A real
public non-customer Neon fixture passed in 35.31 seconds with one approved
search, one reader attempt and one verified original. Temporary SQLite
writer-lock regression verified durable audit recovery without re-inference.
No historical uncertain request was automatically replayed.
