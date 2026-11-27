# customer-crm · 客户跟进系统

> **2026-10-19 已执行用户确认的 CRM 原界面复用方案：** 原 CRM 4180 及顶部完整菜单现为青岛澜晶化学唯一活跃业务工作台，使用独立的 lanjing_crm.db。原洛可 285 家客户和完整开发资料永久冻结，保留为只读知识库。澜晶客户需要用自己的 Email/WA/LinkedIn 做首次开发，但可利用历史偏好。原 /lanjing 简化页面已退役并重定向回原工作台。
>
> **目前仍为安全筹备模式：** 全部原 UI 与手动业务模块保留；SMTP/WhatsApp 真实发送、自动获客 Worker 未激活，等待新公司独立通道验收。权威运行说明：docs/LANJING_ORIGINAL_CRM_REUSE_20261019.md。原分期设计保留在 docs/LANJING_CRM_LEGACY_KNOWLEDGE_MIGRATION_IMPLEMENTATION_20261019.md。

本地优先的客户统一库与互动时间线，现用于青岛澜晶化学（Qingdao Lanjing Chemical）客户开发；洛可旧进度永久归档。
设计见 `../docs/客户跟进系统-设计文档-V1.md`，升级点见 `../docs/客户跟进系统-升级优化点-V1.md`。

### 澜晶新客户怎样添加（人工 / 浏览器扩展 / 外部 Agent）

**统一操作说明：[澜晶 CRM 客户新增与外部 Agent 接入使用说明](docs/lanjing-customer-intake-guide.md)**。
文档覆盖人工快速建档、只输官网暂存、Chrome / Edge 一键加入、外部 Agent Token 和专用 API、
人工审核、重复客户及员工归属、错误处理与安全限制。建议先读本说明再提供权限。

## 一键启动

```bash
double-click 启动客户跟进系统.command        # 默认 http://127.0.0.1:4180
CRM_PORT=4181 ./启动客户跟进系统.command      # 换端口
CRM_NO_OPEN=1 ./启动客户跟进系统.command      # 不自动打开浏览器（脚本化 / 自检时用）
```

**每次启动会先杀掉上一次的服务，再起新的**，所以重复双击不会遇到「端口已被占用」：

```
→ 上一次的服务还在跑（PID：3896），先停掉…
  ✅ 旧进程已停止
──────────────────────────────────────────────
 客户跟进系统 · Qingdao Luoke Chemical
```

停止旧服务时先发 `SIGTERM` 等最多 5 秒优雅退出，超时才 `SIGKILL`，尽量不打断正在进行的请求。
开发模式的 Uvicorn `--reload` 也设置了 5 秒 graceful-shutdown 上限（可用 `CRM_GRACEFUL_SHUTDOWN_TIMEOUT` 覆盖），避免手机/Tailscale 等长连接让热重载无限卡在旧 worker；达到上限只结束旧 worker，不改变 CRM 的邮件/WhatsApp 人工审批与发送门禁。

判「是不是本系统自己的进程」用三级判据，**不是自己的进程绝不杀**：

1. 进程工作目录 == 本项目目录（启动脚本一定会 `cd` 到脚本所在目录）
2. 进程加载了本项目 `.venv/` 里的模块
3. 命令行里带 `uvicorn server.app:app`（`ps` 可用时的兜底）

前两级只依赖 `lsof`，在 `ps` 被限制的环境里也能工作。三条都不满足时脚本只打印占用者信息并中止：

```
❌ 端口 4180 被「非本系统」的进程占用，已中止启动（不误杀）：
     占用者 PID 17843  程序 …/MacOS/Python  工作目录 /private/tmp

   确认可以占用就换端口：CRM_PORT=4181 ./启动客户跟进系统.command
```

**手机 / 局域网访问默认开启**（服务监听 `0.0.0.0`）。启动时脚本会把所有可访问地址打出来：

```
 本机访问： http://127.0.0.1:4180
 手机访问： http://192.168.31.117:4180   （en0 · 需与手机同一 Wi-Fi）
 手机访问： http://192.168.31.176:4180   （en7 · 需与手机同一 Wi-Fi）
```

桌面端右上角也会显示一个绿色 `手机访问 http://…` 胶囊，点一下即复制，不用去敲 `ifconfig`。

只监听本机（在不受信任的 Wi-Fi 上建议这样）：

```bash
CRM_HOST=127.0.0.1 ./启动客户跟进系统.command
```

⚠️ 本服务**没有登录鉴权**，`0.0.0.0` 模式下同网络内任何设备都能看到全部客户资料。
在咖啡厅 / 酒店等不可信网络请改回 `127.0.0.1`。

### 公网 HTTPS 认证入口（无需 Tailscale）

**正式登录入口：https://crm.lanjingchemical.com/**（不带端口，不需添加 `/_auth/login`）。
Cloudflare 对外提供 HTTPS/443；CRM 自己的受保护入口由 Mac `127.0.0.1:4181` 统一认证网关承担，再进入唯一的 `127.0.0.1:4180` 正式业务系统。
曾经使用的 VPS `:8443` 地址是历史过渡配置，不是正式用户入口；参见
`docs/crm-public-vps-reverse-tunnel.md` 了解历史隧道方案。

- 不带 Cookie 打开 `/`：HTTP 303 → `/_auth/login?next=%2F`，出现登录页面。
- Alex 或 Iris 从同一个地址登录：POST `/_auth/login`，设置 HttpOnly + Secure + SameSite=Lax 会话 Cookie，再 HTTP 303 返回原先访问的站内页面。之后直接访问 `/` 会进入原版 CRM；已登录访问登录页也会回到首页。
- 退出后 Cookie 被清除；再次直接打开 `/` 要求重新登录。未登录 API 只能返回 HTTP 401，不能绕过认证访问业务内容。
- 两位员工的账号分别为 `alexli` 和 `iris@lanjingchemical.com`，账号会话和业务邮箱权限独立。
- 密码只从 macOS Keychain 读取，不写入前端或存储在 CRM 代码中。
- 认证网关 LaunchAgent：`com.luoke.customercrm.authgateway`
- 公网转发必须接入受保护的 `4181` 网关，绝不能将未认证的业务端口 `4180` 直接暴露。
- 网关未认证的网页请求跳转登录页，未认证的 API 返回 `401`
- Email MCP 继续只监听 `127.0.0.1:4191`，禁止暴露到公网
- 修改密码：运行 `scripts/set_crm_gateway_password.sh`，脚本会更新 Keychain 并重启认证网关

认证网关与 CRM 分离，因此 CRM 的 Email/WhatsApp/Agent worker 仍直接运行在原服务内，
公网认证变更不会改变现有发送门禁和后台任务。现有 Tailscale 配置暂不删除，避免影响其它依赖；CRM 的新公网路线不依赖 Tailscale。

### ⚠️ 首次手机连不上：macOS 应用防火墙

**症状**：手机浏览器一直转圈；在 Mac 上 `curl http://192.168.x.x:4180` 表现为
**TCP 连得上、但一个字节都不返回**（`Connection established` 然后 timeout）。

**原因**：macOS 应用防火墙对**未授权进程**会先放行 TCP 握手、再丢弃数据。
本系统用的是独立安装的 Python（不在系统自带白名单里），所以被挡了。
用系统自带的 `/usr/bin/python3` 起同样的服务则正常——这是最快的判别方法：

```bash
# 对照实验：白名单里的 python 通、venv 的 python 不通 → 就是防火墙
/usr/bin/python3 -m http.server 4312 --bind 0.0.0.0 &
curl -s --noproxy '*' --max-time 4 -o /dev/null -w '%{http_code}\n' http://192.168.31.117:4312/
```

**修复**（只需一次，需要开机密码）：

```bash
double-click 修复手机访问.command
# 等价于：
sudo /usr/libexec/ApplicationFirewall/socketfilterfw --add \
  /Users/liyuekun/.workbuddy/binaries/python/versions/3.13.12/bin/python3.13
sudo /usr/libexec/ApplicationFirewall/socketfilterfw --unblockapp \
  /Users/liyuekun/.workbuddy/binaries/python/versions/3.13.12/bin/python3.13
```

启动脚本会自己检测这一点：起服务 5 秒后探一次局域网地址，不通就直接把上面两条命令打出来。

首次启动若发现无数据库，会自动执行一次导入；启动时还会自动补列（幂等迁移）。

## 界面（5 个视图）

| 视图 | 用途 |
| --- | --- |
| **客户** | 客户列表（筛选/排序）+ 详情：节奏条、推荐发送时间、联系人（主/备/核验）、待办、报价历史、时间线、变更历史；详情头有 **↻ 刷新**（CRM 侧维护数据后点一下重拉最新，保留滚动位置，不整页刷新）；长消息（邮件/WhatsApp 原文、待办备注）首页只显示约 160 字预览 + **查看详细** 按钮，点开弹框看全文、复制原文（不再把长正文整段平铺）；待办可标 **预约发送**（到点发出后点「完成并记录」→ 确认实际发送时间 → 自动在时间线记一条 *我方发出* 事件并推进跟进节奏） |
| **今日** | 工作台 7 桶：逾期待办 / 今日到期 / 7 天内 / 无日期 / 该跟进 / 停摆≥30 天 / 线索备注；其中前三个时间敏感桶只统计带真实时分的排期，旧 XLSX 导入的 `00:00` 日期占位任务保留在库中但不展示、不计数。可一键「生成每日汇总」。另有一块 **「现在可发 WhatsApp」**：只列**到点该跟进 + 客户当地在工作时间（周一–五 09:00–17:00）+ 已过当地 10:30 + 当地今天未触达**的客户，带当地时间与号码一键复制，可用开关放宽时间过滤 |

顶部的“需处理”按客户去重，只合计真实逾期、今日到期和已到跟进节奏节点的客户；未来排期、无日期记录、线索备注和旧导入占位任务不计入。

“确认已发送并完成”弹窗会优先从待办 note 的 `【拟主题】`、`【完整邮件正文】` 提取实际邮件内容，避免把内部待办标题和整段操作备注误记为客户邮件。若 note 未包含可解析的绝对 `下一节点` 且未标注 `【无需后续】`，弹窗和完成结果都会明确警告，防止发送后静默丢失后续计划。
| **看板** | 按 11 个受控状态分列，列内显示客户与「该跟进」标记（琥珀左边线） |
| **检索** | FTS5 全文检索事件主题/正文/客户名，**支持中文**（按字切分索引），命中片段高亮 |
| **工具** | 资料台账 / 报价台账 / 字段补全 / 重复合并 / 产品库 / 导入审计 / 备份 |

## 结构

```
customer-crm/
  server/
    app.py                  FastAPI 入口；挂载 router_views + router_write + router_email
    db.py                   连接 / 初始化 / IdGen（已修「连续取号撞主键」）
    schema.sql              业务表（含 email_outbox）+ change_log + events_fts(FTS5)
    taxonomy.py             受控词表单一真相源：状态11 / 事件类型13 / 意图10 / 核验结果6
    services.py             变更审计、跟进节奏(SOP §9)、时区与推荐发送时间(SOP §8.2)
    queries.py              读模型：客户卡富化 / 看板 / 工作台 / 缺口 / 重复对 / 资料台账
    search.py               中文全文检索（入库与查询两端逐字切分）
    emailcheck.py           邮箱核验：语法 → 占位域 → 公共域 → MX
    backup.py               VACUUM INTO 一致性备份 + 轮转（可独立于服务运行）
    router_views.py         只读接口
    router_write.py         写接口（核验/主备/报价/附件/合并/批量字段/备份）
    router_email.py         CRM Email Outbox（草稿/审批 + Email MCP 派发/结果同步）
    email_outbox_service.py 邮件 hash/approval + 发送前业务风控/附件解析
    email_mcp_client.py      CRM → 本机 Email HTTP bridge 客户端（测试支持 fake）
    email_result_service.py  sent/failed/归档失败 → Outbox/Event/Task/客户状态闭环
    email_result_sync.py     定时轮询 Email MCP durable job 结果（默认 15 秒）
    task_completion_service.py 手工完成与自动邮件结果共用的 task/event/next-task 逻辑
    migrate.py              幂等补列（先 ALTER 后建索引，顺序不能反）
    import_products.py      PRODUCT LIST PDF → products 表（含别名展开）
    normalize_status.py     UP-01 状态归一 + 事实优先推进
    normalize_events.py     UP-11/12/16 类型/批次/意图/退信归一
    classify_tasks.py       UP-03 待办 vs 线索备注分类
    close_done_tasks.py     UP-03 待办闭环（宁可留下人工判断，也不兜底误关）
    backfill_touch.py       UP-04 回填 first/last_touch_at 与 tz
    diagnose.py             只读数据缺口体检
    data/luoke_crm.db       SQLite 单文件（唯一真实源）
    data/backups/           VACUUM INTO 快照
  web/                      前端（无构建步骤）：index.html / app.js / styles.css / favicon.svg
  scripts/
    api_check.py            接口回归检查（243+ 项断言，用临时库副本 + fake Email MCP/AI，不动真实数据/邮箱）
    ui_check.js             前端响应式/交互回归检查（手机 + 桌面视口；除一处自建自删的预约发送用例外只读）
```

## 自动邮件步骤 3-9：Email MCP + 收件同步 + AI 回复分析 + 半自动跟进

真实发送前需额外启动邮件服务的本机 HTTP bridge：

```bash
cd /Users/liyuekun/chem_research/luoke-email-mcp
.venv/bin/uvicorn http_bridge:app --host 127.0.0.1 --port 4191
```

CRM 默认通过 `EMAIL_MCP_HTTP_URL=http://127.0.0.1:4191` 调用。自动化测试只有同时设置
`EMAIL_MCP_MODE=fake EMAIL_MCP_ALLOW_FAKE=1` 才会启用假发送器；缺少第二道开关会直接拒绝，避免生产环境误把 fake 当真发送。Bridge 必须保持 loopback 监听，不对局域网/公网暴露。

发送路径为：`email_outbox approved → CRM 发送前复核 → HTTP bridge → Email MCP core → 结果回写 CRM`。

网页顶部新增 **「待审批」** 集中页面，对应 `GET /api/email-approvals`。它统一汇总 `draft / awaiting_approval / approved` 的发送前邮件，并显示客户、联系人、To/CC、主题、正文、附件、来源待办、AI/半自动跟进来源、风险提示、content_hash 和批准状态。待审核邮件可以在此直接编辑和「批准此版本」；批准后仍留在同页的「已批准，等待第二次发送确认」区，再由用户明确选择「立即发送」或「定时发送」。集中页复用原 `PATCH /email-outbox/{id}`、`approve`、`send-now`、`schedule`、`revoke-approval` 和 `DELETE` 接口，因此不会绕过 content_hash 或发送前动态风控。
立即发送拿到明确结果后会在同一请求里写入 `sent / sent_archive_failed / failed`、实际发送时间、
SMTP Message-ID、SMTP/归档状态；真实已发送会自动创建 outbound event、完成关联 task、推进客户状态，
并复用既有待办逻辑生成下一步跟进。定时发送先保存 `email_mcp_msgid` 进入 `scheduled`，后台默认每 15 秒
从 Email MCP durable queue 拉取结果；也可手工点「同步发送结果」。`sent_archive_failed` 业务上仍算已发送，
只标记 `needs_attention=1` 处理 Sent 归档，**绝不能重发 SMTP**。

第 5 步以 **`email_outbox.id` 直接作为 `external_id`**，不再额外维护第二套 CRM 标识。Email MCP 的 durable outbox 对 `external_id` 建唯一索引；立即发送和定时发送都先按该键原子领取。相同 `external_id` + 相同请求重复提交只返回原记录，不会再次调用 SMTP/重复排程；相同 `external_id` 若携带不同发送内容则返回幂等冲突。

HTTP 调用超时也不再等同于发送失败：CRM 会立即并在后台继续调用 `GET /email/jobs/{external_id}` 查询持久记录。若邮件服务其实已经接受/发送，CRM 直接恢复真实 `scheduled / sending / sent / sent_archive_failed / failed` 状态；若暂时查不到则保持 `sending` 锁定，**只查询、不重发**。

第 6 步新增永久退信同步：Email MCP 通过稳定 IMAP UID 读取 INBOX，只把符合 `message/delivery-status` 且明确为永久失败（典型 `5.x.x`、550 user unknown 等）的 DSN 结构化返回给 CRM。普通客户回复在这一步只推进 IMAP UID 游标，**正文/主题不会通过退信接口进入 CRM**。

CRM 优先用 `Original-Message-ID + 失败 recipient` 关联原 `email_outbox`；没有 Message-ID 时仅允许唯一的 `recipient + 原主题` 匹配。确认后只把**实际失败的那个邮箱地址**标记为 `退信 / do-not-send`，写一条 `退信` 事件，并在 Outbox 记录 `partial_bounce / bounced`。同一封邮件其他 To/CC 不会因为一个地址退信而被误判失败。IMAP 游标和 `(folder, UIDVALIDITY, uid, recipient)` 唯一键保证重复扫描不会重复记事件。

退信后台 worker 现在默认开启（`EMAIL_BOUNCE_SYNC_ENABLED=1`），按默认 60 秒周期自动扫描；只有维护/测试时才显式设为 `0`。网易企业邮这类把 `message-delivery-status` 作为附件返回的格式也会解析；若邮件来自 postmaster/mailer-daemon 且主题明显是退信、但结构无法安全解析，游标会停在该 UID 并生成 CRM 站内告警，而不是静默跳过。确认永久退信后同时写 CRM 退信记录/事件与站内信；未匹配、歧义或同步/解析失败也会生成持久告警。

第 7 步新增普通客户回复同步：Email MCP 通过 `/imap/replies` 只读扫描 INBOX，解析 `Message-ID / In-Reply-To / References / From / To / Cc / Subject / 正文 / 附件元数据`。附件只保留文件名、类型、大小和 Content-ID，不把附件二进制写进 CRM。DSN 会明确标记为 bounce 交给第 6 步；明显 bulk/list/no-reply 系统邮件被忽略；自动回复会入库留痕，但不算有效客户回复。

CRM 的关联顺序为 **In-Reply-To → References → 唯一精确发件邮箱 → 唯一 recipient+subject 回退**。不按邮箱域名、签名或公司名猜客户；出现冲突或多条候选时保留为 `ambiguous/unmatched`，不自动挂错客户。真实客户回复会创建 inbound `客户回复` event、保存 RFC Message-ID 并把仍处于前序阶段的客户推进到「已回复」；自动回复写 `自动回复` event，但不推进状态。同步不会生成回复草稿、不做 AI 意图分析、不会自动回复或发送跟进。

普通回复通过 `email_inbound` 保存 transport 元数据，并同时用 `(folder, UIDVALIDITY, uid)` 与 RFC Message-ID 去重。后台 worker 已实现但默认 `EMAIL_REPLY_SYNC_ENABLED=0`；可在「工具 → 回复同步」人工扫描，真实邮箱格式验证后再启用后台自动同步。

第 8 步新增 AI 回复分析。AI 只消费 `kind=reply + match_status=applied` 的真实、唯一匹配客户回复；自动回复、退信、未匹配和歧义来件都不会自动进入分析。分析结果单独写入 `email_reply_analysis`，包括摘要、建议意图、清单内产品、清单外/未确认产品、客户请求动作（quote/TDS/SDS/COA/sample/technical 等）、问题、建议下一步、建议回复与风险标记。**AI 建议不会直接覆盖 `events.intent` 等客户事实字段。**

当前没有把 CRM 硬绑到某个云模型 SDK，而是增加了 provider 边界：生产默认 `EMAIL_AI_MODE=disabled`；测试可显式开启 `EMAIL_AI_MODE=fake EMAIL_AI_ALLOW_FAKE=1`；真实模型通过 `EMAIL_AI_MODE=http + EMAIL_AI_HTTP_URL=<私有/本机分析服务>` 接入。HTTP provider 必须返回结构化 JSON，CRM 再执行二次风控。后台自动分析默认 `EMAIL_AI_SYNC_ENABLED=0`，也可在「工具 → AI回复分析」人工分析单封或待处理队列。

安全的 AI 建议回复会自动生成普通 `email_outbox` 记录，但状态固定为 `awaiting_approval`，没有计划发送时间，不会批准、排程或发送。产品只允许 CRM `products` 当前库及用户确认例外 UV-1/THOP/HALS-783/AO-1520；清单外产品、模型生成明确价格、未经证实的直接替代/认证承诺等会进入 `needs_review`，并**不自动生成邮件草稿**。报价请求只识别为下一步动作，价格仍必须走现有有效报价源。

第 9 步新增半自动客户跟进。系统只处理**已经到期、仍为 open、明确为 Email 渠道、`is_send=1`** 的 `action/follow_up` 待办，并在调用 AI 前先做业务门禁：客户已回复、已排除/合并/暂停/无效联系人/不再开发、联系人不可发送、同客户已有 `draft/awaiting_approval/approved/scheduled/sending` 邮件、到期时间不明确、渠道歧义或严重逾期（默认超过 45 天）时，都会写入 `email_followup_generation` 的 `blocked` 审计状态而不生成邮件。

通过门禁后，AI 读取客户资料、联系人、来源待办、最近历史、最后一封 outbound 邮件及**产品代码**，并只使用 CRM 产品库 + UV-1/THOP/HALS-783/AO-1520 例外。报价历史只用于识别曾涉及的产品，不把历史价格作为模型可自由生成内容。清单外产品、明确价格、未经核验的替代/认证承诺、缺少 China 供应来源表达等进入 `needs_review`，不自动建草稿。

安全结果只会创建与来源 task 绑定的 `email_outbox.awaiting_approval`，不设置计划发送时间。`email_followup_generation.task_id` 唯一，重复运行同一待办不会重复建草稿。即使草稿之后已经人工批准，真正 `send-now/schedule` 前仍会重新检查“客户是否在 task anchor 之后回复”等 Phase 9 条件；条件变化会直接阻止派发。后台生成默认 `EMAIL_FOLLOWUP_SYNC_ENABLED=0`，人工可在「工具 → 半自动跟进」单条或批量生成。**生成草稿后仍保留两次人工动作：先批准当前 content_hash，再单独确认立即发送或定时发送；系统不会自动批准、自动排程、自动发送，也不会自动发送 WhatsApp。**

## 受控词表（不要在前端硬编码）

前端启动时拉 `GET /api/taxonomy`，状态、事件类型、意图、核验结果全部来自后端
`server/taxonomy.py`。要改词表只改这一个文件。

- **状态 11 个**（SOP §10，顺序即漏斗）：待背调 → 背调中 → 背调完成，待发送确认 →
  已发邮件 → 已发WhatsApp → 已双渠道发送 → 已回复 → 样品/报价中 → 暂停 / 无效联系人 / 不再开发
- **阶段**：准备 / 待发送 / 待回复 / 跟进中 / 已停止
- **事件类型 13 个**：准备、首轮开发、跟进、客户回复、询价、报价、寄样、资料发送、
  退信、转介、自动回复、状态变更、其他
- **客户意图 10 个**（仅 inbound）：询价、索样、要资料、技术交流、转介、拒绝、
  自动回复、休假中、无关推销、其他；后三者算「非有效回复」，不计入有效回复数
- **核验结果 6 个**：待核验、通过、无MX、语法非法、退信、封禁

## 记录后续事件

在客户详情右上角点 **＋ 记录互动**：

| 场景 | 渠道 | 方向 | 事件类型 |
| --- | --- | --- | --- |
| 我发出了报价邮件 | 邮件 | 我方发出 | 报价 |
| 对方回复了报价邮件 | 邮件 | 客户回复 | 客户回复（+ 意图） |
| 发了 TDS/SDS/COA | 邮件 | 我方发出 | 资料发送 |
| WhatsApp 沟通 | WhatsApp | 我方发出 / 客户回复 | 跟进 / 客户回复 |
| 退信 | 邮件 | 我方发出 | 退信 |
| 寄样 | 其他 | 我方发出 | 寄样 |

- **时间双记**：填「时间（北京）」；如知道客户当地时间可另填。
- **自动状态**：勾选后按 渠道+方向+类型 给出建议状态；报价/寄样→样品/报价中、
  客户回复→已回复、发出邮件→已发邮件。可手动改。
- **牌号风控**：填完「关联产品」会自动查 `/api/products/check`，清单外的牌号**立刻标红**
  （如 CEPPA / TBC / Sb2O3），这是 SOP「只能推荐洛可清单内产品」的硬约束。
- **批次 / 意图**：批次填「第九批」这类；意图下拉仅在我方=客户回复时可用。
- **顺带建待办**：勾选后填动作与到期日。
- **幂等**：同一 渠道+方向+时间+收件人+主题+正文 不会重复写入（409）。

### 时间线显示规则

- **长正文默认折叠**：正文超过 **240 字** 或 **4 行** 时只显示前 4 行（底部渐隐），
  给出 `展开全文 ▾ · N 字`；点按钮或点正文任意位置展开，展开后变 `收起 ▴`。
  **正文全文始终完整写入 DOM，不做字符截断**——折叠只是视觉上的 `max-height`。
- **结果行**：显示 `outcome`；若为空且 `summary` 与 `body` 不同则显示 `summary`（避免重复）。
- **产品 / 附件**：库里是 JSON 字符串，前端统一解析为标签块，不出现原始 JSON。

## 移动端

`≤820px` 启用**主从切换**：默认只显示客户列表；点开某家后列表隐藏、详情独占整宽，
详情顶部有 `← 返回客户列表`，详情头滚动时吸顶。桌面端保持双栏。

- 看板在手机上列宽 78vw，**横向滚动**而不是压扁列。
- 表单控件字号 16px，避免 iOS 聚焦时放大页面。
- 列表滚动位置在重渲染时保留。
- ⚠️ `.taskline .who` **不能加 `white-space:nowrap`**：长客户名会把同一行的动作说明
  挤成宽约 1 个字的竖排并横向溢出卡片（已在 `ui_check.js` 里加了桌面视口的回归断言）。

## 给 AI Agent 用（不用开网页也能维护数据）

> **注意：下面保留的是历史 CRM 内部维护命令与通用写接口说明，不适合作为外部 Agent 公网建客授权。**
> 外部 Agent 提交澜晶潜在客户只能使用受控
> `POST /api/v1/integrations/customers` 和员工签发的独立 Token。
> 参见 [澜晶客户新增与 Agent 接入指南](docs/lanjing-customer-intake-guide.md)，
> 并遵守根目录 `AGENTS.md` 对工程 Agent 的禁止真实客户开发规定。

系统对 Agent 完全开放：**用户丢一张邮件截图或一段描述，Agent 就能把记录写进台账。**

```bash
# 任何 agent 都能加载的用户级 skill（含 CLI，不依赖本项目的 .venv）
~/.workbuddy/skills/luoke-crm-maintain/SKILL.md
~/.workbuddy/skills/luoke-crm-maintain/scripts/crm.py
```

常用命令：

```bash
CRM=~/.workbuddy/skills/luoke-crm-maintain/scripts/crm.py
python3 $CRM status                       # 服务活着吗 + 今日待办
python3 $CRM guide                        # 完整接口说明书（附实时路由表）
python3 $CRM find "WAPS"                  # 找客户
python3 $CRM show CUS-0112                # 一次拿全上下文
python3 $CRM add-event CUS-0112 --direction in --type 客户回复 \
    --intent 询价 --at "2026-09-13 15:20" --subject "..." --set-status 已回复
python3 $CRM quote CUS-0112 --code MCA --price 2.35 --currency USD --incoterm CIF
python3 $CRM profile CUS-0112 --append-file /tmp/dossier.md --heading "2026-09-13 复核"
python3 $CRM check-products AO-1010,CEPPA # 牌号合规（标 ✗ 的不得对外承诺）

# ---- 写跟进邮件 / WhatsApp 话术 ----
python3 $CRM brief CUS-0112               # 拉齐：进度节奏/发给谁/已报价/牌号风控/
                                          # 推荐发送时间/背调资料
python3 $CRM products --category 阻燃剂    # 从洛可目录（74 牌号 7 大类）挑 3-5 个
python3 $CRM draft CUS-0112 --subject "..." --file /tmp/mail.txt
                                          # 草稿存为待办，自动算 SOP 推荐发送日
```

`crm brief` 会主动把写话术前必须处理的坑摆出来：⛔ 已禁发的联系人、没设主收件人、
客户提过但洛可不供的牌号、时间线有报价但台账空的交叉校验、`【已报价】`别前后矛盾。
发送时间按 SOP 算：邮件取客户当地工作日 09:00，WhatsApp 取 10:30 且不早于邮件 +90min，
自动避开周末与夏令时。

CLI 的价值：**硬关代理**（本机代理会劫走 127.0.0.1 的请求）、**本地先校验受控词表**
（写错立刻列出可选值，不用等服务端 400）、**只用标准库**（任何 python3 都能跑）。

服务端还有一个给 Agent 读的总入口 `GET /api/guide`（`?fmt=json` 出结构化版本），
里面的接口清单是**从实际注册的路由实时生成的**，不会和实现漂移。

写接口一览（全部会进 `change_log` 审计）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/customers` | 新建客户，**幂等去重**；可顺带建首个联系人和首条事件 |
| GET | `/api/customers/{cid}/full` | 一次拿全：客户+背调资料+联系人+事件+待办+报价+邮件草稿+变更 |
| PUT | `/api/customers/{cid}/profile` | 背调资料 markdown（`mode=replace\|append`） |
| POST | `/api/customers/{cid}/events/bulk` | 批量录互动，返回 `written/duplicated/failed` |
| POST | `/api/customers/{cid}/email-outbox` | 创建待批准邮件并计算 `content_hash`（不发送） |
| PATCH | `/api/email-outbox/{id}` | 编辑邮件；发送关键字段变化会自动使批准失效 |
| POST | `/api/email-outbox/{id}/approve` | 用 `expected_content_hash` 批准当前精确版本 |
| POST | `/api/email-outbox/{id}/revoke-approval` | 人工撤销批准 |
| GET | `/api/email-mcp/health` | 检查 CRM 可否访问 Email MCP bridge |
| POST | `/api/email-outbox/{id}/send-now` | 二次确认后把批准版本交给 Email MCP 立即发送 |
| POST | `/api/email-outbox/{id}/schedule` | 二次确认后创建 Email MCP 定时任务并保存 msgid |
| POST | `/api/email-outbox/{id}/cancel-schedule` | 取消已创建的 Email MCP 定时任务 |
| DELETE | `/api/email-outbox/{id}` | 删除尚未进入发送流程的邮件 |
| DELETE | `/api/customers/{cid}?confirm=<客户名>` | 删客户（**必须显式确认**，不可逆） |

## 回归检查（改完必跑）

```bash
cd chem_research/customer-crm

# 1) 后端接口（243+ 项，临时库 + fake Email MCP/AI，不碰真实数据/真实邮箱）
./.venv/bin/python scripts/api_check.py

# 2) 前端（服务需已在 4180 运行；多项响应式/交互断言 + 截图）
./.venv/bin/python -m uvicorn server.app:app --host 127.0.0.1 --port 4180 &
NODE_PATH=/Users/liyuekun/chem_research/node_modules \
  /Users/liyuekun/.workbuddy/binaries/node/versions/22.22.2-3/bin/node \
  scripts/ui_check.js
```

> `playwright-core` 实体在 `chem_research/node_modules`（软链到 codex-runtimes）。
> 脚本位于 `chem_research/` 下时 node 会自动向上解析，`NODE_PATH` 只是保险写法；
> 若脚本放在 `/tmp` 等目录外，Node 不会回溯到项目 `node_modules`，此时必须显式给
> `NODE_PATH=/Users/liyuekun/chem_research/node_modules`。旧写法
> `.../node/workspace/node_modules` 该目录已不存在，勿再用。

`ui_check.js` 用本机 Chrome（`playwright-core`，不下载额外浏览器）在 390×844 与
1280×900 下校验：主从切换、面板宽度、无压扁元素、无横向溢出、长消息短预览与
「查看详细」弹框（全文/关闭）、↻ 刷新按钮、节奏条、推荐发送时间、背调资料渲染、
邮件草稿创建/展示、content_hash/人工批准/修改失效、新增客户入口、5 个视图逐个渲染、产品风控报红、控制台错误。截图落在 `chem_research/tmp/ui-check/`。

`「查看详细」弹框` 断言需要一个「含长正文」的客户；默认自动在列表前 12 家里探测，
若种子数据靠后可用 `CRM_HOST_ID=CUS-0073` 指定（本库最长的邮件原文即该客户）。

末尾的 UI 用例会通过接口建一个临时客户 + CRM 邮件草稿 + 预约发送待办，断言邮件草稿入口、
草稿表单/列表以及预约发送徽章/弹框，随后**立即删除客户**（`finally` 兜底，草稿和待办级联清理），不会触发真实邮件发送。

## 数据维护脚本

```bash
./.venv/bin/python server/import_all.py          # 幂等全量导入（可重复执行）
./.venv/bin/python server/migrate.py --check     # 只看缺哪些列
./.venv/bin/python server/import_products.py     # 重建产品库（74 个牌号）
./.venv/bin/python server/normalize_status.py --apply
./.venv/bin/python server/normalize_events.py --apply
./.venv/bin/python server/classify_tasks.py --apply
./.venv/bin/python server/close_done_tasks.py --apply
./.venv/bin/python server/backfill_touch.py --apply
./.venv/bin/python server/backup.py --list       # 列出备份
./.venv/bin/python server/backup.py --keep 14    # 备份 + 轮转
```

以上脚本均可重复执行（幂等）。**执行前建议先 `backup.py` 打一份快照。**

## 定时任务

| 任务 | 时间 | 内容 |
| --- | --- | --- |
| 每日待办汇总 | 每天 08:30 | 拉 `/api/digest` → 写 `reports/日报-YYYY-MM-DD.md`，并在对话里给出摘要 |
| 每日数据库备份 | 每天 21:30 | `server/backup.py --keep 14`，报告文件名/大小/轮转结果 |

## 接口

读：
- `GET /api/health` · `GET /api/stats` · `GET /api/taxonomy` · `GET /api/guide`
- `GET /api/customers?q=&country=&priority=&status=&stage=&excluded=&need_followup=&order=`
- `GET /api/customers/{id}` · `/timeline` · `/sendplan` · `/changes` · `/profile` · `/full` · `/email-outbox`
- `GET /api/board` · `/workbench` · `/today`（兼容旧路径） · `/digest`
- `GET /api/search?q=` · `/dossier` · `/quotes` · `/products` · `/products/check`
- `GET /api/imports` · `/duplicates` · `/duplicates/dismissed` · `/gaps` · `/backups` · `/access`

写：
- 客户：`POST /api/customers`（幂等创建，可带首个联系人与事件）、`PATCH /api/customers/{id}`、
  `PATCH /api/customers/{id}/fields`、`POST /api/customers/bulk-fields`、
  `DELETE /api/customers/{id}?confirm=<客户名>`
- 背调资料：`PUT /api/customers/{id}/profile`（`mode=replace|append`）
- 事件：`POST /api/customers/{id}/events`、`POST /api/customers/{id}/events/bulk`、
  `DELETE /api/events/{id}`、`PATCH /api/events/{id}`、`PATCH /api/events/{id}/attachments`
- 联系人：`POST /api/customers/{id}/contacts`、`PATCH /api/contacts/{id}`、
  `DELETE /api/contacts/{id}`、`POST /api/contacts/{id}/verify`、
  `POST /api/customers/{id}/verify-emails`、`POST /api/contacts/bulk-verify`
- 待办：`POST /api/customers/{id}/tasks`、`PATCH /api/tasks/{id}`
- 邮件 Outbox：`POST /api/customers/{id}/email-outbox`、`GET/PATCH/DELETE /api/email-outbox/{id}`、
  `POST /api/email-outbox/{id}/approve`、`/revoke-approval`、`/send-now`、`/schedule`、`/cancel-schedule`、`/sync-result`
- Email / AI：`GET /api/email-mcp/health`、`POST /api/email-outbox/sync-results`（发送结果）、`GET/POST /api/email-bounces/status|sync`（永久退信）、`GET/POST /api/email-replies/status|sync`（普通回复）、`GET /api/email-ai/status`、`POST /api/email-inbound/{id}/analyze`、`POST /api/email-ai/analyze-pending`、`GET /api/email-followups/status`、`POST /api/tasks/{id}/generate-followup`、`POST /api/email-followups/generate-due`
- 报价：`POST /api/customers/{id}/quotes`、`PATCH /api/quotes/{id}`、`DELETE /api/quotes/{id}`
- 其他：`POST /api/duplicates/merge` · `/duplicates/dismiss` · `/products`（upsert） ·
  `/products/bulk` · `/imports` · `/backups` · `/reindex`

## 关键约定

- **单一事件流**：所有渠道统一进 `events`（channel + direction + 双时区）。
- **受控词表**：状态/类型/意图只有 `taxonomy.py` 一份，写接口与前端都从它取。
- **事实优先**：有真实有效 inbound 客户回复时状态应推进为「已回复」；自动回复/休假/无关系统邮件不得误推进。
- **审计**：所有写接口落 `change_log`；客户页「变更历史」会同时展示该客户的
  联系人/事件/待办/报价/邮件草稿变更（只查 customers 本表会漏掉最常见的改名与改价）。
- **归并键**（SOP §0）：官网域名 → 公司邮箱域名 → 规范名 → 别名 → 电话。
  **公共邮箱域（naver/gmail/yahoo/qq…）与占位域名绝不作为归并键**。
- **幂等**：`source_hash` 唯一键 + `ON CONFLICT DO NOTHING`。
- **邮件批准绑定版本**：`content_hash` 只覆盖 To/CC/Subject/Body/Attachments/北京时间发送时间；
  批准时必须提交当前 `expected_content_hash`。批准后上述任一字段变化都会自动退回 `awaiting_approval`。
- **发送前再次风控**：派发前重新检查客户未排除/未停止/未合并、联系人未禁发、收件地址无历史退信、关联 task 仍 open、附件存在且 approval/hash 仍有效。
- **跨服务发送幂等**：CRM 固定使用 `email_outbox.id` 作为 `external_id`，并把已批准版本的 `content_hash` 作为 `request_hash`；Email MCP 对 external_id 做唯一约束并保存该版本指纹。同键同版本返回原结果，同键不同版本拒绝。
- **超时先查询**：HTTP timeout/断线后 CRM 先按 `external_id` 查询 durable 发送记录；找到就回写真实状态，暂时找不到则保持 `sending` 并由后台继续核对，不自动重复 SMTP。
- **结果双状态**：`smtp_status` 与 `archive_status` 分开；`sent_archive_failed` 表示 SMTP 已经投递，只是 Sent 归档失败。
- **发送结果闭环**：明确 `sent`/`sent_archive_failed` 自动写 `events.message_id`、`email_outbox.crm_event_id`，完成关联 task 并复用同一套下一步跟进逻辑；明确 `failed` 不造发送事件、不完成 task。
- **退信按地址处理**：永久 DSN 必须用 Message-ID/recipient 做保守关联；只禁发实际失败地址。Outbox 的 `partial_bounce` 不代表同封其他收件人失败。
- **退信同步幂等**：`email_bounces` 对 `(imap_folder, UIDVALIDITY, imap_uid, recipient)` 唯一；`email_sync_state` 保存 `UIDVALIDITY + durable UID` 游标。邮箱 UIDVALIDITY 变化时从新 generation 的 UID 1 重新扫描，错误 UID 不跳过。
- **回复同步保守关联**：优先 `In-Reply-To / References`，再到唯一精确 `From`；只有唯一 outbound recipient+subject 才允许最后回退，绝不按域名猜客户。
- **回复同步幂等**：`email_inbound` 同时以 `(imap_folder, UIDVALIDITY, imap_uid)` 和规范化 RFC Message-ID 防重复；自动回复留痕但不计有效回复。
- **AI 推断与事实分层**：AI 输出写 `email_reply_analysis`，不自动覆盖 inbound event 的 `intent/related_products`；用户确认后再作为业务事实使用。
- **AI 产品/承诺风控**：只允许 CRM 产品库和 UV-1/THOP 例外；清单外产品、明确价格、未经核验的直接替代/认证承诺进入 `needs_review`，不自动建草稿。
- **AI 草稿仍需批准**：只有无风险的建议回复才能生成 `email_outbox.awaiting_approval`；后续仍必须人工批准当前 `content_hash`，再单独确认发送或排程。
- **半自动跟进门禁**：只处理到期 open Email 待办；客户新回复、停止/排除/合并、联系人不可发、已有活动邮件、严重逾期或渠道/时间歧义都会 `blocked`，不生成草稿。
- **半自动跟进幂等**：`email_followup_generation.task_id` 唯一；同一待办重复执行复用原生成记录/草稿，不制造重复触达。
- **发送前再核验**：Phase 9 草稿即使已经批准，在真正交给 Email MCP 前仍重新检查 task/customer/reply 状态；生成后出现客户回复会直接阻止发送。
- **黄标**：源表数据区纯黄 `FFFFFF00` 的行自动 `excluded=1`。
- **权威源**：SQLite；原 xlsx/CSV 为只读归档。
- **本地 curl 必须带 `--noproxy '*'`**，否则会被系统代理拦掉（返回 000）。

## 已知局限

- 少数**同主体重复**仍需人工确认（工具 → 重复合并里逐对处理，可「不是同一家」忽略）。
- 国家仍有多行为「未标注」（源表无国家字段且号码无国际前缀者）——工具 → 字段补全可批量补。
- 自动邮件第 1–9 步代码链路已完成：草稿、approval/content_hash、**CRM → Email MCP**、**发送结果 → CRM**、**external_id 幂等**、**永久退信同步**、**普通客户回复同步**、**AI 回复分析**与**半自动跟进**。生产 AI 模型 provider 尚未配置，且 AI/半自动跟进后台 worker 默认关闭，因此生产环境仍 fail-closed，不会自行生成或发送客户邮件。
