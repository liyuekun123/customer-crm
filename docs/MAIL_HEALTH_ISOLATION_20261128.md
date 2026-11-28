# 4193 policy drift incident and isolation plan (2026-11-28 CST)

## P0 recovery
P3 was edited in the live source tree, so the existing fail-closed policy
stat check correctly paused 4193. The old release status incorrectly
reported drain capability as business health. Preserve that safety check.
At 06:47:30 first drain began, 06:48:00 timeout before any restart, holds
removed. At 06:48:16 second coordinated release began. Hub new PID 86995,
CRM new PID 87015; completed 06:49:20. Source 3f07b7d46a63d32b3dca05a6cb9fbfdb896c0b39.
Actual business HTTP 200 both, hub policy current and scheduler resumed.
Maintenance about 64 seconds; not zero downtime. No schema migration or
manual mail dispatch/replay. 011505 still failed inbound during recovery.
Natural ORC-011506 06:53:06--06:59:09 completed all 12 steps.
06:59:53 four signed account streams healthy, ages 31/29/35/33s,
no findings. P0-1 through P0-4 verified.
Pre-release expanded regression: 80/81, one legacy frontend static
assertion also fails against original tracked baseline a6af7d7
(test_ui_approves_unbound_cutover_only_after_personal_rebind; it asserts
two literal JS expressions absent from baseline). Not waived as a new
business test; do not claim full suite passed.

## P1-1/3 release controls
[x] status separately reports launchd PID, drain acknowledgement, holds,
real business HTTP status/health and safe 4193 policy flags. 503 never
green. These checks do not attest account-specific signed inbox freshness.
[x] source promotion accepts exact full base/target SHA and clean main,
requires fast-forward, checks again after both holds acquired, applies
source before restarting hub then CRM, verifies the target again before
each restart and reopening. Failed source apply/start retains holds;
never automatically reset or clear. CLI requires explicit reviewed-code-only
confirmation. This is not authorization for production schema migrations,
data cleanup or unreviewed startup writes. Test candidate code in isolation
and review changes including startup effects before promotion.
[x] isolated temporary Git repo and mocked service tests for promotion,
dirty/wrong SHA rejection, failure after source change, and 503 health.
Production promotion path not yet exercised with a new runtime revision.

Development must use a separate Git worktree/branch. Production main is a
release checkout, NOT an editing/testing checkout. No shared production
runtime directory, .env, mail credentials or database symlinks. Explicit
CRM_TEST_MODE=1 with temporary fixture databases, no live outbound/AI calls.
Use the production read-only audit commands from the production checkout,
not a dev default DB. Commit and push development branch, verify remote
SHA, review exact diff and test evidence; then coordinate a deployment
from production checkout. Example (placeholders are full SHA values):
```
.venv/bin/python scripts/graceful_release.py deploy --expected-base BASE_SHA --commit TESTED_SHA --reviewed-code-only --timeout 180
```
Only after successful deployment push main and verify remote main equals
the deployed revision. Do not run git pull/checkout/merge of runtime files
in production while processes are running. No automatic restart on every
save, no disabling runtime policy checks. All collaborating agents must
follow this protocol; Git is not a security boundary against arbitrary
external editors. After release verify actual 4180/4193 HTTP readiness,
signed replies AND bounces for every account and a natural complete cycle.

## P1-2 account isolation (implementation gates)
Current _signed_cutover_inbound_preflight returns globally false if any
account audit finding. It deliberately protects follow-up decisions against
unseen replies/DSNs. Do not replace global false with true.
- A: compute a verified owner/mailbox-specific health decision, require
  both streams fresh and signed, exact active unique owner and commissioned
  account. Unknown/missing/ambiguous identity and shared trust, DB or
  transport errors must fail closed. Report account-level failure reason.
- B: independent inbox worker attempts each commissioned account/stream
  even if a previous account raises an operational error; preserve lease,
  token, signed cursor and existing cutover. No fallback to legacy IMAP.
- C: inventory each existing lane and dependencies; scope general task,
  prospect, gate and daily acquisition admission plus nested mutations by
  owner AND mailbox at claim and before durable effects; never use stale
  run-level scope as send authority. No shared quota/ownership reassignment
  or follow-up on failed account. Independent research with no outreach,
  notifications and read-only workbench can be explicitly reviewed separately.
- D: global 4193 stale policy/signer, DB or identity registry failure must
  remain global fail-closed. Healthy-account lane continues ONLY if its
  complete chain can prove scope. No automatic approval, schedule or send.
  Maintain per-account incident and recovery evidence; partial run must
  not be reported as complete. Backoff failed mailbox and recover only
  after fresh signed replies and bounces.
- E: synthetic multi-account tests: Alex down/Iris healthy, reverse,
  one-stream failure, expired/revoked identity, ambiguous owner, missing
  pin, shared outage, scope changes mid-run, exceptions in one mailbox,
  no cross-account writes or queue claims, recovery. Then code-only release
  through controlled source promotion and natural production verification.
P1-2 not complete until scoped downstream lanes and end-to-end tests pass.

## 2026-11-28 P1 first-batch closeout
- A/B core implemented: independent verified owner/mailbox scope with both
  mandatory signed streams; shared hub/trust failure rejects all. Revoked
  mailbox identity during tick no longer starves other commissioned account.
  Existing leases, cursors and no-legacy-fallback policy remain intact.
- Normal unified preflight now explicitly probes real loopback 4193 business
  health even with recent scans. Global fail-closed remains in force.
  Partial run counts/logs accurately identify completed steps.
- C-1 isolated prospect first-touch pilot: one reviewed contact at most per
  partial cycle, owner/account/signed health revalidated before claim, before
  provider, and before persistence. Wrong mailbox insert rolls back; no
  automatic approval/schedule/send, no automatic replay after revocation.
  A dedicated CRM_MAILBOX_ISOLATION_FIRST_TOUCH_ENABLED=1 commissioning flag
  is required; absent/0 defaults to disabled. This is intentional for the
  first production release: synthetic tests include mocked provider and
  constructor, not full production business end-to-end proof.
- Added previously ignored M661 pure synthetic transport source to Git;
  byte-for-byte same as local production copy, no credentials or actual
  external transport. Clean worktree dependency tests now run.
- Final 179/179 regression (29.754s) on current main merged into isolated
  p1-mail-isolation, including the disabled-pilot negative test, signed health,
  4193 release guard, native inbox, orchestrator and attachment intent.
- User decision: close this first batch and resume database upgrade P3.
  C-2 general tasks, C-3 research, C-4 gate recovery, C-5 acquisition, D
  full per-account alerts/recovery, E end-to-end scoped write/approval tests
  remain a separate backlog. Do not enable the pilot or declare full fault
  isolation before E. The original global commercial fence remains for
  unreviewed lanes. No production schema migration.
