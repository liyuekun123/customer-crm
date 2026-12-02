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
