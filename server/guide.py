"""Agent 自助说明书（`GET /api/guide`）。

为什么要做这个：用户希望「任何 AI agent 都能代替他维护系统」。Agent 拿到一个
HTTP 服务地址时，最需要的是**一份能说明白怎么读、怎么写、有什么禁忌的文档**，
而且必须随代码一起更新——所以正文里的硬约束从 taxonomy 动态拼，
路由清单从实际注册的 router 里扫出来，避免文档和实现漂移。
"""

API_GUIDE = """# 客户跟进系统 · Agent 接口说明

青岛洛克化工（Qingdao Luoke Chemical）外贸客户跟进系统的本地 HTTP API。
**你可以直接调用它代替人工维护客户数据。** 所有写操作都会进 `change_log` 审计表，
人工在网页上能看到「谁在什么时候改了什么」。

- 服务地址：默认 `http://127.0.0.1:4180`
- 交互式文档：`GET /docs`（OpenAPI）／`GET /openapi.json`（机器可读）
- 词表获取：`GET /api/taxonomy`

---

## 一、推荐的 Agent 工作流

```
1. GET  /api/customers?q=<公司名>        先查是否已存在（去重）
2. GET  /api/customers/{id}/full         一次拿全上下文（背调+联系人+事件+待办+报价+邮件草稿+变更）
3. ---- 做你要做的事 ----
4. POST /api/customers                   新建客户（幂等，命中已有会返回已有 id）
   PUT  /api/customers/{cid}/profile     写入背调资料 markdown
   POST /api/customers/{cid}/events/bulk 批量录入互动记录
5. GET  /api/customers/{cid}/full        复核结果
```

**核心原则：先读后写；写入幂等；不确定就问用户，不要猜。**

---

## 二、硬约束（违反会破坏业务数据）

1. **可销售产品池 = 洛可 PRODUCT LIST 目录册全部产品 + 用户明确确认可供应的例外产品。**
   目录册中的产品（包括 ADP）均可根据客户实际应用和证据进行定向推荐；“通用宣传主推清单”
   只用于控制公开开发文案的篇幅，**不得被解释为目录内其他产品禁售或禁推**。对外话术里出现的
   每个牌号仍要先过 `GET /api/products/check?codes=AO-1010,UV-326`；返回 `unknown` 的牌号不得
   对外承诺供应，除非用户随后明确确认可供应并将其加入例外产品库。
   （历史上反复出现过把 CEPPA / TBC / Sb2O3 写进邮件的事故。）

2. **排除俄罗斯与伊朗客户。** 包括注册地、实际经营地、或明确最终目的地。
   不得通过第三国、关联公司、转运或改名规避。
   排除时改 `status=不再开发` 并写 `exclude_reason`，**不要删除记录**。

3. **原邮箱退信/被拒收后不得继续向该地址发送。** 用
   `POST /api/contacts/{id}/verify` 核验，结果为 `无MX`/`语法非法` 会自动置
   `is_do_not_send=1`。

4. **状态只能用受控词表**（见 `GET /api/taxonomy`）。自由文本会被拒绝或归一，
   原始写法记到 `status_raw`。已确认事实优先：有客户回复事件就必须推进为 `已回复`。

5. **不要覆盖人工写的内容。** 背调资料用 `mode=append` 追加，
   除非用户明确要求重写整篇。

6. **删除客户必须显式确认**（`DELETE /api/customers/{id}?confirm=<客户名>`）。
   只是想停掉请改 `status`，不要删。

7. **邮件批准必须落库并绑定 content_hash，不能把聊天里的“可以发”当成数据库批准。**
   先从最新 `GET /api/email-outbox/{id}` 读取 `content_hash`，再把它作为
   `expected_content_hash` 调 `POST /api/email-outbox/{id}/approve`。若期间 To / CC /
   Subject / Body / Attachments / 北京时间发送时间发生变化，接口或状态机会要求重新批准。

8. **批准 ≠ 发送。** 真正调用 Email MCP 必须再走 `send-now` 或 `schedule`，并再次提交当前
   `expected_content_hash`。服务端会在网络调用前重新检查客户排除/停止状态、联系人禁发/退信、
   task 是否仍 open、附件是否存在和 approval 是否仍有效。Email MCP bridge 不可用时不得绕过。

---

## 三、关键接口

### 3.1 读

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/customers?q=&priority=&stage=&excluded=0\\|1\\|all&order=` | 列客户（含节奏/该跟进标记） |
| GET | `/api/customers/{cid}` | 客户卡（含派生字段、主备收件人、推荐发送时间） |
| GET | `/api/customers/{cid}/full` | **一次拿全**：客户+背调资料+联系人+事件+待办+报价+邮件草稿+变更 |
| GET | `/api/customers/{cid}/timeline` | 时间线 + 待办 |
| GET | `/api/customers/{cid}/profile` | 背调资料 markdown |
| GET | `/api/customers/{cid}/email-outbox` | 该客户的 CRM 邮件草稿列表 |
| GET | `/api/email-outbox/{id}` | 单封 CRM 邮件草稿 |
| GET | `/api/email-mcp/health` | 检查本机 Email MCP HTTP bridge |
| GET | `/api/customers/{cid}/sendplan` | 推荐发送时间（客户当地 + 北京时间） |
| GET | `/api/search?q=` | 全文检索（**支持中文**，按字切分索引） |
| GET | `/api/workbench?wa_in_hours=&wa_window=` | 今日工作台七桶 + `wa` 块（**现在可发 WhatsApp**：到点该跟进 × 客户当地工作时间(周一–五 09:00–17:00) × 已过当地 10:30 × 当地今天未触达）；`wa_in_hours=0` 放宽为「只看该不该发」 |
| GET | `/api/board` | 按状态分列的看板 |
| GET | `/api/gaps?field=` | 字段缺口（哪些客户缺国家/优先级…） |
| GET | `/api/duplicates` | 疑似重复主体对 |
| GET | `/api/quotes?product=&customer=` | 报价台账（含按牌号比价聚合） |
| GET | `/api/dossier?product=&file_type=` | 资料台账（给谁发过什么文件） |
| GET | `/api/products/check?codes=` | 牌号是否在洛可清单内 |
| GET | `/api/taxonomy` | 全部受控词表 |
| GET | `/api/digest` | 每日待办汇总（markdown 文本） |

### 3.2 写

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/customers` | **新建客户（幂等去重）**，可同时建首个联系人+首条事件 |
| PATCH | `/api/customers/{cid}/fields` | 改客户任意白名单字段（含 `status`/`profile_md`） |
| POST | `/api/customers/bulk-fields` | 批量给多家写同一组字段 |
| PUT | `/api/customers/{cid}/profile` | 写背调资料（`mode=replace\\|append`） |
| POST | `/api/customers/{cid}/events` | 记一条互动 |
| POST | `/api/customers/{cid}/events/bulk` | **批量记互动** |
| PATCH | `/api/events/{eid}` | 改事件（批次/意图/正文…），自动重建检索索引 |
| DELETE | `/api/events/{eid}` | 删事件 |
| POST | `/api/customers/{cid}/contacts` | 加联系人 |
| PATCH | `/api/contacts/{id}` | 改联系人（含 `is_primary`/`is_fallback`/`is_do_not_send`） |
| POST | `/api/contacts/{id}/verify` | 核验邮箱（MX） |
| POST | `/api/customers/{cid}/quotes` | 登记报价（结构化） |
| POST | `/api/customers/{cid}/tasks` | 加待办（`is_send=1` 标记为预约发送） |
| POST | `/api/customers/{cid}/email-outbox` | 创建待批准邮件并计算 `content_hash`；**不发送** |
| PATCH | `/api/email-outbox/{id}` | 编辑邮件；发送关键内容变化会自动让批准失效 |
| POST | `/api/email-outbox/{id}/approve` | 批准精确版本；body 必须带最新 `expected_content_hash` |
| GET | `/api/email-approvals` | 集中待审批页数据：发送前邮件 + 客户/联系人/来源/风险上下文 + 汇总数量 |
| POST | `/api/email-outbox/{id}/revoke-approval` | 人工撤销批准 |
| POST | `/api/email-outbox/{id}/send-now` | 把批准版本交给 Email MCP 立即发送；body 带当前 hash |
| POST | `/api/email-outbox/{id}/schedule` | 创建 Email MCP 定时任务并保存 msgid；body 带当前 hash |
| POST | `/api/email-outbox/{id}/cancel-schedule` | 取消 scheduled 邮件的 MCP 定时任务 |
| POST | `/api/email-outbox/{id}/sync-result` | 按 external_id 拉取该邮件的 MCP 结果并回写 CRM |
| POST | `/api/email-outbox/sync-results` | 批量同步所有 scheduled/sending 邮件 |
| GET | `/api/email-bounces/status` | 查看退信 worker、UID 游标、匹配统计和最近记录 |
| POST | `/api/email-bounces/sync` | 显式扫描新永久 DSN 并安全写回 CRM |
| GET | `/api/email-replies/status` | 查看普通回复 worker、UID 游标、匹配统计和最近收件 |
| POST | `/api/email-replies/sync` | 显式扫描普通收件并保守关联/入库 CRM |
| GET | `/api/email-ai/status` | 查看 AI provider、待分析回复、分析统计和最近结果 |
| POST | `/api/email-inbound/{id}/analyze` | 分析一封唯一匹配真实回复；安全结果可生成未批准草稿 |
| POST | `/api/email-ai/analyze-pending` | 批量分析待处理真实回复；绝不自动发送 |
| GET | `/api/email-followups/status` | 查看到期跟进候选、生成记录、阻止原因和 provider 状态 |
| POST | `/api/tasks/{tid}/generate-followup` | 为单个到期 Email 待办生成安全建议/待批准草稿 |
| POST | `/api/email-followups/generate-due` | 批量处理到期候选；只生成 `awaiting_approval` 草稿 |
| DELETE | `/api/email-outbox/{id}` | 删除尚未进入发送流程的邮件 |
| GET | `/api/whatsapp-approvals` | WhatsApp 待审核/已批准/插件队列/失败集中视图 |
| POST | `/api/customers/{cid}/whatsapp-outbox` | 创建 WhatsApp 待审核消息；绝不直接排程 |
| PATCH | `/api/whatsapp-outbox/{id}` | 编辑显示名称/号码/正文/时间/模式；改动自动使批准失效 |
| POST | `/api/whatsapp-outbox/{id}/approve` | 人工批准当前 WhatsApp content_hash；不排程 |
| POST | `/api/whatsapp-outbox/{id}/schedule` | 已批准后第二次确认，调用本地浏览器插件 bridge 排程 |
| POST | `/api/whatsapp-outbox/{id}/sync-result` | 手工同步插件执行状态 |
| PATCH | `/api/tasks/{tid}` | 待办改状态/改期/改 `is_send` |
| POST | `/api/tasks/{tid}/complete` | 完成待办；预约发送会按 `sent_at` 自动记一条 outbound 事件，**并按 note 里的「无回复后续分支」自动建下一条待办（返回 `next_task_id`）** |
| POST | `/api/duplicates/merge` | 合并重复主体（`{keep, drop}`） |
| POST | `/api/products` · `/api/products/bulk` | 录入产品资料 |
| POST | `/api/backups` · `/api/reindex` | 备份 · 重建检索索引 |
| DELETE | `/api/customers/{cid}?confirm=<客户名>` | 删除客户（不可逆，需确认） |

### 3.3 邮件 approval + content_hash

邮件创建后默认是 `awaiting_approval`。`content_hash` 绑定以下发送关键字段：
`to_addr + cc + subject + body_text + body_html + attachments + send_at_beijing`。
批准时服务端会重新计算当前 hash，并与调用方提交的 `expected_content_hash` 比较；不一致返回 409，
避免用户看的是 A 版、数据库已经变成 B 版却误批准。`approval_valid=true` 仅表示数据库中的
当前内容与已批准 hash 完全一致。批准动作本身不发邮件。
网页首选入口是顶部「待审批」页：集中核对所有待审核草稿，并在批准后继续显示为「已批准待发送」。单客户详情中的邮件草稿区仍保留相同审批能力。两个入口调用的是同一套 API，不存在绕过审批的第二套逻辑。

### 3.4 CRM → Email MCP

真正发信需要第二次明确动作：无 `send_at_beijing` 的 approved 邮件调用 `send-now`；带计划时间的
approved 邮件调用 `schedule`。两者都再次提交最新 `expected_content_hash`，CRM 会先执行发送前风控。
定时成功后保存 `email_mcp_msgid` 并进入 `scheduled`；后台默认每 15 秒从 Email MCP durable job 查询结果。
立即发送若拿到明确终态，会在同一请求内回写 CRM。`sent` 会保存 `sent_at` / SMTP Message-ID / SMTP+归档状态，
并自动创建 outbound event、完成关联 task、推进客户状态及生成下一步待办；`sent_archive_failed` 同样视为已发送，
但 `needs_attention=1` 且**禁止重新发 SMTP**；`failed` 不创建发送事件、不完成 task。
第 5 项已实现：CRM 用 `email_outbox.id` 作为 `external_id`；Email MCP 对该键唯一持久化。HTTP 超时后先按 `external_id` 查询 durable record，找到就恢复真实状态；暂时查不到则保持 `sending` 锁定并继续后台核对，**不会自动重复 SMTP**。

### 3.4.1 CRM → WhatsApp Message Scheduler

WhatsApp 定时消息也走两阶段门禁。先创建 `whatsapp_outbox.awaiting_approval`，用户在顶部「待审批」页核对
**WhatsApp 顶部显示名称 + E.164 号码 + 正文 + 北京时间 + 执行方式** 并点击「批准此版本」。
批准绑定这些字段的 `content_hash`，但不会创建浏览器任务；之后用户还必须点击「调用插件定时发送」。

真正排程时 CRM 把 `whatsapp_outbox.id` 作为 `externalId`、批准 hash 作为 `requestHash` 调用
`127.0.0.1:41739`。本地 bridge 对 externalId 做唯一幂等：同键同版本重试返回原任务，同键不同 hash 返回冲突，
因此网络超时后不会重复创建第二个 WhatsApp 定时任务。Edge 扩展导入后将 `extension_task_id / extension_status`
回写 bridge；CRM 常驻 worker 默认每 15 秒同步。只有 `extension_status=sent` 才创建 WhatsApp outbound event、
完成来源 task 并更新客户状态；`failed / missed / awaiting_confirmation` 留在待审批页要求人工处理。

### 3.5 发送结果回写

Outbox 的终态以 Email MCP 为事实源：`sent / sent_archive_failed / failed / cancelled`。SMTP 与 Sent 归档必须分开记录。
定时任务可调用 `POST /api/email-outbox/{id}/sync-result` 手工同步；常驻服务会自动调用同一逻辑。
CRM `events.message_id` 保存 outbound RFC Message-ID，供后续普通回复通过 `In-Reply-To / References` 关联。

### 3.6 external_id 幂等

每条 CRM `email_outbox` 的 `id` 就是跨服务 `external_id`，当前已批准版本的 `content_hash` 同时作为 `request_hash`。CRM 每次 `send-now` / `schedule` 都把两者传给 Email MCP；Email MCP durable outbox 以 `external_id UNIQUE` 约束并保存 `mode + request_hash`。同键同版本重试只返回原 `msgid/状态`；同键不同版本返回 409 幂等冲突。

`GET /email/jobs/{ref}` 在邮件服务侧同时接受内部 `msgid` 或 `external_id`。CRM 的结果同步优先按 `external_id` 查询，只对旧数据回退使用 `email_mcp_msgid`。因此网络超时后的恢复动作是“查询原请求”，而不是“再发一次”。

### 3.7 自动退信同步

只处理真正的 `message/delivery-status` 永久失败；`4.x.x` 临时错误和普通客户回复都不会被当作退信。CRM 优先按 `Original-Message-ID + recipient` 关联原 Outbox；缺少 Message-ID 时只有唯一的 `recipient + 原主题` 才能自动匹配，歧义/未匹配记录只进入退信审计表，不自动禁发。

确认匹配后，系统只把 DSN 指定的失败地址标记 `email_status=bounce / verify_result=退信 / is_do_not_send=1`，创建一条 `退信` 事件，并在原 Outbox 保存 `bounced_recipients` 与 `partial_bounce/bounced`。**一封邮件一个地址退信，不等于同封其他 To/CC 也失败。** 若同客户存在未禁发备用联系人，只记录候选，不自动发送。

IMAP 用 `UIDVALIDITY + UID` 游标增量读取，`(folder, UIDVALIDITY, uid, recipient)` 唯一键保证重复同步不重复事件；若邮箱重建导致 UIDVALIDITY 变化，会从新 generation 的 UID 1 安全重扫。读取/解析某 UID 失败会停在该 UID 前，不静默跳过。后台 worker 默认开启（`EMAIL_BOUNCE_SYNC_ENABLED=1`，默认 60 秒）；网易企业邮等以 `message-delivery-status` 附件返回的 DSN 同样支持。疑似系统退信却无法安全解析时必须停住游标并发站内告警。成功退信、未匹配/歧义退信、同步失败都会写持久 CRM 站内消息，重复扫描按稳定 key 幂等。

### 3.8 普通客户回复同步

第 7 项只做“收件 + 关联 + 入库”。Email MCP 的 `/imap/replies` 解析 `Message-ID / In-Reply-To / References / From / To / Cc / Subject`、正文和附件元数据；附件内容本身不写入 CRM。DSN 明确交给退信流程；bulk/list/no-reply 系统邮件忽略；RFC 自动回复入库为 `自动回复`，但不算有效回复。

自动关联按以下顺序执行：`In-Reply-To` → `References` → 唯一精确发件邮箱 → 唯一 outbound recipient+subject。任何跨客户冲突、同一 fallback 命中多封 outbound 或无法唯一确认的来件，都只记录成 `ambiguous/unmatched`，不强行挂客户。**不允许按邮箱域名、签名或公司名推断关联。**

真实回复会创建 inbound `客户回复` event，并把仍处于前序阶段的客户推进到「已回复」；自动回复不推进状态。此步骤不会创建 email_outbox 草稿、不会调用 AI、不会自动回复，也不会自动发送下一步。`email_inbound` 用 `UIDVALIDITY + UID` 与 RFC Message-ID 双重去重。代码默认 `EMAIL_REPLY_SYNC_ENABLED=0`，但正式启动脚本会启用该 worker，并按 `EMAIL_REPLY_SYNC_INTERVAL`（当前启动默认 600 秒）运行；worker 在服务启动/热重载后会**立即同步一次**，之后再按周期扫描，避免 reload 不断重置首轮等待。人工仍可调用 `/api/email-replies/sync` 立即扫描。

### 3.9 AI 回复分析

第 8 项把 AI 推断与 CRM 客户事实分层。只允许 `email_inbound.kind=reply + match_status=applied` 的唯一匹配真实回复进入 AI；自动回复、DSN、未匹配/歧义邮件直接拒绝。分析结果单独落 `email_reply_analysis`，不会自动覆盖 `events.intent` 或人工确认记录。

provider 默认 fail-closed：`EMAIL_AI_MODE=disabled`。测试模式必须同时设置 `EMAIL_AI_MODE=fake EMAIL_AI_ALLOW_FAKE=1`；真实模型通过 `EMAIL_AI_MODE=http` 和 `EMAIL_AI_HTTP_URL` 接入私有/本机结构化分析服务。后台 worker 默认关闭（`EMAIL_AI_SYNC_ENABLED=0`），可人工调用单封分析或 `/api/email-ai/analyze-pending`。

模型上下文包含当前客户、联系人、最近事件和 CRM 产品库，但**不提供报价价格作为可自由生成事实**。输出产品再次经过 CRM 产品库 + UV-1/THOP/HALS-783/AO-1520 用户确认例外校验。清单外牌号、明确货币价格、未经核验的“100% replacement/direct equivalent/认证合规”承诺等会进入 `needs_review`，不会自动创建草稿。

无风险结果才生成 `email_outbox.awaiting_approval`，To=客户实际来件地址，固定 Alex Li 签名，不带计划发送时间。之后仍必须按现有 `content_hash → approve → send/schedule` 两阶段人工确认链路执行。AI 分析本身永远不批准、不排程、不发 SMTP。

### 3.10 半自动客户跟进

第 9 项只处理到期、open、`is_send=1` 且渠道能唯一判断为 Email 的 `action/follow_up` 待办。系统在调用 AI 前先检查：客户是否已在 task anchor 之后真实回复、是否被排除/合并/暂停/标记无效或不再开发、是否有唯一可发送联系人、同客户是否已有待处理/已批准/已排程邮件、待办时间是否明确且未严重过期。任一条件不满足都写 `email_followup_generation.status=blocked`，不调用发送链路。

通过门禁后，模型上下文包括客户资料、联系人、待办、最近事件、最后一封 outbound 邮件和已确认产品代码；不把报价价格作为模型可自由使用的事实。AI 输出继续过产品库、价格、替代/认证承诺和 China 来源表达风控。有风险则 `needs_review` 且不建草稿；无风险才创建与 task 绑定的 `email_outbox.awaiting_approval`。

`email_followup_generation.task_id UNIQUE` 保证同一待办重复运行不重复建草稿。后台生成默认 `EMAIL_FOLLOWUP_SYNC_ENABLED=0`；可通过单条 API 或「工具 → 半自动跟进」人工生成，也可显式调用批量到期接口。

**生成不等于发送。** 草稿仍需人工批准当前 `content_hash`，之后还要再次明确选择立即发送或定时发送。派发瞬间会再次执行 Phase 9 门禁，所以如果生成/批准后客户新回复，发送会被 409 阻止。系统不会自动批准、自动排程、自动 SMTP，也不会把 WhatsApp 待办改造成自动邮件。

邮件真正发送成功后，因为 Phase 9 草稿绑定来源 task，现有发送结果闭环会完成该 task；若 task note 已写「无回复后续分支」，再复用下节规则创建后续 open 待办。

### 3.10.1 WhatsApp 历史只读同步与 CRM 自动入库

WhatsApp 历史同步只处理 `direction=in/inbound` 的真实入站消息。Bridge 原始缓存是事实源，CRM `whatsapp_inbound` 是身份归属暂存层；只有号码与**唯一一个未排除、未合并的联系人**完全一致时，系统才自动创建 `channel=whatsapp / direction=in / event_type=客户回复` 的时间线事件。号码无匹配时保存为 `unmatched`，同一号码命中多个有效联系人时保存为 `ambiguous`，两种情况都不创建 event，必须在「WA消息」里人工确认。

重复同步按 `phone_e164 + message_key` 与 event `source_hash` 双重幂等。已经 `imported` 的消息即使联系人资料后来被修改、排除或暂时无法再匹配，也不会被降级成 `unmatched/ambiguous` 或重复建 event。人工确认身份时，如果目标联系人尚无 WhatsApp 号码，会把该号码写回联系人并写 `change_log`；联系人已有不同号码或号码已属于其他有效联系人时拒绝绑定。

唯一匹配的真实 WhatsApp 回复会把仍处于前序阶段的客户推进到「已回复」，但不会把「样品/报价中 / 暂停 / 无效联系人 / 不再开发」倒退。能可靠解析 WhatsApp 时间戳时，同时写标准化 `occurred_at_local / occurred_at_bj / tz` 并更新客户触达时间；无法可靠解析时保留原始本地时间文本，不用“当前时间”伪造历史发生时间。

此流程**不会创建 WhatsApp outbox、不会批准消息、不会排程、不会自动回复**。现有半自动跟进门禁会把这些 `客户回复` event 视为真实回复，因此 reply 之后的旧「无回复跟进」不会继续自动生成发送草稿。

### 3.10.2 客户真实回复后的“无回复跟进”失效处理

当 Email 或 WhatsApp 已唯一确认的真实客户回复写入 `客户回复` event 后，系统会检查同一客户的 open `follow_up`。只处理文本明确依赖“无回复/未回复/no reply/no response”的条件性待办，以及由系统“无回复后续分支”链式生成的待办；普通 action、资料准备、报价、样品等任务不会被一刀切关闭。

条件待办只有在回复有可靠的北京时间、且回复时间晚于该 task 的来源 event/创建时间时才自动改为 `done`，并写 `change_log`：`客户已真实回复，原无回复条件不再成立`。无法确认时间先后时保持 open，不用同步时间或当前时间猜测。

如果该条件待办已经有 Email `scheduled/sending`，或 WhatsApp `scheduled/sending/awaiting_confirmation` 的 durable 排程，系统**不会只关 CRM task 来制造“已经安全停止”的假象**。task 保持 open，并创建 warning 站内消息，提示先核对/取消真实排程。对尚未进入运行排程的待办，关闭 task 后现有 Email/WhatsApp 发送门禁都会拒绝继续从非 open task 派发。

工作台同时排除已经存在 active Email 或 WhatsApp outbox 的 task，避免“已经进入审批/排程链”的事项又重复出现在今日待办。WhatsApp 的新建、批准、排程和失败后重新排程也都会重新检查关联 task 必须仍为 `open`。

链式生成下一条“无回复后续分支”时也会再次检查 source send 之后是否已经存在带可靠北京时间的真实 `客户回复`。若已经回复，即使旧发送结果因为延迟回写、重放或人工补完成而再次进入 task completion，也不会重新生成一个已经失效的 no-reply follow-up；没有真实回复时仍按原 note 正常生成下一节点。

### 3.10.3 客户新回复必须形成显式待处理事项

唯一确认归属的真实 Email/WhatsApp 客户回复，除了写入时间线和关闭已失效的“无回复跟进”外，还会创建一个非发送型 `action` 待办，note 以 `【客户新回复待处理】` 开头。工作台将其单独放在「客户新回复 · 待处理」区域，并计入顶部“需处理”和红点；不会同时重复出现在逾期/今日/7天内/可以继续开展几个普通桶里。

同一客户在尚未处理第一条回复时继续连续发来多条消息，只保留一个 open 回复处理待办，并把它刷新到最新回复 event，避免一段对话生成多条重复待办。用户把该事项点“完成”后，如果以后又收到新的真实回复，会重新创建新的待处理事项。

该待办 `is_send=0`，只表示“阅读客户回复并决定下一步”，不授予任何发送权限。自动回复/假期回复不按真实人工回复生成此待办；unmatched/ambiguous WhatsApp 也必须先人工确认身份后才可能进入这一流程。

### 3.10.4 客户回复待处理事项的闭环完成

`【客户新回复待处理】` 不是永久红点。Email MCP 或 WhatsApp Scheduler 一旦确认同一客户发生了**晚于该回复 event 的真实 outbound**，系统会自动把对应 reply-review task 标记为 `done` 并写 `change_log`，表示该回复已经通过后续实际外发得到处理。跨渠道也允许闭环，例如客户 WhatsApp 回复后人工决定改用 Email 回复，只要外发事件时间可靠且晚于回复即可。

时间顺序仍然 fail-closed：缺少可靠北京时间，或 outbound 时间不晚于最新客户回复，都不会自动完成。若客户在一次外发之后又发来新的回复，新的 reply event 会重新生成/刷新一个 open 待处理事项。

对延迟同步的历史回复，创建 reply-review task 前会先检查 CRM 是否已经存在更晚的 outbound event；若已存在，视为这条旧回复已经处理，不再补建一个过期待办。这样重扫历史不会把已经完成的客户沟通重新堆回工作台。

服务启动时还会对 CRM 已存在的真实 `客户回复` event 做幂等补偿：每个客户只检查最新一条带可靠北京时间的回复。纯确认继续只留时间线；已经存在更晚 outbound 或更晚明确工作任务的回复视为已处理；其余才补建/刷新一个 `【客户新回复待处理】`。补偿过程只修复工作台生命周期，不创建 Email/WhatsApp outbox，也不授予发送权限。

### 3.10.5 明确的纯确认消息不制造待办噪音

真实客户消息仍全部进入时间线，但 reply-review task 只对需要人判断/处理的内容生成。系统仅对一个非常小的**精确短语白名单**抑制待办，例如 `OK / Thanks / Thank you / Noted / Received / Got it / No worries / 收到 / 好的 / 谢谢 / 明白` 等纯确认。`OK THANK U S` 也按纯确认处理。

这是 fail-safe 规则，不做模糊情绪或语义猜测：只要短消息中带有额外业务内容，例如 `Thanks, please send TDS`，就仍然生成「客户新回复 · 待处理」。纯确认只是不创建工作台待办，原始 inbound event、客户回复事实和审计记录都保留。

### 3.10.6 手工登记事件也使用同一回复闭环

用户在 CRM 手工登记 `direction=in + event_type=客户回复` 时，不再绕过自动同步规则：前序状态会按需要推进到「已回复」，失效的“无回复跟进”会按时间规则关闭；若本次登记没有同时创建明确的后续 action，则生成 `【客户新回复待处理】`。如果用户在登记回复时已经顺带创建了新的 action/follow_up/waiting，系统把该后续任务视为已经完成了回复分流，不再额外制造重复 reply-review task。

手工登记 `direction=out` 的真实外发同样可以关闭更早的 reply-review task，但必须有可靠的北京时间且晚于其关联的 inbound reply。这样人工 WhatsApp/电话后补录、Email MCP 自动发送和 WhatsApp Scheduler 自动发送最终使用一致的任务生命周期。

### 3.10.7 回复处理工作台

工作台「客户新回复 · 待处理」中的每条任务不再直接提供一个泛化“完成”按钮，而是进入专用处理弹窗。弹窗必须展示：本次客户原文、联系人/渠道/时间、最近 8 条往来、同客户其他 open 待办，以及 Email AI 分析/草稿状态（若适用）。这样处理人不需要在多个页面之间猜上下文。

允许的明确分支只有三类：
1）`无需回复 · 完成`：人工确认本条回复不需要继续外发，关闭 reply-review task 并写审计；
2）`创建下一步`：只能创建非发送型 `action / follow_up / waiting`，创建成功后关闭当前 reply-review task；这个动作不能借机创建预约发送任务；
3）`生成 Email 回复草稿`：仅当 reply event 能唯一回溯到 `email_inbound(kind=reply, match_status=applied)` 时提供，调用现有 AI 风控流程。生成结果仍是 `draft/awaiting_approval`，不会批准、排程或发送。WhatsApp 回复当前不在此工作台自动生成外发文本。

如果 Email 回复已经做过 AI 分析但当时没有创建草稿，后续在工作台点击“生成 Email 回复草稿”时可以复用**未过期、无风险**的既有分析创建待审批草稿，不需要重新调用模型；`needs_review` 或 input 已变化的分析不能用这个捷径。

### 3.10.8 WhatsApp 回复辅助与待审批草稿

WhatsApp 的 `【客户新回复待处理】` 现在也可以生成 AI 回复辅助，但辅助数据单独保存在 `whatsapp_reply_assist`，**生成建议本身绝不创建 outbox**。AI 上下文包含本次真实 inbound、最近往来、客户/联系人、现有业务状态和允许产品清单；提示词明确禁止编造价格、规格、认证、库存、交期、测试结果或未经验证的等效关系。

建议经过二次规则校验。建议文本包含价格声明、未经支持的产品/认证等高风险内容，客户处于暂停/排除/不再开发，联系人禁止发送，缺少已确认 WhatsApp，或本次 inbound 号码与联系人 WhatsApp 不一致时，状态为 `needs_review`，不能直接转为待审批草稿。安全建议状态为 `analyzed`，但仍只是可编辑文本。

只有用户在处理弹窗中明确编辑/确认建议、手工选择北京时间发送时间，并点击「创建 WA 待审批草稿」后，系统才创建 `whatsapp_outbox`。该 outbox 使用 `awaiting_approval` + `auto_send`；用户对当前版本完成 CRM 人工审批并显式调用插件排程后，插件默认自动发送，不再要求 WhatsApp 页面第二次人工确认。发送前仍必须重新核验目标号码、确认输入框为空；点击发送后的结果如果无法可靠确认，则进入 `awaiting_confirmation` 并禁止盲目自动重试。该 outbox 不关联 reply-review task 为发送 task，也不会因此自动完成 reply-review；只有后续真实 `sent` outbound 才按 3.10.4 自动闭环回复处理事项。

同一条 reply assist 最多关联一个仍处于活动状态的 WhatsApp outbox，重复点击不会复制待发消息。建议可以复用未过期的同一 input hash 分析；客户上下文改变后会重新分析。WhatsApp AI 建议与 Email AI 草稿共用 provider 边界，但发送门禁完全沿用原 WhatsApp 审批链。

处理弹窗会在生成/转草稿前显式展示 WhatsApp 身份核验结果：CRM 联系人、入站号码和 CRM 已确认号码。只有客户可发送、联系人未禁止发送、存在已确认 WhatsApp 且入站号码与 CRM 号码一致时，才显示“创建 WA 待审批草稿”。后端使用同一身份门禁再次校验，不能靠前端绕过。弹窗也显示 AI Provider 是否已配置；provider 关闭时生成按钮禁用，不会用 fake 文本冒充真实 AI 建议。正式启动脚本默认使用当前 ChatGPT/Codex 登录态启用 `EMAIL_AI_MODE=codex`。

### 3.10.9 新客户回复使旧回复草稿自动过期

Email/WhatsApp 回复辅助必须绑定具体 inbound reply event。若同一客户随后出现**时间可靠且更晚的真实客户回复**，旧 `email_reply_analysis` / `whatsapp_reply_assist` 立即改为 `stale`，避免继续使用已经过时的对话上下文。这个判断跨渠道生效：例如旧 Email 回复草稿之后客户又发 WhatsApp，旧 Email 草稿同样过期。

过期后的发送处理遵循 fail-closed：
- 尚未进入外部发送系统的 `draft / awaiting_approval / approved`（以及可安全本地终止的 failed/missed）直接取消并撤销批准；
- 已进入 Email MCP 定时队列的邮件，先调用 Email MCP 取消，只有 transport 明确确认 cancelled 后 CRM 才标记 cancelled；取消失败则保持原发送状态并设 `needs_attention=1` + 持久通知；
- 已进入 WhatsApp Scheduler 的任务先向 Bridge 请求取消。若尚未导入扩展，Bridge 可立即取消；若已经导入扩展，则进入 `cancel_requested`，扩展后台只允许取消仍为 pending 的本地任务并回写 `cancelled`；若已 running / awaiting_confirmation 或取消失败，Bridge 记 `cancel_failed`，CRM 保留原发送状态、标记 `needs_attention` 并产生警告，绝不假装取消成功；
- 已 sent 的历史外发不回滚。

新的真实回复同步完成后，如果产生了 WhatsApp `cancel_requested`，扩展会立刻再跑一次 Bridge 同步以尽快执行取消，不必等下一轮定时轮询。扩展未运行时，Bridge 的 `cancel_requested` 会保持待处理，且该任务不再出现在普通 pending 导入队列，防止被新导入后继续发送。

旧回复一旦发现已有更新客户回复，也禁止重新做 AI 分析；Email/WhatsApp 的批准、排程、重新排程和发送 preflight 都会检查对应分析是否已 `stale`。因此即使用户打开的是旧页面，也不能继续批准或发送旧上下文草稿。缺少可靠北京时间时不做自动过期判断，避免错误比较本地化时间。

### 3.10.10 旧回复上下文必须在审批页显式可见

集中审批页会把 `email_reply_analysis.status=stale` 和 `whatsapp_reply_assist.status=stale` 显示为「回复上下文已过期」并按人工处理状态突出展示。即使外部排程尚未确认取消，处理人也能直接看到：客户已经有更新回复，旧正文不能继续当成当前回复。系统消息页也覆盖旧草稿失效、自动取消失败等事件，不再只显示退信类提醒。

### 3.10.11 所有事件写入口统一使用回复生命周期

回复闭环不能只依赖 Email/WhatsApp worker。Agent 常用的 `/api/customers/{cid}/events/bulk`、创建客户时顺带写 event、以及 `PATCH /api/events/{eid}` 修正为真实 `客户回复`，现在都使用同一套规则：状态按需推进到「已回复」、关闭失效的“无回复”分支、创建/刷新 reply-review task、使更早 AI 回复草稿过期并执行安全取消。

批量历史数据允许乱序写入：如果一条较旧的回复在较新的真实回复之后才入库，系统不会把 `【客户新回复待处理】` 从最新 event 倒退回旧 event。缺少可靠北京时间时仍不做基于先后的自动关闭/过期判断。

服务启动时还会执行一次幂等的 reply-context reconcile：扫描仍为 `analyzed/needs_review` 的 Email/WhatsApp 回复辅助，以每个客户最新的可靠 `客户回复` 为锚点补做可能在停机、升级或旧版本期间漏掉的 stale 标记和安全取消。已经完成的记录重复启动不会再次产生副作用。

### 3.10.12 WhatsApp 排程取消也必须两段确认

集中审批页对 `scheduled` WhatsApp 提供「取消排程」。这个按钮不会直接把 CRM 改成 cancelled，而是先调用 Bridge：若任务尚未导入扩展，Bridge 可以立即明确 `cancelled`；若已经在扩展中，则先返回 `cancel_requested`，CRM 保持 `scheduled + needs_attention=1`，直到扩展真实把 pending 任务取消并由结果同步确认后才改为 cancelled。

扩展侧只允许自动取消仍为 `pending` 的任务。若任务已 running、awaiting_confirmation，或扩展任务已经无法确认存在，则回写 `cancel_failed`；CRM 保留原发送状态并生成持久 warning，防止把“取消请求已发出”误认为“真实发送任务已经停止”。取消最终确认后，会自动清掉 attention/error，并解决同一 outbox 关联的 stale/cancel-failed 系统消息。

Email 定时取消采用同样原则：只有 Email MCP 明确返回 `status=cancelled` 才把 CRM 标记 cancelled，同时撤销批准并清除批准 hash；任意非明确成功结果都保持原 scheduled 状态。

### 3.10.13 客户真实回复会停止失效的“无回复自动跟进”排程

`follow_up` 待办只要文本明确依赖“若无回复 / no reply”条件，客户随后出现**时间可靠且晚于该待办锚点**的真实回复时，系统不再只把待办标记完成，而会先检查关联的 Email / WhatsApp durable 排程。

- 尚未真正执行的 Email `scheduled` 会向 Email MCP 请求取消；只有 MCP 明确返回 `cancelled` 才撤销批准、把 outbox 改为 cancelled，然后关闭原无回复待办。
- WhatsApp `scheduled` 会向 Bridge 请求取消。Bridge 能立即确认时直接 cancelled；已经导入扩展时先进入 `cancel_requested`，原待办保持 open，直到扩展真实确认取消并由结果同步回 CRM 后才自动关闭。
- Email `sending`、WhatsApp `sending / awaiting_confirmation`、缺失 transport task id、取消失败或任何未确认状态都**不自动关闭待办**，而是 `needs_attention=1` + 持久警告，避免客户已经回复后旧跟进仍被误发。
- 取消最终确认后，相关 outbox 的批准会撤销，warning 自动解决，原“无回复” follow-up 才标记 done。

该规则跨渠道生效：例如 Email 的“无回复后续跟进”还在排程时，客户从 WhatsApp 发来真实回复，同样会使原条件失效并走安全取消。服务启动时还会幂等扫描历史 open 的条件 follow-up，补做升级/停机期间可能漏掉的取消与关闭；没有可靠北京时间时仍不做自动先后判断。

### 3.11 预约发送待办：note 里必须写「无回复后续分支」

给 `is_send=1` 的待办写 `note` 时，**末尾固定加一段**。点「完成」时服务会读它，
把下一个节点自动建成新的 open 待办 —— 否则客户会因为没有下一动作而从今日工作台消失。

```text
【无回复后续分支】
下一节点：2026-09-28 15:30 北京时间 = 客户当地 10:30 | 渠道 WhatsApp | 对象 Michele +39…
动作：轻推一次，只问一句是否需要先看某份文件
下一节点：2026-10-05 16:00 北京时间 = 客户当地 10:00 | 渠道 Email
动作：发价值资料（COA / 文件齐全性）
```

规则：

- 时间必须是**绝对北京时间** `YYYY-MM-DD HH:MM`；「3–5 工作日后」这类相对表述**不认**。
- 只读 `后续分支` / `触发条件` / `未回复分支` 关键词**之后**的时间，一次取**第一条**晚于锚点的；
  多列几个节点即可**链式**生成（本条待办完成时继续推下一个）。
- 锚点 = `sent_at` ?: `due_date` ?: 点击时刻（请求里带 `sent_at` 就用它）。
- **该客户已有 open 待办时不会重复创建**，保持「每家一个下一动作」。
- `create_event=false`（只完成、不记事件）时**不会**生成下一步。

---

## 四、示例

### 新建客户 + 首个联系人 + 首条互动（一次调用）

```bash
curl -s --noproxy '*' -X POST http://127.0.0.1:4180/api/customers \\
  -H 'Content-Type: application/json' -d '{
  "name": "ACME POLYMERS PVT LTD",
  "country": "India",
  "domain": "acmepolymers.in",
  "priority": "B",
  "customer_type": "母粒生产商",
  "status": "背调完成，待发送确认",
  "notes": "主产 PP 母粒，产品线含阻燃剂",
  "profile_md": "# ACME POLYMERS\\n\\n## 主体\\n- 印度孟买，PP/PE 母粒厂\\n",
  "contact": {"name": "R. Sharma", "role": "Purchase Manager",
              "email": "purchase@acmepolymers.in", "level": "A-", "is_primary": 1},
  "event": {"channel": "email", "direction": "out", "event_type": "首轮开发",
            "occurred_at_bj": "2026-09-13 09:00",
            "subject": "Halogen-free FR + UV for PP masterbatch",
            "related_products": ["MCA", "MPP", "UV-326"],
            "outcome": "等回复"}
}'
```

返回：

```json
{"ok": true, "created": true, "id": "CUS-0180", "contact_id": "CON-0283", "event_id": "EVT-0284"}
```

**幂等**：若同名/同域名已存在，`on_conflict=return`（默认）会返回
`{"created": false, "id": "<已有 id>"}` 且不做任何修改。要用本次数据覆盖已有客户，传
`"on_conflict": "update"`；希望重复时报错就传 `"error"`（返回 409）。

### 批量录入互动

```bash
curl -s --noproxy '*' -X POST http://127.0.0.1:4180/api/customers/CUS-0180/events/bulk \\
  -H 'Content-Type: application/json' -d '{
  "events": [
    {"channel":"email","direction":"out","event_type":"跟进","occurred_at_bj":"2026-09-16 09:00",
     "subject":"Follow-up: MCA 20MT offer","batch":"第九批","outcome":"未回"},
    {"channel":"email","direction":"in","event_type":"客户回复","occurred_at_bj":"2026-09-17 15:20",
     "intent":"询价","body":"Please quote CIF Nhava Sheva for 5MT."}
  ]}'
```

返回 `{"written":2,"duplicated":0,"failed":0,"event_ids":[...]}`。
重复提交同一批时 `duplicated` 会等于条数、`written=0`（靠
`channel+direction+时间+收件人+主题+正文` 的 hash 去重）。

### 写背调资料（追加，不覆盖）

```bash
curl -s --noproxy '*' -X PUT http://127.0.0.1:4180/api/customers/CUS-0180/profile \\
  -H 'Content-Type: application/json' -d '{
  "mode": "append",
  "heading": "2026-09-13 复核",
  "markdown": "- 官网已改版，采购联系人换成 R. Sharma\\n- 2025 年新增一条 PP 造粒线"
}'
```

---

## 五、字段取值参考

- **`status`**（11 个，顺序即漏斗）：
  待背调 → 背调中 → 背调完成，待发送确认 → 已发邮件 → 已发WhatsApp →
  已双渠道发送 → 已回复 → 样品/报价中 → 暂停 / 无效联系人 / 不再开发
- **`event_type`**：准备 / 首轮开发 / 跟进 / 客户回复 / 询价 / 报价 / 寄样 /
  资料发送 / 退信 / 转介 / 自动回复 / 状态变更 / 其他
- **`intent`**（**仅 `direction=in` 的 inbound 事件**）：询价 / 索样 / 要资料 /
  技术交流 / 转介 / 拒绝 / 自动回复 / 休假中 / 无关推销 / 其他
  —— 后三个属于「非有效回复」，不计入有效回复数
- **`direction`**：`out` = 我方发出，`in` = 客户来
- **`channel`**：email / whatsapp / phone / linkedin / wechat / other
- **时间**：统一用北京时间 `occurred_at_bj`，格式 `YYYY-MM-DD HH:MM`。
  知道客户当地时间时另填 `occurred_at_local`。
- **`priority`**：A / A- / B / B+ / C / C+ / D（自由文本，不强制）
- **`score`**：整数，0–100

---

## 六、发送时间的 SOP 规则（写话术时用）

`GET /api/customers/{cid}/sendplan` 会返回：

- `email_local` / `email_bj`：若当前尚未到客户当地 09:00，则取当日 09:00；若已在客户当地允许工作窗口内，则给审批/派发预留至少 15 分钟并取**当天最早安全时间**；超过当地 16:00 才顺延下一工作日 09:00。
- `wa_local` / `wa_bj`：客户当地工作日 **10:30** 起，且不早于邮件后 90 分钟。
- 自动避开周末，自动处理夏令时；未识别时区时会给出 `note` 说明。
- 关联真实业务待办创建 Email 草稿时，若调用方没有显式指定 `send_at_beijing`，CRM 会自动写入上述推荐时间。这样审批后默认进入“定时发送”而不是在客户非工作时间误显示“立即发送”；任何真实排程/发送仍需第二次人工确认。

跟进节奏（SOP §9）：第 0 天首轮 → 第 3-5 天确认采购范围 → 第 7-10 天只跟进 3 个产品
→ 第 14-21 天给匹配表/TDS → 第 30 天安静收尾。
`GET /api/customers/{cid}` 返回的 `cadence` 字段已算好当前该做什么。

---

## 七、注意事项

- **本服务没有登录鉴权。** 只在本机或可信网络内调用。
- **写接口是原子的**：单个请求要么全成、要么全回滚。
- **每个写操作都会留审计**，`GET /api/customers/{cid}/changes` 可回看。
- **中文检索**：`/api/search` 已在入库与查询两端逐字切分，直接搜中文即可，
  不需要分词空格。
- 拿不准就**先 `GET` 一遍**，或返回 `on_conflict=error` 让系统拦住你。
"""


def routes_table(rows) -> str:
    """把实际注册的路由拼成 markdown 表格，保证文档不过期。"""
    out = ["\n---\n\n## 附：本服务当前实际注册的全部接口\n",
           "（由运行中的服务实时生成，不会与实现漂移）\n",
           "| 方法 | 路径 |", "| --- | --- |"]
    for m, p in sorted(set(rows), key=lambda x: (x[1], x[0])):
        out.append(f"| `{m}` | `{p}` |")
    out.append("")
    return "\n".join(out)
