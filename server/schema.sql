-- 客户跟进系统 · SQLite schema (v2)
-- 对齐 docs/客户跟进系统-设计文档-V1.md §4
-- v2 变更（UP-01..UP-20）：状态原文/时区/集团/来源行号/合并去向、联系人核验与主备、
--                        事件批次与意图与退信、任务分类、报价明细、变更审计、全文检索。
PRAGMA foreign_keys = ON;
-- Persistent AI/Human clarification checkpoint. No send/approve privileges.
CREATE TABLE IF NOT EXISTS ai_reply_clarifications (
  id TEXT PRIMARY KEY,
  inbound_id TEXT NOT NULL REFERENCES email_inbound(id),
  customer_id TEXT NOT NULL REFERENCES customers(id),
  analysis_id TEXT REFERENCES email_reply_analysis(id),
  task_id TEXT REFERENCES tasks(id),
  round INTEGER NOT NULL CHECK(round BETWEEN 1 AND 2),
  source_hash TEXT NOT NULL,
  questions_json TEXT NOT NULL,
  answers_json TEXT NOT NULL DEFAULT '[]',
  state TEXT NOT NULL CHECK(state IN
    ('pending','answered','resuming','completed','stale','manual_review')),
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at TEXT,
  last_error TEXT,
  resumed_outbox_id TEXT REFERENCES email_outbox(id),
  created_at TEXT NOT NULL,
  answered_at TEXT,
  updated_at TEXT NOT NULL,
  UNIQUE(inbound_id,round)
);
CREATE INDEX IF NOT EXISTS idx_ai_reply_clarification_state
  ON ai_reply_clarifications(state,next_retry_at,updated_at);


-- P3: persistent low-output observation and a bounded recovery cooldown.
CREATE TABLE IF NOT EXISTS acquisition_idle_recovery (
    scope TEXT PRIMARY KEY,
    last_attempt_at TEXT,
    last_action TEXT,
    last_reason TEXT,
    last_result_json TEXT,
    updated_at TEXT NOT NULL
);

-- Bounce replacement-contact recovery is a bounded, audit-friendly research
-- workflow.  It NEVER grants new-recipient send approval.
CREATE TABLE IF NOT EXISTS email_bounce_contact_recovery (
    id TEXT PRIMARY KEY,
    bounce_id TEXT NOT NULL UNIQUE REFERENCES email_bounces(id),
    customer_id TEXT NOT NULL REFERENCES customers(id),
    old_outbox_id TEXT REFERENCES email_outbox(id),
    old_email TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    next_attempt_at TEXT,
    last_attempt_at TEXT,
    recovered_contact_id TEXT REFERENCES contacts(id),
    replacement_draft_id TEXT REFERENCES email_outbox(id),
    evidence_json TEXT NOT NULL DEFAULT '{}',
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_bounce_recovery_due
    ON email_bounce_contact_recovery(state,next_attempt_at);

CREATE TABLE IF NOT EXISTS customers (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    norm_name       TEXT,
    domain          TEXT,
    aliases         TEXT,
    country         TEXT,
    region          TEXT,
    tz              TEXT,               -- IANA 时区，如 Asia/Seoul（UP-07）
    customer_type   TEXT,
    size_match      TEXT,
    priority        TEXT,
    score           INTEGER,
    status          TEXT,               -- 受控状态（UP-01）
    status_raw      TEXT,               -- 归一前的原文，审计用（UP-01）
    lifecycle_state TEXT,               -- 标准客户生命周期（V3兼容迁移）
    lifecycle_source TEXT,
    lifecycle_updated_at TEXT,
    account_tier TEXT,                  -- Policy V2 P2-01；P2-02 前保持 NULL
    relationship_state TEXT,            -- Policy V2 shadow relationship；P2-02 前保持 NULL
    relationship_reason TEXT,
    relationship_updated_at TEXT,
    group_name      TEXT,               -- 品牌 / 集团关系
    owner           TEXT,               -- 业务负责人，如 Alex Li / Iris Sun
    source_ref      TEXT,               -- 原来源表行号 / 原编号
    send_local_time TEXT,               -- 客户当地推荐发送时刻 HH:MM，默认 09:00
    source_primary  TEXT,
    sources         TEXT,
    excluded        INTEGER NOT NULL DEFAULT 0,
    exclude_reason  TEXT,
    stop_reason     TEXT,               -- 人工停止开发原因（受控词表）
    stop_note       TEXT,               -- 停止开发判断依据/备注
    merged_into     TEXT,               -- 被合并到哪个客户（UP-14）
    notes           TEXT,
    profile_md      TEXT,
    first_touch_at  TEXT,
    last_touch_at   TEXT,
    created_at      TEXT,
    updated_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_customers_norm    ON customers(norm_name);
CREATE INDEX IF NOT EXISTS idx_customers_domain  ON customers(domain);
CREATE INDEX IF NOT EXISTS idx_customers_status  ON customers(status);
CREATE INDEX IF NOT EXISTS idx_customers_lifecycle ON customers(lifecycle_state);
CREATE INDEX IF NOT EXISTS idx_customers_priority ON customers(priority);
CREATE INDEX IF NOT EXISTS idx_customers_excluded ON customers(excluded);
CREATE INDEX IF NOT EXISTS idx_customers_merged  ON customers(merged_into);
CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_prospect_source_ref_unique
ON customers(source_ref)
WHERE source_primary='Prospect Discovery'
  AND source_ref IS NOT NULL AND trim(source_ref)<>'';

-- Owner-confirmed first-hand buyer conversation evidence from an uploaded
-- business card: not official web proof, PO, verified grade usage, or send
-- authorization. A separate manual communication task may refer to this.
CREATE TABLE IF NOT EXISTS crm_card_application_evidence (
    id                  TEXT PRIMARY KEY,
    customer_id         TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    owner_user_id       TEXT NOT NULL,
    source_kind         TEXT NOT NULL,
    product_code        TEXT NOT NULL,
    card_excerpt        TEXT NOT NULL,
    separate_need       TEXT,
    historic_quote      TEXT,
    contact_id          TEXT REFERENCES contacts(id),
    manual_task_id      TEXT REFERENCES tasks(id),
    source_status       TEXT NOT NULL DEFAULT 'owner_confirmed_card_notes',
    confirmed_at        TEXT NOT NULL,
    UNIQUE(customer_id,product_code,source_kind)
);
CREATE INDEX IF NOT EXISTS idx_card_application_evidence_customer
    ON crm_card_application_evidence(customer_id);

CREATE TABLE IF NOT EXISTS contacts (
    id             TEXT PRIMARY KEY,
    customer_id    TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    name           TEXT,
    role           TEXT,
    role_class     TEXT,
    level          TEXT,
    email          TEXT,
    email_type     TEXT,
    phone          TEXT,
    whatsapp       TEXT,
    wechat         TEXT,                 -- 微信账号（与 WhatsApp 独立）
    email_status   TEXT,
    is_primary     INTEGER NOT NULL DEFAULT 0,   -- 推荐收件人（UP-06）
    is_fallback    INTEGER NOT NULL DEFAULT 0,   -- 回退收件人（UP-06）
    is_do_not_send INTEGER NOT NULL DEFAULT 0,
    source         TEXT,
    verified_at    TEXT,                          -- 核验记录（UP-05）
    email_mx       INTEGER,                       -- MX 是否存在
    verify_result  TEXT,                          -- 通过 / 退信 / 无MX / 语法非法 / 待核验
    verify_note    TEXT,
    notes          TEXT
);
CREATE INDEX IF NOT EXISTS idx_contacts_customer ON contacts(customer_id);
CREATE INDEX IF NOT EXISTS idx_contacts_email    ON contacts(email);
CREATE INDEX IF NOT EXISTS idx_contacts_dns      ON contacts(is_do_not_send);

CREATE TABLE IF NOT EXISTS events (
    id                TEXT PRIMARY KEY,
    customer_id       TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    contact_id        TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    channel           TEXT NOT NULL,
    direction         TEXT NOT NULL,
    event_type        TEXT,               -- 受控词表（UP-16）
    batch             TEXT,               -- 批次，如「第九批」（UP-16）
    intent            TEXT,               -- 客户意图，仅 inbound（UP-11）
    occurred_at_bj    TEXT,
    occurred_at_local TEXT,
    tz                TEXT,
    subject           TEXT,
    body              TEXT,
    summary           TEXT,
    attachments       TEXT,
    related_products  TEXT,
    outcome           TEXT,
    message_id        TEXT,               -- RFC Message-ID（outbound 由邮件服务回写）
    bounce_addr       TEXT,               -- 退信地址（UP-12）
    bounce_reason     TEXT,
    source            TEXT,
    source_hash       TEXT UNIQUE,
    created_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_customer ON events(customer_id);
CREATE INDEX IF NOT EXISTS idx_events_time     ON events(occurred_at_bj);
CREATE INDEX IF NOT EXISTS idx_events_channel  ON events(channel);
CREATE INDEX IF NOT EXISTS idx_events_contact  ON events(contact_id);
CREATE INDEX IF NOT EXISTS idx_events_intent   ON events(intent);
CREATE INDEX IF NOT EXISTS idx_events_message_id ON events(message_id);

CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    event_id    TEXT REFERENCES events(id) ON DELETE SET NULL,
    opportunity_id TEXT REFERENCES sales_opportunities(id) ON DELETE SET NULL, -- V3 结构化商机关联；NULL=客户级/旧待办
    action      TEXT,
    due_date    TEXT,
    kind        TEXT NOT NULL DEFAULT 'action',   -- action=可执行 / info=线索备注（UP-03）
    priority    TEXT,
    note        TEXT,
    status      TEXT NOT NULL DEFAULT 'open',
    created_at  TEXT,
    updated_at  TEXT,
    done_at     TEXT,
    is_send     INTEGER NOT NULL DEFAULT 0,   -- 1=预约发送：完成后确认实际发送时间并自动记一条 outbound 事件
    sent_event_id TEXT REFERENCES events(id) ON DELETE SET NULL, -- 该待办自动生成的事件（防重复/可追溯）
    claimed_by  TEXT,
    claimed_at  TEXT,
    lease_until TEXT,
    last_run_id TEXT,
    processing_state TEXT NOT NULL DEFAULT 'idle',
    inferred_task_type TEXT,
    inference_source TEXT,
    inference_confidence REAL,
    inference_rule_version TEXT, -- P1 legacy classifier audit; separate from P2 business rule_version
    task_type TEXT,              -- P2 structured task type; NULL means legacy/unmigrated
    rule_version TEXT,           -- P2 Task Rule version
    trigger_type TEXT,
    trigger_at TEXT,
    attempt_index INTEGER,
    max_attempts INTEGER,
    requires_approval INTEGER,
    auto_policy TEXT,
    policy_json TEXT,
    source_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    source_event_id TEXT REFERENCES events(id) ON DELETE SET NULL,
    worker_state TEXT,           -- P2 lifecycle state; P1 claim/lease stays in processing_state
    last_worker_at TEXT,
    next_worker_at TEXT,
    migration_version TEXT      -- P2.5 legacy migration provenance; NULL for native/legacy-unmigrated
);
CREATE INDEX IF NOT EXISTS idx_tasks_customer ON tasks(customer_id);
CREATE INDEX IF NOT EXISTS idx_tasks_due      ON tasks(due_date);
CREATE INDEX IF NOT EXISTS idx_tasks_status   ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_kind     ON tasks(kind);
CREATE INDEX IF NOT EXISTS idx_tasks_processing ON tasks(processing_state,lease_until);
CREATE INDEX IF NOT EXISTS idx_tasks_inferred_type ON tasks(inferred_task_type);
CREATE INDEX IF NOT EXISTS idx_tasks_task_type ON tasks(task_type);
CREATE INDEX IF NOT EXISTS idx_tasks_worker_state ON tasks(worker_state,next_worker_at);
CREATE INDEX IF NOT EXISTS idx_tasks_source_task ON tasks(source_task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_source_event ON tasks(source_event_id);
CREATE INDEX IF NOT EXISTS idx_tasks_opportunity ON tasks(opportunity_id,status,due_date);

-- 可恢复归档：无效循环生成的系统任务从客户时间线隐藏，
-- 但 tasks 原记录、change_log 及所有商业记录均不删除。
CREATE TABLE IF NOT EXISTS task_timeline_archive (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    customer_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    opportunity_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    archived_by TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_timeline_archive_customer
ON task_timeline_archive(customer_id,archived_at);


-- P4 Agent Gate metadata: attached to an existing CRM Task; never grants send authority.
CREATE TABLE IF NOT EXISTS task_gates (
    id              TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    customer_id     TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    gate_type       TEXT NOT NULL CHECK(gate_type IN (
                        'no_valid_email','no_confirmed_whatsapp','no_contact',
                        'ambiguous_identity','no_timezone','provider_failure',
                        'website_unavailable','repeated_research_exhausted')),
    gate_source     TEXT NOT NULL,
    evidence_json   TEXT NOT NULL DEFAULT '{}',
    entered_at      TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    recovery_hint   TEXT,
    attempt_count   INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER,
    schedule_version TEXT NOT NULL DEFAULT 'gate-recovery-v1',
    next_check_at    TEXT,
    last_recovery_at TEXT,
    last_result      TEXT,
    exhausted_at     TEXT,
    last_research_at TEXT,
    next_retry_at    TEXT,
    finalized_at     TEXT,
    final_disposition TEXT,
    paused_from_status TEXT,
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK(status IN ('open','resolved','superseded')),
    resolved_at     TEXT,
    resolution_reason TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_gates_task ON task_gates(task_id, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_task_gates_type ON task_gates(gate_type, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_task_gates_recovery ON task_gates(status, next_check_at, attempt_count);
CREATE INDEX IF NOT EXISTS idx_task_gates_final_review ON task_gates(status, final_disposition, next_retry_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_gates_one_open
ON task_gates(task_id) WHERE status='open';

CREATE TABLE IF NOT EXISTS agent_work_runs (
    id              TEXT PRIMARY KEY,
    status          TEXT NOT NULL DEFAULT 'running',
    requested_limit INTEGER NOT NULL DEFAULT 5,
    actor           TEXT NOT NULL DEFAULT 'agent_work',
    acquisition_run_id TEXT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    result_json     TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_work_runs_started ON agent_work_runs(started_at);
CREATE INDEX IF NOT EXISTS idx_agent_work_runs_actor_started
ON agent_work_runs(actor, started_at);

CREATE TABLE IF NOT EXISTS worker_orchestrator_runs (
    id              TEXT PRIMARY KEY,
    mode            TEXT NOT NULL CHECK(mode IN ('execute')),
    status          TEXT NOT NULL CHECK(status IN ('running','completed','failed')),
    requested_limit INTEGER NOT NULL DEFAULT 5,
    requested_by    TEXT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    completed_steps INTEGER NOT NULL DEFAULT 0,
    stopped_after   TEXT,
    error           TEXT,
    result_json     TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_worker_orchestrator_runs_started
ON worker_orchestrator_runs(started_at DESC,id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_worker_orchestrator_one_running
ON worker_orchestrator_runs(status) WHERE status='running';

CREATE TABLE IF NOT EXISTS worker_orchestrator_steps (
    id              TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES worker_orchestrator_runs(id) ON DELETE CASCADE,
    step_index      INTEGER NOT NULL,
    step_name       TEXT NOT NULL,
    status          TEXT NOT NULL CHECK(status IN ('running','completed','failed','skipped')),
    started_at      TEXT,
    finished_at     TEXT,
    duration_ms     INTEGER,
    result_json     TEXT NOT NULL DEFAULT '{}',
    error           TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(run_id,step_index)
);
CREATE INDEX IF NOT EXISTS idx_worker_orchestrator_steps_run
ON worker_orchestrator_steps(run_id,step_index);

-- CRM V3：商机执行层。与 V2 Prospect Discovery 隔离；不改变候选评分、Promotion Guard 或来源 ROI 基线。
CREATE TABLE IF NOT EXISTS sales_opportunities (
    id                  TEXT PRIMARY KEY,
    customer_id         TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    source_candidate_id TEXT REFERENCES prospect_candidates(id) ON DELETE SET NULL,
    title               TEXT NOT NULL,
    stage               TEXT NOT NULL DEFAULT 'new'
                        CHECK(stage IN ('new','researching','ready_to_contact','contacted','engaged','qualified','quote_sample','trial','negotiating','won','lost','nurture')),
    priority            TEXT NOT NULL DEFAULT 'normal'
                        CHECK(priority IN ('high','normal','low')),
    product_codes_json  TEXT NOT NULL DEFAULT '[]',
    application         TEXT,
    demand_summary      TEXT,
    commercial_context  TEXT,
    next_action         TEXT,
    next_action_at      TEXT,
    blocker             TEXT,
    owner               TEXT,
    closed_reason       TEXT,
    closed_at           TEXT,
    actual_payment_terms TEXT,
    payment_on_time     INTEGER,
    payment_note        TEXT,
    created_at          TEXT,
    updated_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_sales_opp_customer ON sales_opportunities(customer_id, stage);
CREATE INDEX IF NOT EXISTS idx_sales_opp_stage ON sales_opportunities(stage, priority, next_action_at);
CREATE INDEX IF NOT EXISTS idx_sales_opp_source_candidate ON sales_opportunities(source_candidate_id);

CREATE INDEX IF NOT EXISTS idx_customers_account_tier
ON customers(account_tier);
CREATE INDEX IF NOT EXISTS idx_customers_relationship
ON customers(relationship_state);

CREATE TABLE IF NOT EXISTS customer_dispositions (
    id              TEXT PRIMARY KEY,
    customer_id     TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    code            TEXT NOT NULL,
    source_event_id TEXT REFERENCES events(id) ON DELETE SET NULL,
    opportunity_id  TEXT REFERENCES sales_opportunities(id) ON DELETE SET NULL,
    confidence      REAL,
    evidence_json   TEXT NOT NULL DEFAULT '{}',
    active          INTEGER NOT NULL DEFAULT 1,
    occurred_at     TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_customer_dispositions_customer
ON customer_dispositions(customer_id,active,occurred_at);
CREATE INDEX IF NOT EXISTS idx_customer_dispositions_code
ON customer_dispositions(code,active);

CREATE TABLE IF NOT EXISTS customer_triggers (
    id              TEXT PRIMARY KEY,
    customer_id     TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    opportunity_id  TEXT REFERENCES sales_opportunities(id) ON DELETE SET NULL,
    trigger_type    TEXT NOT NULL,
    source          TEXT,
    confidence      REAL,
    evidence_ref    TEXT,
    occurred_at     TEXT NOT NULL,
    consumed_at     TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_customer_triggers_customer
ON customer_triggers(customer_id,consumed_at,occurred_at);
CREATE INDEX IF NOT EXISTS idx_customer_triggers_type
ON customer_triggers(trigger_type,consumed_at);

CREATE TABLE IF NOT EXISTS policy_decisions (
    id                  TEXT PRIMARY KEY,
    customer_id         TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    opportunity_id      TEXT REFERENCES sales_opportunities(id) ON DELETE SET NULL,
    policy_version      TEXT NOT NULL,
    account_tier        TEXT,
    relationship_state  TEXT,
    execution_state     TEXT,
    disposition_code    TEXT,
    trigger_ids_json    TEXT NOT NULL DEFAULT '[]',
    value_delta         TEXT,
    recommended_action  TEXT,
    blocked_reason      TEXT,
    decision_reason     TEXT,
    v1_action           TEXT,
    final_action        TEXT,
    human_override      INTEGER NOT NULL DEFAULT 0,
    decision_json       TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_policy_decisions_customer
ON policy_decisions(customer_id,created_at);
CREATE INDEX IF NOT EXISTS idx_policy_decisions_version
ON policy_decisions(policy_version,created_at);

-- P1-04：样品是真实物流对象，不得由邮件发送状态推断为已寄出。
CREATE TABLE IF NOT EXISTS opportunity_samples (
    id                  TEXT PRIMARY KEY,
    opportunity_id      TEXT NOT NULL REFERENCES sales_opportunities(id) ON DELETE CASCADE,
    customer_id         TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    source_task_id      TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    source_event_id     TEXT REFERENCES events(id) ON DELETE SET NULL,
    product_code        TEXT REFERENCES products(code) ON DELETE SET NULL,
    requested_qty       TEXT,
    shipping_details    TEXT,
    status              TEXT NOT NULL DEFAULT 'awaiting_details'
                        CHECK(status IN ('awaiting_details','awaiting_shipment_confirmation','shipped','delivered','feedback_due','completed','cancelled')),
    courier             TEXT,
    tracking_no         TEXT,
    shipped_at          TEXT,
    delivered_at        TEXT,
    feedback_due_at     TEXT,
    completed_at        TEXT,
    note                TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_opportunity_samples_opp ON opportunity_samples(opportunity_id,status,updated_at);
CREATE INDEX IF NOT EXISTS idx_opportunity_samples_tracking ON opportunity_samples(tracking_no);
CREATE UNIQUE INDEX IF NOT EXISTS idx_opportunity_samples_source_product
ON opportunity_samples(source_task_id,product_code)
WHERE source_task_id IS NOT NULL AND product_code IS NOT NULL;

-- P1 高风险异常的结构化人工/Agent 核验证据；只记录事实，不授予发送权限。
CREATE TABLE IF NOT EXISTS p1_verifications (
    id                  TEXT PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    customer_id         TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    issue_key           TEXT NOT NULL,
    source_kind         TEXT NOT NULL,
    source_ref_id       TEXT NOT NULL,
    conclusion          TEXT NOT NULL,
    email_mcp_state     TEXT,
    smtp_status         TEXT,
    message_id          TEXT,
    bridge_state        TEXT,
    extension_status    TEXT,
    crm_event_id        TEXT REFERENCES events(id) ON DELETE SET NULL,
    evidence_json       TEXT NOT NULL DEFAULT '{}',
    note                TEXT,
    checked_by          TEXT,
    checked_at          TEXT NOT NULL,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_p1verify_task ON p1_verifications(task_id, checked_at);
CREATE INDEX IF NOT EXISTS idx_p1verify_issue ON p1_verifications(issue_key, checked_at);

-- CRM 邮件草稿 / 待发件业务记录（自动邮件步骤 1-4）
-- 支持 approval/content_hash + Email MCP 派发 + 发送结果回写（sent / sent_archive_failed / failed）。
CREATE TABLE IF NOT EXISTS email_outbox (
    id                    TEXT PRIMARY KEY,
    customer_id           TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    contact_id            TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    task_id               TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    reply_to_inbound_id   TEXT,
    in_reply_to           TEXT,
    references_json       TEXT NOT NULL DEFAULT '[]',
    to_addr               TEXT,
    cc                    TEXT,
    subject               TEXT,
    body_text             TEXT,
    body_html             TEXT,
    attachments_json      TEXT NOT NULL DEFAULT '[]',
    send_at_beijing       TEXT,
    send_at_utc           TEXT,
    status                TEXT NOT NULL DEFAULT 'awaiting_approval',
    approval_status       TEXT NOT NULL DEFAULT 'awaiting_approval',
    review_held_at        TEXT,               -- 人工挂起待审核，原状态保留
    content_hash          TEXT,
    approved_content_hash TEXT,
    email_mcp_msgid       TEXT,
    smtp_message_id       TEXT,
    smtp_status           TEXT,
    archive_status        TEXT,
    error                 TEXT,
    needs_attention       INTEGER NOT NULL DEFAULT 0,
    delivery_status       TEXT,               -- partial_bounce/bounced（步骤6）
    bounced_recipients_json TEXT NOT NULL DEFAULT '[]',
    last_bounce_at        TEXT,
    last_bounce_reason    TEXT,
    recipient_results_json TEXT NOT NULL DEFAULT '[]',
    crm_event_id          TEXT REFERENCES events(id) ON DELETE SET NULL,
    imap_folder           TEXT,
    imap_uid              TEXT,
    created_at            TEXT,
    updated_at            TEXT,
    approved_at           TEXT,
    approved_by           TEXT,
    scheduled_at          TEXT,
    sent_at               TEXT,
    ai_provider           TEXT,
    ai_model              TEXT,
    ai_prompt_version     TEXT,
    ai_context_hash       TEXT,
    ai_metadata_json      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_email_outbox_customer ON email_outbox(customer_id);
CREATE INDEX IF NOT EXISTS idx_email_outbox_contact  ON email_outbox(contact_id);
CREATE INDEX IF NOT EXISTS idx_email_outbox_task     ON email_outbox(task_id);
CREATE INDEX IF NOT EXISTS idx_email_outbox_status   ON email_outbox(status);
CREATE INDEX IF NOT EXISTS idx_email_outbox_updated  ON email_outbox(updated_at);
CREATE INDEX IF NOT EXISTS idx_email_outbox_mcp_msgid ON email_outbox(email_mcp_msgid);
CREATE INDEX IF NOT EXISTS idx_email_outbox_smtp_msgid ON email_outbox(smtp_message_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_email_outbox_one_active_task
ON email_outbox(task_id)
WHERE task_id IS NOT NULL
  AND status IN ('draft','awaiting_approval','approved','scheduled','sending');
CREATE UNIQUE INDEX IF NOT EXISTS idx_email_outbox_mcp_msgid_unique
ON email_outbox(email_mcp_msgid)
WHERE email_mcp_msgid IS NOT NULL AND trim(email_mcp_msgid)<>'';
CREATE UNIQUE INDEX IF NOT EXISTS idx_email_outbox_smtp_msgid_unique
ON email_outbox(smtp_message_id)
WHERE smtp_message_id IS NOT NULL AND trim(smtp_message_id)<>'';

-- WhatsApp 待发/审批记录：与邮件相同，批准和排程是两个独立动作。
CREATE TABLE IF NOT EXISTS whatsapp_outbox (
    id                    TEXT PRIMARY KEY,
    customer_id           TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    contact_id            TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    task_id               TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    recipient_name        TEXT NOT NULL,
    phone_e164            TEXT NOT NULL,
    message               TEXT NOT NULL,
    send_at_beijing       TEXT NOT NULL,
    mode                  TEXT NOT NULL DEFAULT 'auto_send',
    status                TEXT NOT NULL DEFAULT 'awaiting_approval',
    approval_status       TEXT NOT NULL DEFAULT 'awaiting_approval',
    content_hash          TEXT NOT NULL,
    approved_content_hash TEXT,
    approved_at           TEXT,
    approved_by           TEXT,
    bridge_task_id        TEXT,
    bridge_request_hash   TEXT,
    extension_task_id     TEXT,
    extension_status      TEXT,
    error                 TEXT,
    needs_attention       INTEGER NOT NULL DEFAULT 0,
    scheduled_at          TEXT,
    executed_at           TEXT,
    sent_event_id         TEXT REFERENCES events(id) ON DELETE SET NULL,
    created_at            TEXT,
    updated_at            TEXT,
    ai_provider           TEXT,
    ai_model              TEXT,
    ai_prompt_version     TEXT,
    ai_context_hash       TEXT,
    ai_metadata_json      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_whatsapp_outbox_customer ON whatsapp_outbox(customer_id);
CREATE INDEX IF NOT EXISTS idx_whatsapp_outbox_contact ON whatsapp_outbox(contact_id);
CREATE INDEX IF NOT EXISTS idx_whatsapp_outbox_task ON whatsapp_outbox(task_id);
CREATE INDEX IF NOT EXISTS idx_whatsapp_outbox_status ON whatsapp_outbox(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_outbox_bridge_task
ON whatsapp_outbox(bridge_task_id) WHERE bridge_task_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_outbox_one_active_task
ON whatsapp_outbox(task_id)
WHERE task_id IS NOT NULL
  AND status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation');

-- 跨渠道硬幂等：同一 Task 任何时刻只允许一个 active outbound。
CREATE TRIGGER IF NOT EXISTS trg_email_outbox_one_active_cross_insert
BEFORE INSERT ON email_outbox
WHEN NEW.task_id IS NOT NULL
 AND NEW.status IN ('draft','awaiting_approval','approved','scheduled','sending')
 AND EXISTS (
   SELECT 1 FROM whatsapp_outbox
   WHERE task_id=NEW.task_id
     AND status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
 )
BEGIN
  SELECT RAISE(ABORT, 'active WhatsApp outbox already exists for task');
END;

CREATE TRIGGER IF NOT EXISTS trg_email_outbox_one_active_cross_update
BEFORE UPDATE OF task_id,status ON email_outbox
WHEN NEW.task_id IS NOT NULL
 AND NEW.status IN ('draft','awaiting_approval','approved','scheduled','sending')
 AND EXISTS (
   SELECT 1 FROM whatsapp_outbox
   WHERE task_id=NEW.task_id
     AND status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
 )
BEGIN
  SELECT RAISE(ABORT, 'active WhatsApp outbox already exists for task');
END;

CREATE TRIGGER IF NOT EXISTS trg_whatsapp_outbox_one_active_cross_insert
BEFORE INSERT ON whatsapp_outbox
WHEN NEW.task_id IS NOT NULL
 AND NEW.status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
 AND EXISTS (
   SELECT 1 FROM email_outbox
   WHERE task_id=NEW.task_id
     AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
 )
BEGIN
  SELECT RAISE(ABORT, 'active Email outbox already exists for task');
END;

CREATE TRIGGER IF NOT EXISTS trg_whatsapp_outbox_one_active_cross_update
BEFORE UPDATE OF task_id,status ON whatsapp_outbox
WHEN NEW.task_id IS NOT NULL
 AND NEW.status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
 AND EXISTS (
   SELECT 1 FROM email_outbox
   WHERE task_id=NEW.task_id
     AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
 )
BEGIN
  SELECT RAISE(ABORT, 'active Email outbox already exists for task');
END;

-- 自动退信同步（步骤6）：每个 IMAP UID + 失败地址只处理一次。
CREATE TABLE IF NOT EXISTS email_bounces (
    id                  TEXT PRIMARY KEY,
    imap_folder         TEXT NOT NULL,
    imap_uidvalidity    TEXT NOT NULL DEFAULT '',
    imap_uid            TEXT NOT NULL,
    recipient           TEXT NOT NULL,
    dsn_message_id      TEXT,
    original_message_id TEXT,
    original_subject    TEXT,
    action              TEXT,
    status_code         TEXT,
    diagnostic          TEXT,
    bounced_at          TEXT,
    outbox_id           TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    customer_id         TEXT REFERENCES customers(id) ON DELETE SET NULL,
    contact_id          TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    event_id            TEXT REFERENCES events(id) ON DELETE SET NULL,
    fallback_contact_id TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    match_status        TEXT NOT NULL,        -- applied/contact_only/unmatched/ambiguous
    created_at          TEXT,
    updated_at          TEXT,
    UNIQUE(imap_folder, imap_uidvalidity, imap_uid, recipient)
);
CREATE INDEX IF NOT EXISTS idx_email_bounces_outbox ON email_bounces(outbox_id);
CREATE INDEX IF NOT EXISTS idx_email_bounces_customer ON email_bounces(customer_id);
CREATE INDEX IF NOT EXISTS idx_email_bounces_recipient ON email_bounces(recipient);
CREATE INDEX IF NOT EXISTS idx_email_bounces_match ON email_bounces(match_status);

-- Transient delivery faults are shared only as aggregate email address risk.
-- Never mix them into permanent bounce suppression or mailbox private history.
CREATE TABLE IF NOT EXISTS email_temporary_delivery_failures (
    id                 TEXT PRIMARY KEY,
    recipient          TEXT NOT NULL,
    status_code        TEXT,
    smtp_reply_code    TEXT,
    occurred_at        TEXT NOT NULL,
    outbox_id          TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    mailbox_account_id TEXT,
    imap_folder        TEXT NOT NULL,
    imap_uidvalidity   TEXT NOT NULL DEFAULT '',
    imap_uid           TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    UNIQUE(imap_folder, imap_uidvalidity, imap_uid, recipient)
);
CREATE INDEX IF NOT EXISTS idx_email_temporary_delivery_recipient
ON email_temporary_delivery_failures(recipient,occurred_at);

-- P3.2 Unparsed Bounce：未确认退信的有限自动重试状态。
-- 与 email_bounces（已确认 permanent DSN）严格隔离，避免未解析证据污染永久退信语义。
CREATE TABLE IF NOT EXISTS email_bounce_unparsed (
    id                    TEXT PRIMARY KEY,
    imap_folder           TEXT NOT NULL,
    imap_uidvalidity      TEXT NOT NULL DEFAULT '',
    imap_uid              TEXT NOT NULL,
    dsn_message_id        TEXT,
    original_message_id   TEXT,
    outbox_id             TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    customer_id           TEXT REFERENCES customers(id) ON DELETE SET NULL,
    contact_id            TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    event_id              TEXT REFERENCES events(id) ON DELETE SET NULL,
    state                 TEXT NOT NULL DEFAULT 'retry_scheduled',
    retry_count           INTEGER NOT NULL DEFAULT 0,
    max_retries           INTEGER NOT NULL DEFAULT 3,
    next_retry_at         TEXT,
    last_retry_at         TEXT,
    last_retry_error      TEXT,
    evidence_json         TEXT NOT NULL DEFAULT '{}',
    resolved_kind         TEXT,
    resolved_payload_json TEXT,
    final_reason          TEXT,
    final_classification  TEXT,
    final_rule_version    TEXT,
    classified_at         TEXT,
    applied_bounce_ids_json TEXT NOT NULL DEFAULT '[]',
    created_at            TEXT,
    updated_at            TEXT,
    UNIQUE(imap_folder, imap_uidvalidity, imap_uid)
);
CREATE INDEX IF NOT EXISTS idx_email_bounce_unparsed_due
ON email_bounce_unparsed(state, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_email_bounce_unparsed_customer
ON email_bounce_unparsed(customer_id, updated_at);


-- 普通客户回复同步（步骤7）：保留 transport 元数据与 CRM 关联结果。
CREATE TABLE IF NOT EXISTS email_inbound (
    id                  TEXT PRIMARY KEY,
    imap_folder         TEXT NOT NULL,
    imap_uidvalidity    TEXT NOT NULL DEFAULT '',
    imap_uid            TEXT NOT NULL,
    message_id          TEXT,
    message_id_norm     TEXT,
    in_reply_to         TEXT,
    references_json     TEXT NOT NULL DEFAULT '[]',
    from_name           TEXT,
    from_addr           TEXT,
    to_json             TEXT NOT NULL DEFAULT '[]',
    cc_json             TEXT NOT NULL DEFAULT '[]',
    subject             TEXT,
    body_text           TEXT,
    body_html           TEXT,
    body_truncated      INTEGER NOT NULL DEFAULT 0,
    attachments_json    TEXT NOT NULL DEFAULT '[]',
    received_at_bj      TEXT,
    kind                TEXT NOT NULL,        -- reply / auto_reply
    match_status        TEXT NOT NULL,        -- applied / unmatched / ambiguous
    match_method        TEXT,
    customer_id         TEXT REFERENCES customers(id) ON DELETE SET NULL,
    contact_id          TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    outbox_id           TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    outbound_event_id   TEXT REFERENCES events(id) ON DELETE SET NULL,
    task_id             TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    event_id            TEXT REFERENCES events(id) ON DELETE SET NULL,
    ai_ignored_at       TEXT,
    ai_ignored_reason   TEXT,
    ai_ignored_by       TEXT,
    created_at          TEXT,
    updated_at          TEXT,
    UNIQUE(imap_folder, imap_uidvalidity, imap_uid)
);
CREATE INDEX IF NOT EXISTS idx_email_inbound_customer ON email_inbound(customer_id);
CREATE INDEX IF NOT EXISTS idx_email_inbound_contact ON email_inbound(contact_id);
CREATE INDEX IF NOT EXISTS idx_email_inbound_outbox ON email_inbound(outbox_id);
CREATE INDEX IF NOT EXISTS idx_email_inbound_from ON email_inbound(from_addr);
CREATE INDEX IF NOT EXISTS idx_email_inbound_match ON email_inbound(match_status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_email_inbound_message_unique
ON email_inbound(message_id_norm)
WHERE message_id_norm IS NOT NULL AND message_id_norm<>'';


-- AI 回复分析（步骤8）：AI 推断与客户事实分层保存，绝不把模型判断冒充人工确认。
CREATE TABLE IF NOT EXISTS email_inquiry_intake (
    inbound_id TEXT PRIMARY KEY REFERENCES email_inbound(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    reason TEXT,
    customer_id TEXT REFERENCES customers(id) ON DELETE SET NULL,
    classification_json TEXT NOT NULL DEFAULT '{}',
    research_json TEXT NOT NULL DEFAULT '{}',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_inquiry_intake_state ON email_inquiry_intake(state,next_retry_at);

CREATE TABLE IF NOT EXISTS email_reply_analysis (
    id                       TEXT PRIMARY KEY,
    inbound_id               TEXT NOT NULL UNIQUE REFERENCES email_inbound(id) ON DELETE CASCADE,
    customer_id              TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    event_id                 TEXT REFERENCES events(id) ON DELETE SET NULL,
    provider                 TEXT NOT NULL,
    model                    TEXT,
    prompt_version           TEXT NOT NULL,
    input_hash               TEXT NOT NULL,
    status                   TEXT NOT NULL,   -- analyzed / needs_review / stale / failed
    summary                  TEXT,
    suggested_intent         TEXT,
    requested_products_json  TEXT NOT NULL DEFAULT '[]',
    unsupported_products_json TEXT NOT NULL DEFAULT '[]',
    requested_actions_json   TEXT NOT NULL DEFAULT '[]',
    questions_json           TEXT NOT NULL DEFAULT '[]',
    suggested_next_step      TEXT,
    reply_subject            TEXT,
    reply_body               TEXT,
    risk_flags_json          TEXT NOT NULL DEFAULT '[]',
    confidence               REAL,
    provider_payload_json    TEXT,
    reply_outbox_id          TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    error                    TEXT,
    failure_count            INTEGER NOT NULL DEFAULT 0,
    next_retry_at            TEXT,
    analyzed_at              TEXT,
    created_at               TEXT,
    updated_at               TEXT
);
CREATE INDEX IF NOT EXISTS idx_email_reply_analysis_customer ON email_reply_analysis(customer_id);
CREATE INDEX IF NOT EXISTS idx_email_reply_analysis_status ON email_reply_analysis(status);
CREATE INDEX IF NOT EXISTS idx_email_reply_analysis_retry ON email_reply_analysis(status,next_retry_at);
CREATE INDEX IF NOT EXISTS idx_email_reply_analysis_outbox ON email_reply_analysis(reply_outbox_id);

-- AI 回复分析人工复核版本：当前分析仍保存在 email_reply_analysis，历史版本只读归档。
CREATE TABLE IF NOT EXISTS email_reply_analysis_revision (
    id                       TEXT PRIMARY KEY,
    analysis_id              TEXT NOT NULL REFERENCES email_reply_analysis(id) ON DELETE CASCADE,
    inbound_id               TEXT NOT NULL REFERENCES email_inbound(id) ON DELETE CASCADE,
    revision_no              INTEGER NOT NULL,
    feedback_text            TEXT NOT NULL,
    previous_snapshot_json   TEXT NOT NULL,
    base_context_hash        TEXT,
    created_by               TEXT,
    created_at               TEXT,
    UNIQUE(analysis_id, revision_no)
);
CREATE INDEX IF NOT EXISTS idx_email_reply_analysis_revision_analysis
ON email_reply_analysis_revision(analysis_id, revision_no);


-- 跨 Email / WhatsApp 的客户转介绍识别与执行审计。
CREATE TABLE IF NOT EXISTS referral_detection (
    id                  TEXT PRIMARY KEY,
    customer_id         TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    source_channel      TEXT NOT NULL,
    source_event_id     TEXT REFERENCES events(id) ON DELETE SET NULL,
    source_contact_id   TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    source_inbound_id   TEXT,
    fingerprint         TEXT NOT NULL UNIQUE,
    referred_name       TEXT,
    referred_email      TEXT,
    referred_phone      TEXT,
    referred_role       TEXT,
    confidence          REAL,
    domain_match        INTEGER,
    explicit_referral   INTEGER,
    status              TEXT NOT NULL,
    contact_id          TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    task_id             TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    email_outbox_id     TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    evidence_json       TEXT NOT NULL DEFAULT '{}',
    note                TEXT,
    created_at          TEXT,
    updated_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_referral_detection_customer
ON referral_detection(customer_id, created_at);
CREATE INDEX IF NOT EXISTS idx_referral_detection_status
ON referral_detection(status, created_at);


-- 半自动跟进（步骤9）：一条待办最多保留一个生成记录，避免重复生成邮件草稿。
CREATE TABLE IF NOT EXISTS email_followup_generation (
    id                    TEXT PRIMARY KEY,
    task_id               TEXT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
    customer_id           TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    contact_id            TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    provider              TEXT NOT NULL,
    model                 TEXT,
    prompt_version        TEXT NOT NULL,
    input_hash            TEXT NOT NULL,
    anchor_at             TEXT,
    status                TEXT NOT NULL,   -- generated / needs_review / blocked / failed
    block_reason          TEXT,
    summary               TEXT,
    focus_products_json   TEXT NOT NULL DEFAULT '[]',
    unsupported_products_json TEXT NOT NULL DEFAULT '[]',
    suggested_subject     TEXT,
    suggested_body        TEXT,
    risk_flags_json       TEXT NOT NULL DEFAULT '[]',
    confidence            REAL,
    provider_payload_json TEXT,
    outbox_id             TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    error                 TEXT,
    generated_at          TEXT,
    created_at            TEXT,
    updated_at            TEXT
);
CREATE INDEX IF NOT EXISTS idx_email_followup_customer ON email_followup_generation(customer_id);
CREATE INDEX IF NOT EXISTS idx_email_followup_status ON email_followup_generation(status);
CREATE INDEX IF NOT EXISTS idx_email_followup_outbox ON email_followup_generation(outbox_id);


-- 官网询盘同步：CRM 主动通过 SSH 拉取 luokechem.com 的 Pboot 留言。
-- 首次运行只建立远端游标，不回灌历史留言；remote_message_id 保证审计幂等。
CREATE TABLE IF NOT EXISTS website_inquiry_sync_state (
    scope               TEXT PRIMARY KEY,
    last_remote_id      INTEGER NOT NULL DEFAULT 0,
    bootstrap_completed INTEGER NOT NULL DEFAULT 0,
    last_sync_at        TEXT,
    last_error          TEXT,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS website_inbound (
    id                 TEXT PRIMARY KEY,
    remote_message_id  INTEGER NOT NULL UNIQUE,
    remote_acode       TEXT,
    company            TEXT,
    contact_name       TEXT,
    email              TEXT,
    phone              TEXT,
    content            TEXT,
    remote_created_at  TEXT,
    customer_id        TEXT REFERENCES customers(id) ON DELETE SET NULL,
    contact_id         TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    event_id           TEXT REFERENCES events(id) ON DELETE SET NULL,
    task_id            TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    status             TEXT NOT NULL,
    error              TEXT,
    created_at         TEXT,
    updated_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_website_inbound_status
ON website_inbound(status, remote_message_id);
CREATE INDEX IF NOT EXISTS idx_website_inbound_customer
ON website_inbound(customer_id, remote_message_id);

-- IMAP 读取游标。普通回复在步骤6只推进 UID，不保存正文；步骤7会有独立同步逻辑。
CREATE TABLE IF NOT EXISTS email_sync_state (
    scope        TEXT PRIMARY KEY,
    folder       TEXT NOT NULL,
    uidvalidity  TEXT,
    last_uid     INTEGER NOT NULL DEFAULT 0,
    last_sync_at TEXT,
    last_error   TEXT,
    updated_at   TEXT
);

CREATE TABLE IF NOT EXISTS imports (
    id            TEXT PRIMARY KEY,
    source_file   TEXT,
    source_sha256 TEXT,
    imported_at   TEXT,
    rows_read     INTEGER,
    rows_created  INTEGER,
    rows_merged   INTEGER,
    rows_skipped  INTEGER,
    notes         TEXT
);

CREATE TABLE IF NOT EXISTS quotes (
    id           TEXT PRIMARY KEY,
    customer_id  TEXT REFERENCES customers(id) ON DELETE CASCADE,
    event_id     TEXT REFERENCES events(id) ON DELETE SET NULL,
    opportunity_id TEXT REFERENCES sales_opportunities(id) ON DELETE SET NULL,
    product_code TEXT,
    product_name TEXT,
    price        REAL,
    currency     TEXT,
    unit         TEXT,               -- kg / mt / pc
    term         TEXT,               -- 价格条款补充
    incoterm     TEXT,               -- CIF / FOB / EXW
    destination  TEXT,
    qty          TEXT,               -- 报价数量（UP-09）
    moq          TEXT,
    packing      TEXT,
    valid_until  TEXT,
    note         TEXT,
    actual_payment_terms TEXT,
    payment_on_time INTEGER,
    payment_note TEXT,
    created_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_quotes_customer ON quotes(customer_id);
CREATE INDEX IF NOT EXISTS idx_quotes_product  ON quotes(product_code);
CREATE INDEX IF NOT EXISTS idx_quotes_event    ON quotes(event_id);
CREATE INDEX IF NOT EXISTS idx_quotes_opportunity ON quotes(opportunity_id);

CREATE TABLE IF NOT EXISTS products (
    code         TEXT PRIMARY KEY,
    name         TEXT,
    cas          TEXT,
    category     TEXT,
    applications TEXT,
    aliases      TEXT,               -- 别名，逗号分隔（UP-08：BP-12/UV-531、PS800…）
    source       TEXT                -- 来源：PRODUCT LIST PDF / 手工 / 用户确认例外
);
CREATE INDEX IF NOT EXISTS idx_products_category ON products(category);

-- Prospect Discovery MVP：候选池与正式 CRM 隔离。只有人工 promotion 后才会创建 customers。
CREATE TABLE IF NOT EXISTS discovery_products (
    product_code              TEXT PRIMARY KEY,
    category                  TEXT NOT NULL,
    exact_keywords_json       TEXT NOT NULL DEFAULT '[]',
    generic_keywords_json     TEXT NOT NULL DEFAULT '[]',
    application_keywords_json TEXT NOT NULL DEFAULT '[]',
    buyer_type_keywords_json  TEXT NOT NULL DEFAULT '[]',
    negative_keywords_json    TEXT NOT NULL DEFAULT '[]',
    is_active                 INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    created_at                TEXT,
    updated_at                TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_products_category
ON discovery_products(category, is_active);

CREATE TABLE IF NOT EXISTS discovery_providers (
    provider_id       TEXT PRIMARY KEY,
    provider_type     TEXT NOT NULL,
    display_name      TEXT NOT NULL,
    is_enabled        INTEGER NOT NULL DEFAULT 0 CHECK(is_enabled IN (0,1)),
    config_json       TEXT NOT NULL DEFAULT '{}',
    created_at        TEXT,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_providers_enabled
ON discovery_providers(is_enabled, provider_type);

-- DS-01A Source Registry: concrete public source metadata is separated from
-- provider adapters. Registry rows are source-only and are not consumed by
-- Discovery until a later, explicitly enabled rollout stage.
CREATE TABLE IF NOT EXISTS discovery_source_registry (
    id                         TEXT PRIMARY KEY,
    source_name                TEXT NOT NULL,
    source_type                TEXT NOT NULL
                               CHECK(source_type IN ('exhibition','association','public_directory','chamber','government','trade')),
    provider_type              TEXT NOT NULL,
    country                    TEXT,
    region                     TEXT,
    industry_tags_json         TEXT NOT NULL DEFAULT '[]',
    product_category_tags_json TEXT NOT NULL DEFAULT '[]',
    entry_url                  TEXT NOT NULL UNIQUE,
    access_mode                TEXT NOT NULL DEFAULT 'static_html'
                               CHECK(access_mode IN ('static_html','internal_profile','js_heavy','manual')),
    is_public                  INTEGER NOT NULL DEFAULT 1 CHECK(is_public IN (0,1)),
    is_enabled                 INTEGER NOT NULL DEFAULT 0 CHECK(is_enabled IN (0,1)),
    priority                   TEXT NOT NULL DEFAULT 'normal'
                               CHECK(priority IN ('high','normal','low')),
    quality_tier               TEXT NOT NULL DEFAULT 'C'
                               CHECK(quality_tier IN ('A','B','C')),
    crawl_health               TEXT NOT NULL DEFAULT 'unknown'
                               CHECK(crawl_health IN ('unknown','healthy','partial','blocked','stale')),
    last_checked_at            TEXT,
    last_success_at            TEXT,
    last_error                 TEXT,
    notes                      TEXT,
    source_only                INTEGER NOT NULL DEFAULT 1 CHECK(source_only=1),
    created_at                 TEXT,
    updated_at                 TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_source_registry_enabled
ON discovery_source_registry(is_enabled, source_type, priority);
CREATE INDEX IF NOT EXISTS idx_discovery_source_registry_country
ON discovery_source_registry(country, source_type);
CREATE INDEX IF NOT EXISTS idx_discovery_source_registry_health
ON discovery_source_registry(crawl_health, last_checked_at);

CREATE TABLE IF NOT EXISTS discovery_countries (
    country       TEXT PRIMARY KEY,
    region        TEXT NOT NULL,
    is_enabled    INTEGER NOT NULL DEFAULT 1 CHECK(is_enabled IN (0,1)),
    priority      TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('high','normal','low')),
    created_at    TEXT,
    updated_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_countries_region ON discovery_countries(region,is_enabled,priority);

CREATE TABLE IF NOT EXISTS discovery_settings (
    setting_key   TEXT PRIMARY KEY,
    value_json    TEXT NOT NULL DEFAULT '{}',
    updated_at    TEXT
);

-- CRM is the signature authority for SMTP mail.  Plain text and HTML are stored
-- together so preview, approval hash and final transport use the same version.
CREATE TABLE IF NOT EXISTS email_signature_settings (
    company_id      TEXT PRIMARY KEY,
    signature_text  TEXT NOT NULL,
    signature_html  TEXT NOT NULL,
    show_logo       INTEGER NOT NULL DEFAULT 1 CHECK(show_logo IN (0,1)),
    version         INTEGER NOT NULL DEFAULT 1,
    updated_at      TEXT NOT NULL,
    updated_by      TEXT
);

CREATE TABLE IF NOT EXISTS discovery_market_references (
    id                    TEXT PRIMARY KEY,
    identity_key          TEXT NOT NULL UNIQUE,
    country               TEXT NOT NULL,
    product_code          TEXT REFERENCES discovery_products(product_code) ON DELETE SET NULL,
    category              TEXT,
    source_kind           TEXT NOT NULL,
    source_name           TEXT NOT NULL,
    source_url            TEXT NOT NULL,
    period                TEXT,
    metric                TEXT,
    value                 TEXT,
    unit                  TEXT,
    hs_code               TEXT,
    commodity_description TEXT,
    reporter              TEXT,
    partner               TEXT,
    notes                 TEXT,
    provenance            TEXT NOT NULL DEFAULT 'manual:web',
    created_at            TEXT,
    updated_at            TEXT
);
CREATE INDEX IF NOT EXISTS idx_market_refs_country_product ON discovery_market_references(country,product_code,category);
CREATE INDEX IF NOT EXISTS idx_market_refs_source ON discovery_market_references(source_kind,period);

CREATE TABLE IF NOT EXISTS prospect_candidates (
    id                TEXT PRIMARY KEY,
    discovery_run_id  TEXT REFERENCES discovery_runs(id) ON DELETE SET NULL,
    company_name      TEXT NOT NULL,
    normalized_name   TEXT,
    country           TEXT,
    target_country    TEXT,
    country_validation_status TEXT NOT NULL DEFAULT 'unknown'
                              CHECK(country_validation_status IN ('confirmed','likely','mismatch','unknown')),
    country_validation_reason TEXT,
    country_validation_signals_json TEXT NOT NULL DEFAULT '[]',
    website           TEXT,
    domain            TEXT,
    company_type      TEXT,
    buyer_fit         TEXT,
    buyer_fit_reason  TEXT,
    buyer_fit_signals_json TEXT NOT NULL DEFAULT '[]',
    review_priority   INTEGER NOT NULL DEFAULT 0,
    review_tier       TEXT NOT NULL DEFAULT 'low',
    review_priority_reason TEXT,
    description       TEXT,
    email             TEXT,
    phone             TEXT,
    linkedin_url      TEXT,
    contact_research_status TEXT NOT NULL DEFAULT 'not_started',
    contact_research_attempts INTEGER NOT NULL DEFAULT 0,
    last_contact_research_at TEXT,
    contact_research_outcome TEXT,
    next_contact_review_at TEXT,
    hold_reason TEXT,
    discovery_status  TEXT NOT NULL DEFAULT 'discovered'
                      CHECK(discovery_status IN ('discovered','qualified','on_hold','rejected','promoted_to_crm')),
    total_score       INTEGER NOT NULL DEFAULT 0,
    crm_customer_id   TEXT REFERENCES customers(id) ON DELETE SET NULL,
    created_at        TEXT,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_prospect_candidates_domain
ON prospect_candidates(domain);
CREATE INDEX IF NOT EXISTS idx_prospect_candidates_name
ON prospect_candidates(normalized_name);
CREATE INDEX IF NOT EXISTS idx_prospect_candidates_status
ON prospect_candidates(discovery_status, total_score);
CREATE INDEX IF NOT EXISTS idx_prospect_candidates_crm
ON prospect_candidates(crm_customer_id);
CREATE INDEX IF NOT EXISTS idx_prospect_candidates_run
ON prospect_candidates(discovery_run_id, created_at);

CREATE TABLE IF NOT EXISTS prospect_scores (
    candidate_id       TEXT PRIMARY KEY REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    trade_score        INTEGER NOT NULL DEFAULT 0,
    product_score      INTEGER NOT NULL DEFAULT 0,
    industry_score     INTEGER NOT NULL DEFAULT 0,
    contact_score      INTEGER NOT NULL DEFAULT 0,
    china_source_score INTEGER NOT NULL DEFAULT 0,
    freshness_score    INTEGER NOT NULL DEFAULT 0,
    total_score        INTEGER NOT NULL DEFAULT 0,
    grade              TEXT NOT NULL DEFAULT 'D',
    score_reason_json  TEXT NOT NULL DEFAULT '[]',
    score_signals_json TEXT NOT NULL DEFAULT '[]',
    calculated_at      TEXT,
    score_version      TEXT NOT NULL DEFAULT 'v2.1'
);
CREATE INDEX IF NOT EXISTS idx_prospect_scores_total ON prospect_scores(total_score DESC);

-- HQ-03 / Quality V3 shadow score. This table is intentionally separate from
-- prospect_scores (V2.1) so evidence experiments cannot change operational scoring.
CREATE TABLE IF NOT EXISTS prospect_quality_scores (
    candidate_id              TEXT PRIMARY KEY REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    score_version             TEXT NOT NULL,
    icp_score                 INTEGER NOT NULL DEFAULT 0,
    purchase_score            INTEGER NOT NULL DEFAULT 0,
    product_application_score INTEGER NOT NULL DEFAULT 0,
    contactability_score      INTEGER NOT NULL DEFAULT 0,
    company_quality_score     INTEGER NOT NULL DEFAULT 0,
    timing_score              INTEGER NOT NULL DEFAULT 0,
    total_score               INTEGER NOT NULL DEFAULT 0,
    grade                     TEXT NOT NULL DEFAULT 'D',
    hard_cap                  INTEGER,
    reason_json               TEXT NOT NULL DEFAULT '[]',
    signal_json               TEXT NOT NULL DEFAULT '[]',
    calculated_at             TEXT
);
CREATE INDEX IF NOT EXISTS idx_prospect_quality_scores_total
ON prospect_quality_scores(total_score DESC, grade);

-- SLO-09 / truthful quality stage-transition ledger.
CREATE TABLE IF NOT EXISTS prospect_quality_transitions (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK(stage IN ('buyer_icp','application_ready','development_ready')),
    event_kind TEXT NOT NULL CHECK(event_kind IN ('baseline','entered')),
    source TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_quality_transition_first_stage
ON prospect_quality_transitions(candidate_id,stage);
CREATE INDEX IF NOT EXISTS idx_quality_transition_daily
ON prospect_quality_transitions(stage,event_kind,observed_at);

-- HQ-04 / HQ-05 structures are created early but remain empty until
-- maturity gates allow Lookalike expansion / Timing persistence.
CREATE TABLE IF NOT EXISTS prospect_seed_links (
    id                TEXT PRIMARY KEY,
    seed_candidate_id TEXT NOT NULL REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    candidate_id      TEXT REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    similarity_score  REAL NOT NULL DEFAULT 0,
    feature_json      TEXT NOT NULL DEFAULT '{}',
    reason_json       TEXT NOT NULL DEFAULT '[]',
    status            TEXT NOT NULL DEFAULT 'proposed',
    discovery_run_id  TEXT REFERENCES discovery_runs(id) ON DELETE SET NULL,
    created_at        TEXT,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_prospect_seed_links_seed
ON prospect_seed_links(seed_candidate_id, similarity_score DESC);

CREATE TABLE IF NOT EXISTS prospect_timing_signals (
    id             TEXT PRIMARY KEY,
    candidate_id   TEXT NOT NULL REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    signal_type    TEXT NOT NULL,
    signal_date    TEXT,
    source_url     TEXT,
    source_title   TEXT,
    confidence     REAL,
    score_delta    INTEGER NOT NULL DEFAULT 0,
    metadata_json  TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_prospect_timing_signals_candidate
ON prospect_timing_signals(candidate_id, signal_date DESC);

-- Preserve a complete, immutable, customer-owned copy of discovery research
-- when an employee promotes a prospect. Deliberately no cascading FK to
-- prospect_candidates: deleting a discovery candidate must not erase the
-- customer's original research evidence.
CREATE TABLE IF NOT EXISTS crm_prospect_research_snapshots (
    customer_id     TEXT PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
    candidate_id    TEXT NOT NULL,
    version         TEXT NOT NULL,
    snapshot_json   TEXT NOT NULL,
    snapshot_hash   TEXT NOT NULL,
    evidence_count  INTEGER NOT NULL DEFAULT 0,
    captured_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_crm_prospect_research_candidate
ON crm_prospect_research_snapshots(candidate_id);

CREATE TABLE IF NOT EXISTS prospect_evidence (
    id             TEXT PRIMARY KEY,
    candidate_id   TEXT NOT NULL REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    product_code   TEXT REFERENCES discovery_products(product_code) ON DELETE SET NULL,
    evidence_type  TEXT NOT NULL,
    source_url     TEXT NOT NULL,
    source_title   TEXT,
    raw_text       TEXT,
    confidence     REAL,
    metadata_json  TEXT NOT NULL DEFAULT '{}',
    provenance     TEXT,
    observed_at    TEXT,
    created_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_prospect_evidence_candidate
ON prospect_evidence(candidate_id, product_code);
CREATE INDEX IF NOT EXISTS idx_prospect_evidence_url
ON prospect_evidence(source_url);

CREATE TABLE IF NOT EXISTS prospect_product_matches (
    id             TEXT PRIMARY KEY,
    candidate_id   TEXT NOT NULL REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    product_code   TEXT NOT NULL REFERENCES discovery_products(product_code) ON DELETE CASCADE,
    match_type     TEXT NOT NULL,
    match_score    INTEGER NOT NULL DEFAULT 0,
    reason         TEXT NOT NULL,
    evidence_count INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT,
    updated_at     TEXT,
    UNIQUE(candidate_id, product_code)
);
CREATE INDEX IF NOT EXISTS idx_prospect_matches_candidate
ON prospect_product_matches(candidate_id, match_score);
CREATE INDEX IF NOT EXISTS idx_prospect_matches_product
ON prospect_product_matches(product_code, match_score);

-- Prospect Discovery V2：候选阶段联系人。与正式 CRM contacts 隔离，
-- 只有经过 verified / accepted 的联系人才能在 Promotion 时进入 CRM。
CREATE TABLE IF NOT EXISTS prospect_contacts (
    id                  TEXT PRIMARY KEY,
    candidate_id        TEXT NOT NULL REFERENCES prospect_candidates(id) ON DELETE CASCADE,
    name                TEXT,
    job_title           TEXT,
    department          TEXT,
    role_type           TEXT NOT NULL DEFAULT 'unknown',
    email               TEXT,
    phone               TEXT,
    whatsapp            TEXT,
    linkedin            TEXT,
    is_gateway          INTEGER NOT NULL DEFAULT 0,
    gateway_reason      TEXT,
    wa_lookup_status    TEXT NOT NULL DEFAULT 'not_checked',
    wa_checked_at       TEXT,
    wa_lookup_source    TEXT,
    wa_lookup_job_id    TEXT,
    source_type         TEXT NOT NULL DEFAULT 'manual',
    source_url          TEXT,
    source_text         TEXT,
    confidence          REAL NOT NULL DEFAULT 0,
    confidence_reason   TEXT,
    verification_reason TEXT,
    verification_signals_json TEXT NOT NULL DEFAULT '[]',
    role_reason         TEXT,
    role_signals_json   TEXT NOT NULL DEFAULT '[]',
    verification_status TEXT NOT NULL DEFAULT 'discovered',
    is_primary          INTEGER NOT NULL DEFAULT 0,
    is_fallback         INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT,
    updated_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_prospect_contacts_candidate
ON prospect_contacts(candidate_id, verification_status, role_type);
CREATE INDEX IF NOT EXISTS idx_prospect_contacts_email
ON prospect_contacts(candidate_id, email);
CREATE INDEX IF NOT EXISTS idx_prospect_contacts_phone
ON prospect_contacts(candidate_id, phone);
CREATE INDEX IF NOT EXISTS idx_prospect_contacts_linkedin
ON prospect_contacts(candidate_id, linkedin);
CREATE UNIQUE INDEX IF NOT EXISTS idx_prospect_contacts_wa_lookup_job_unique
ON prospect_contacts(wa_lookup_job_id)
WHERE wa_lookup_job_id IS NOT NULL AND trim(wa_lookup_job_id)<>'';

CREATE TABLE IF NOT EXISTS discovery_runs (
    id                   TEXT PRIMARY KEY,
    product_scope        TEXT NOT NULL DEFAULT '[]',
    country_scope        TEXT NOT NULL DEFAULT '[]',
    created_by           TEXT NOT NULL DEFAULT 'manual_api',
    acquisition_run_id   TEXT,
    queries_json         TEXT NOT NULL DEFAULT '[]',
    intent_stats_json    TEXT NOT NULL DEFAULT '{}',
    funnel_stats_json    TEXT NOT NULL DEFAULT '{}',
    progress_json        TEXT NOT NULL DEFAULT '{}',
    settings_snapshot_json TEXT NOT NULL DEFAULT '{}',
    status               TEXT NOT NULL DEFAULT 'pending'
                         CHECK(status IN ('pending','running','completed','failed','stopped')),
    started_at           TEXT,
    completed_at         TEXT,
    found_companies      INTEGER NOT NULL DEFAULT 0,
    new_candidates       INTEGER NOT NULL DEFAULT 0,
    qualified_candidates INTEGER NOT NULL DEFAULT 0,
    error                TEXT
);
CREATE INDEX IF NOT EXISTS idx_discovery_runs_status
ON discovery_runs(status, started_at);
CREATE INDEX IF NOT EXISTS idx_discovery_runs_created_by
ON discovery_runs(created_by, started_at);

-- Daily Acquisition DA-02: one summary/state row per Beijing business day.
-- This table is metadata only; it does not grant Discovery/Promotion/outbound authority.
CREATE TABLE IF NOT EXISTS acquisition_daily_runs (
    id                         TEXT PRIMARY KEY,
    business_date              TEXT NOT NULL,
    timezone                   TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    status                     TEXT NOT NULL DEFAULT 'running'
                               CHECK(status IN ('running','paused','completed','failed')),
    target_discovered          INTEGER NOT NULL DEFAULT 0,
    target_researched          INTEGER NOT NULL DEFAULT 0,
    target_qualified           INTEGER NOT NULL DEFAULT 0,
    target_promoted            INTEGER NOT NULL DEFAULT 0,
    target_first_touch_drafts  INTEGER NOT NULL DEFAULT 0,
    actual_discovered          INTEGER NOT NULL DEFAULT 0,
    actual_researched          INTEGER NOT NULL DEFAULT 0,
    actual_qualified           INTEGER NOT NULL DEFAULT 0,
    actual_promoted            INTEGER NOT NULL DEFAULT 0,
    actual_first_touch_drafts  INTEGER NOT NULL DEFAULT 0,
    email_drafts_created       INTEGER NOT NULL DEFAULT 0,
    whatsapp_drafts_created    INTEGER NOT NULL DEFAULT 0,
    replies_received           INTEGER NOT NULL DEFAULT 0,
    opportunities_created      INTEGER NOT NULL DEFAULT 0,
    approval_total_at_start    INTEGER NOT NULL DEFAULT 0,
    approval_total_at_end      INTEGER NOT NULL DEFAULT 0,
    stop_reason                TEXT,
    last_action                TEXT,
    last_error                 TEXT,
    policy_json                TEXT NOT NULL DEFAULT '{}',
    snapshot_json              TEXT NOT NULL DEFAULT '{}',
    started_at                 TEXT NOT NULL,
    updated_at                 TEXT NOT NULL,
    completed_at               TEXT,
    UNIQUE(business_date, timezone)
);
CREATE INDEX IF NOT EXISTS idx_acquisition_daily_runs_date
ON acquisition_daily_runs(business_date DESC, timezone);

-- 字段变更审计（UP-20）
CREATE TABLE IF NOT EXISTS change_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entity      TEXT NOT NULL,          -- customers / contacts / tasks / events / quotes / email_outbox
    entity_id   TEXT NOT NULL,
    field       TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    actor         TEXT,
    reason        TEXT,
    worker_run_id TEXT,
    evidence_json TEXT,
    changed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_changelog_entity ON change_log(entity, entity_id);
CREATE INDEX IF NOT EXISTS idx_changelog_time   ON change_log(changed_at);
CREATE INDEX IF NOT EXISTS idx_changelog_worker_run ON change_log(worker_run_id);

-- CRM 站内信：退信、同步失败等需要人工感知的系统事件。
CREATE TABLE IF NOT EXISTS crm_notifications (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL,
    severity          TEXT NOT NULL DEFAULT 'info',
    title             TEXT NOT NULL,
    body              TEXT,
    customer_id       TEXT REFERENCES customers(id) ON DELETE SET NULL,
    outbox_id         TEXT REFERENCES email_outbox(id) ON DELETE SET NULL,
    bounce_id         TEXT REFERENCES email_bounces(id) ON DELETE SET NULL,
    dedupe_key        TEXT NOT NULL UNIQUE,
    is_read           INTEGER NOT NULL DEFAULT 0,
    read_at           TEXT,
    is_resolved       INTEGER NOT NULL DEFAULT 0,
    resolved_at       TEXT,
    occurrence_count  INTEGER NOT NULL DEFAULT 1,
    last_occurred_at  TEXT,
    created_at        TEXT,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_unread
ON crm_notifications(is_read, updated_at);
CREATE INDEX IF NOT EXISTS idx_notifications_customer
ON crm_notifications(customer_id, updated_at);

-- iPhone / PWA Web Push: subscriptions, active human-action alert lifecycle, and
-- durable per-device delivery attempts. Phase 1 only emits approval/needs_human/P1.
CREATE TABLE IF NOT EXISTS web_push_subscriptions (
    id              TEXT PRIMARY KEY,
    endpoint        TEXT NOT NULL UNIQUE,
    p256dh          TEXT NOT NULL,
    auth            TEXT NOT NULL,
    user_agent      TEXT,
    device_label    TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1,
    failure_count   INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    last_success_at TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_web_push_sub_enabled
ON web_push_subscriptions(enabled, updated_at);

CREATE TABLE IF NOT EXISTS web_push_alert_state (
    source_key        TEXT PRIMARY KEY,
    category          TEXT NOT NULL,
    source_ref        TEXT,
    title             TEXT NOT NULL,
    body              TEXT,
    target_url        TEXT NOT NULL,
    priority          INTEGER NOT NULL DEFAULT 2,
    active            INTEGER NOT NULL DEFAULT 1,
    activation_no     INTEGER NOT NULL DEFAULT 1,
    activated_at      TEXT NOT NULL,
    source_updated_at TEXT,
    first_seen_at     TEXT NOT NULL,
    last_seen_at      TEXT NOT NULL,
    resolved_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_web_push_alert_active
ON web_push_alert_state(active, category, priority);

CREATE TABLE IF NOT EXISTS web_push_deliveries (
    id              TEXT PRIMARY KEY,
    source_key      TEXT NOT NULL REFERENCES web_push_alert_state(source_key) ON DELETE CASCADE,
    activation_no   INTEGER NOT NULL,
    subscription_id TEXT NOT NULL REFERENCES web_push_subscriptions(id) ON DELETE CASCADE,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    sent_at         TEXT,
    UNIQUE(source_key, activation_no, subscription_id)
);
CREATE INDEX IF NOT EXISTS idx_web_push_delivery_due
ON web_push_deliveries(status, next_attempt_at, created_at);

-- Provider 调用审计：记录按任务动态路由并实际注入的本机 skills；不授予任何业务执行权限。
CREATE TABLE IF NOT EXISTS provider_call_audit (
    id                    TEXT PRIMARY KEY,
    task_name             TEXT NOT NULL,
    prompt_version        TEXT NOT NULL,
    provider_mode         TEXT NOT NULL,
    model                 TEXT,
    status                TEXT NOT NULL,
    customer_id           TEXT,
    prospect_candidate_id TEXT,
    crm_task_id           TEXT,
    event_id              TEXT,
    inbound_id            TEXT,
    skill_routing_version TEXT NOT NULL,
    skill_routing_json    TEXT NOT NULL DEFAULT '{}',
    skills_loaded_json    TEXT NOT NULL DEFAULT '[]',
    skill_manifests_json  TEXT NOT NULL DEFAULT '[]',
    jev_policy_json       TEXT NOT NULL DEFAULT '{}',
    error                 TEXT,
    started_at            TEXT,
    finished_at           TEXT,
    created_at            TEXT
);
CREATE INDEX IF NOT EXISTS idx_provider_call_audit_time ON provider_call_audit(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_provider_call_audit_task ON provider_call_audit(task_name,created_at DESC);

-- WhatsApp 回复辅助：仅保存 AI 建议和风险，不授予发送权限。
CREATE TABLE IF NOT EXISTS whatsapp_reply_assist (
    id                    TEXT PRIMARY KEY,
    event_id              TEXT NOT NULL UNIQUE REFERENCES events(id) ON DELETE CASCADE,
    customer_id           TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    contact_id            TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    provider              TEXT NOT NULL,
    model                 TEXT,
    prompt_version        TEXT NOT NULL,
    input_hash            TEXT NOT NULL,
    status                TEXT NOT NULL, -- analyzed / needs_review / stale / failed
    summary               TEXT,
    suggested_next_step   TEXT,
    suggested_message     TEXT,
    risk_flags_json       TEXT NOT NULL DEFAULT '[]',
    confidence            REAL,
    provider_payload_json TEXT,
    reply_outbox_id       TEXT REFERENCES whatsapp_outbox(id) ON DELETE SET NULL,
    error                 TEXT,
    created_at            TEXT,
    updated_at            TEXT,
    analyzed_at           TEXT
);
CREATE INDEX IF NOT EXISTS idx_wa_reply_assist_customer ON whatsapp_reply_assist(customer_id);
CREATE INDEX IF NOT EXISTS idx_wa_reply_assist_status ON whatsapp_reply_assist(status);
CREATE INDEX IF NOT EXISTS idx_wa_reply_assist_outbox ON whatsapp_reply_assist(reply_outbox_id);

-- 全文检索（UP-13）：中文按字切分后入索引，见 importers/common.py:fts_text()
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    event_id UNINDEXED,
    customer_id UNINDEXED,
    customer_name,
    subject,
    body,
    outcome,
    products,
    tokenize = 'unicode61'
);

-- Read-only WhatsApp inbox staging. Unmatched/ambiguous messages stay here until
-- identity is uniquely resolved; this table never grants outbound send permission.
CREATE TABLE IF NOT EXISTS whatsapp_inbound (
    id TEXT PRIMARY KEY,
    phone_e164 TEXT NOT NULL,
    message_key TEXT NOT NULL,
    direction TEXT NOT NULL DEFAULT 'inbound',
    timestamp_text TEXT,
    message_type TEXT NOT NULL DEFAULT 'text',
    body TEXT,
    attachment_name TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    content_hash TEXT,
    match_status TEXT NOT NULL DEFAULT 'unmatched',
    customer_id TEXT REFERENCES customers(id) ON DELETE SET NULL,
    contact_id TEXT REFERENCES contacts(id) ON DELETE SET NULL,
    event_id TEXT REFERENCES events(id) ON DELETE SET NULL,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE(phone_e164,message_key)
);
CREATE INDEX IF NOT EXISTS idx_whatsapp_inbound_match ON whatsapp_inbound(match_status);
CREATE INDEX IF NOT EXISTS idx_whatsapp_inbound_phone ON whatsapp_inbound(phone_e164);

-- Acquisition Supply SLO-06: real daily history + bounded event ledger.
-- These tables record observed controller state only; they never drive approval/send policy.
CREATE TABLE IF NOT EXISTS acquisition_supply_daily (
    business_date           TEXT PRIMARY KEY,
    timezone                TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    policy_json             TEXT NOT NULL,
    metrics_json            TEXT NOT NULL,
    inventory_json          TEXT NOT NULL,
    deficits_json           TEXT NOT NULL,
    forecast_json           TEXT NOT NULL,
    state                   TEXT NOT NULL,
    primary_deficit         TEXT,
    recovery_stage          TEXT,
    last_action             TEXT,
    last_action_at          TEXT,
    recovery_count          INTEGER NOT NULL DEFAULT 0,
    alert_level             TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acquisition_supply_events (
    id              TEXT PRIMARY KEY,
    business_date   TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    state_before    TEXT,
    state_after     TEXT,
    lane            TEXT,
    source_id       TEXT,
    reason          TEXT,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_acquisition_supply_events_day
ON acquisition_supply_events(business_date,created_at);
CREATE INDEX IF NOT EXISTS idx_acquisition_supply_events_type
ON acquisition_supply_events(event_type,business_date);

-- Production Observation / Source ROI Maturation.
-- One truthful cumulative observation per business day and enabled Source.
-- The first observed day is marked baseline and must never be interpreted as
-- "new today" production.
CREATE TABLE IF NOT EXISTS source_roi_daily (
    business_date       TEXT NOT NULL,
    source_id           TEXT NOT NULL,
    source_name         TEXT NOT NULL,
    portfolio_tier      TEXT,
    acceptance_state    TEXT,
    maturity_stage      TEXT NOT NULL,
    run_count           INTEGER NOT NULL DEFAULT 0,
    discovered          INTEGER NOT NULL DEFAULT 0,
    buyer_icp           INTEGER NOT NULL DEFAULT 0,
    application_ready   INTEGER NOT NULL DEFAULT 0,
    contactable         INTEGER NOT NULL DEFAULT 0,
    qualified           INTEGER NOT NULL DEFAULT 0,
    promoted            INTEGER NOT NULL DEFAULT 0,
    contacted           INTEGER NOT NULL DEFAULT 0,
    replied             INTEGER NOT NULL DEFAULT 0,
    quoted              INTEGER NOT NULL DEFAULT 0,
    won                 INTEGER NOT NULL DEFAULT 0,
    is_baseline         INTEGER NOT NULL DEFAULT 0,
    snapshot_json       TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (business_date,source_id)
);
CREATE INDEX IF NOT EXISTS idx_source_roi_daily_source_date
ON source_roi_daily(source_id,business_date);
CREATE INDEX IF NOT EXISTS idx_source_roi_daily_stage_date
ON source_roi_daily(maturity_stage,business_date);


-- Deterministic Commercial Progress Projector audit/idempotency ledger.
CREATE TABLE IF NOT EXISTS commercial_projection_facts (
    id          TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL,
    source_id   TEXT NOT NULL,
    fact_key    TEXT NOT NULL,
    customer_id TEXT REFERENCES customers(id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL DEFAULT '{}',
    target_kind TEXT,
    target_id   TEXT,
    status      TEXT NOT NULL DEFAULT 'projected',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE(source_kind, source_id, fact_key)
);
CREATE INDEX IF NOT EXISTS idx_commercial_projection_customer
ON commercial_projection_facts(customer_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_commercial_projection_target
ON commercial_projection_facts(target_kind, target_id);


-- Bounded public multi-source procurement contact discovery and audits.
-- Search excerpts are only leads, not verified employment or send approval.
CREATE TABLE IF NOT EXISTS crm_procurement_research (
    customer_id TEXT PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_due_at TEXT,
    queries_json TEXT NOT NULL DEFAULT '[]',
    findings_json TEXT NOT NULL DEFAULT '[]',
    covered_sources_json TEXT NOT NULL DEFAULT '[]',
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_crm_procurement_research_due
ON crm_procurement_research(status,next_due_at);

-- Performance indexes for hot orchestrator, discovery, and funnel queries.
CREATE INDEX IF NOT EXISTS idx_wos_step_status_time
ON worker_orchestrator_steps(step_name,status,COALESCE(finished_at,updated_at),id);
CREATE INDEX IF NOT EXISTS idx_wos_step_started
ON worker_orchestrator_steps(step_name,status,started_at,id);
CREATE INDEX IF NOT EXISTS idx_wos_step_finished
ON worker_orchestrator_steps(step_name,status,finished_at,id);
CREATE INDEX IF NOT EXISTS idx_wos_daily_acq_inv
ON worker_orchestrator_steps(id)
WHERE step_name='daily_acquisition' AND instr(result_json,'inventory_fingerprint')>0;

CREATE INDEX IF NOT EXISTS idx_discovery_runs_pilot_stats
ON discovery_runs(status,COALESCE(completed_at,started_at),id)
WHERE json_valid(progress_json) AND json_type(progress_json,'$.source_pilot_stats') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_prospect_candidates_created_at
ON prospect_candidates(created_at);
CREATE INDEX IF NOT EXISTS idx_prospect_candidates_last_contact_res
ON prospect_candidates(last_contact_research_at);
CREATE INDEX IF NOT EXISTS idx_prospect_candidates_updated_status
ON prospect_candidates(updated_at,discovery_status,total_score);

CREATE INDEX IF NOT EXISTS idx_customers_source_primary
ON customers(source_primary,created_at);
CREATE INDEX IF NOT EXISTS idx_agent_work_runs_actor_status_started
ON agent_work_runs(actor,status,started_at);
