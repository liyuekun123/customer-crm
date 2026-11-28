# P3 PostgreSQL 全业务兼容与生产迁移准备
开始：2026-11-27。P3是新增阶段，不表示已经批准生产切换。遵守AGENTS.md：普通代码不例行备份，实际生产schema变更、批量修改或不可逆操作前必须向owner说明具体风险并取得备份决定。严禁真实数据、凭据、私有DB/日志进入Git。本阶段生产仍SQLite，独立PG仅使用合成数据。

## 阶段清单（每项保留独立验收证据）
- [x] P3-1 首批剩余Schema候选映射、实际PG安全触发器回归、生产只读值域/序列预检。尚需完整语义与角色审计，不标记可切换。
- [x] P3-2 核心隔离契约：驱动/连接池/事务/读快照/错误分类、实际最小权限登录角色和队列隔离、配置存储锁域。完整业务授权/生产驱动接入仍由P3-3/5验收。明确不支持的操作，不静默回退；真实PG角色拒绝篡改互斥账本/关闭保护或TRUNCATE/DISABLE TRIGGER。连接断开与未知提交不重放外部动作。逐模块迁移入口而非正则全局替换。生产环境不引入PG默认连接。
- [ ] P3-3 全业务适配：客户/联系人、审批/额度、任务及状态机、潜客/研究、AI provider账本、报价、通知、邮件接收/发送/4193私有队列及WhatsApp；逐模块同fixture读写/错误/权限/并发对账，保留签名及发送确认，模拟外部网络。编号原子生成与迁移序列初始化、rowid历史顺序；所有懒DDL/启动回填纳入版本控制。决定主库与私有队列的最终架构。
- [ ] P3-4 语义兼容：NOCASE ASCII及NULL排序、时间/北京时间业务日、JSON/无效文本、中文/英文型号分词、FTS高亮/排名/权限、BINARY与真实collation、约束边界、旧数据UTF-8及精度。禁止把ctid当历史顺序，禁止将OR REPLACE一律改为UPSERT。
- [ ] P3-5 独立真实PG全业务回归、并发及耐久、完整HTTP和Worker链路、容量、池回收、死锁/断线/重启恢复；从全schema合成源迁移并逐表对账，不复制生产业务数据；版本化schema与迁移工具自校验。
- [ ] P3-6 经owner另行授权及数据保护/备份决定后，全量真实数据迁移演练：在线一致性快照仅用于隔离预演；正式迁移在全部源写者排空并停写后取得最终一致性快照，COPY全量导入、全部表/历史/业务状态/类型/主外键/内容SHA-256/序列高水位/文件引用/外部投递事实校验。仅一个权威主库，不实施持续双写。目标演练不启动真实业务或外部发送；保留源库。
- [ ] P3-7 管理员手动切换：完成P3-4/5/6验收、备份决定及独立owner批准；按维护操作手册停写排空→最终全量迁移→对账→人工确认CRM_DB_ENGINE→受控重载各依赖服务→验证→恢复业务。禁止自动故障回退和双主；PG开始新业务写入后不能直接切回旧SQLite，需单独评估并验收离线反向迁移或恢复方案。实际停写窗口以全量演练为准。无需持续同步或复杂自动切换协调器。

## P3-1 真实隔离结果
基于P2-3固定catalog，实际PG17.12空库154普通表/1901列/182主键列，226/226非PK索引（原213普通/新增12部分+1 ASCII NOCASE表达式候选），218/218外键，342/342默认值（13个CURRENT_TIMESTAMP/datetime now统一UTC statement_timestamp文本），11/11 identity，67个实际CHECK约束（限制语法、列名及字面量绑定），9个源触发器契约映射6个目标触发器；源触发器catalog hash固定b939f989243064c85840ede8b7f73a7bd0281fa96ad2ab647606626efe8615dd，变化拒绝。普通/特殊索引显式NULL排序贴近SQLite。实际PG空表创建通过不等于全数据语义已验收；特殊排序表达式仅保证该索引ASCII候选，应用查询仍需同语义适配。
跨渠道互斥改为唯一active_task_reservations任务行，AFTER INSERT/UPDATE/DELETE维护；两事务在空任务并发插入时由唯一约束仲裁，而不是SELECT后写。跳过的ON CONFLICT DO NOTHING不产生孤儿；终态/删除释放、回滚保留原状态。20轮并发仅1胜，最终20条唯一占用，另验证8次guard拒绝、有效人工审批、归属快照。注意：当前以fixture超级用户测试；生产必须禁止直接写互斥表/禁用触发器/TRUNCATE，权限/SECURITY DEFINER安全及固定搜索路径、并发人工审批消费、死锁和批量变更仍须专门验收。新账本迁移前必须检查现有active重复并初始化，不能直接对已有业务行安装触发器。序列seed保留SQLite sqlite_sequence高水位，不仅max(id)，PG回滚产生空号为明确引擎差异。
生产mode=ro/query_only预检25s有界快照：154/154表，第一轮319041行，最终319048行，storage_class/required_null（包含137个隐式可空PK列）/text NUL/REAL范围及整数精度异常均0。另一次只读foreign_key_check为0，11/11序列有效（独立快照，不宣称与全值域同一时点）。仅返回聚合计数，没有导入真实数据。无效UTF8、文本日期/JSON、CHECK/unique/collation语义、历史rowid等仍未完成。
测试：24/24单元测试通过（新增3项值域/序列预检，原访问层、版本管理回归）；实际PG空库元数据与20轮跨渠道竞争、序列seed/rollback等通过，独立cluster每次stop/清理。此次代码不接入生产服务运行路径，无需重启/备份或schema mutation。

## 复现
```bash
runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_p3_schema_rehearsal.py --bin /path/to/private/install/bin
.venv/bin/python scripts/postgres_value_preflight.py --seconds 25
CRM_TEST_MODE=1 PYTHONPATH="$(pwd):$(pwd)/server" .venv/bin/python -m unittest test_postgres_value_preflight test_database_access test_schema_version_manager
```
工具链与驱动按POSTGRESQL_REHEARSAL_RUNBOOK.md建立；运行目录隔离。若预检超时或新结构不受支持，保留未完成标记而不是忽略；生产迁移独立审批。下一阶段P3-2。


## P3-2 真实登录、连接池与事务契约（2026-11-27）
- 新增 server/postgres_runtime_pool.py：私有PG endpoint校验，固定角色/Schema，一角色一池，psycopg_pool 3.2.8仅安装在既有独立driver_env，生产.venv不变。候选默认min1/max4、等待2s/队列8、会话20s statement/lock/idle-in-tx timeout、900s寿命、60s idle；测试专用每销售池max2/等待名额12。事务使用READ COMMITTED写及REPEATABLE READ READ ONLY读，回滚和归还由池封装；DISCARD ALL+重新配置、禁用自动prepare，释放advisory lock、清理会话状态，坏连接丢弃。池连接重建不等于业务事务重试。仅可信repository代码在事务中使用原始连接，禁止传入用户SQL/自行COMMIT等；尚非可执行任意生产SQL的完整驱动。
- scripts/postgres_p3_permissions.py：五个实际独立SCRAM登录（两个销售、配置服务、两个邮箱worker）；三个NOLOGIN非超级definer，禁止BYPASSRLS、CREATEROLE、CREATEDB、公共schema CREATE/TEMP；固定安全search_path，撤销PUBLIC执行。私有socket初始化后拒绝新bootstrap登录，保留已建立的实验管理员连接用于fixture及故障注入，测试密码仅内存。不是生产凭据或网络TLS方案。
- 共享客户注册表只读可见、销售仅更新自己客户的允许字段；事件、归属和outbox读由真实session_user RLS限制；插入事件不能伪造actor/customer owner。普通销售无互斥账本、人工审批表、归属、额度配置或直接outbox写权限。安全触发器SECURITY DEFINER以非表owner NOLOGIN角色执行，只授必要访问；受控admit/hold_draft/set_caps操作以共同配置行FOR UPDATE序列化。个人模式24尝试=8允许16拒绝，公司模式24尝试=4允许20拒绝；配置改为0额度提交后并发申请读取新配置拒绝。跨渠道两个实际角色竞争同task仅1胜。邮箱角色真实独立登录，仅访问本邮箱schema及受控claim/finish_unknown，4次一次性领取，不可改回scheduled或跨邮箱读/执行。此为缩小fixture，非完整业务权限矩阵、真实员工认证接入、审批消费或签名发送链。
- 实测36项权限/业务安全负例（含RLS off、跨员工写、直接伪造审批、修改互斥表、关闭trigger/TRUNCATE、切换role、schema/temp对象创建、跨邮箱、直接配置及outbox写、过期/已消费人工审批），全部拒绝；独立管理员提供有效批准后普通角色允许操作。密码错误和新bootstrap登录另拒绝；真实READ ONLY禁止写。
- 实际SQLSTATE 55P03锁超时、57014取消、40P01死锁、40001序列化冲突，各验证正确分类，0自动业务事务重放。单连接池饱和0.3s返回容量错误、归还后同PID清除会话设置/advisory lock、rollback后无残留行、跨连接提交后读快照不变。终止backend于提交前，保守分类commit_unknown，丢弃坏连接并用新连接显式对账，fixture未提交行不存在。不是成功COMMIT后响应丢失的完整测试，真实外部发送不重放/全链路恢复留P3-5。
- 首轮容量测试因超时等待项异步清理立即借用触发TooManyRequests；专门等待实际pool_available复验通过，不重试业务。20并发客户端首轮每角色8等待名额触发TooManyRequests，证明限流；仅压测夹具设12等待名额、物理上限仍2/角色，最终600次（400只读+200写准入尝试）0错误，0.328s，P95 14.327ms/P99 16.402ms、合计峰值4销售连接、最终20待审且新增严格对账。短时合成核心路径非生产HTTP SLA。
- P3-1真实PG schema/20轮跨渠道竞争/序列回归及24/24单元回归通过。所有独立PG cluster停机清理，未修改生产库、未重启生产、未创建备份。
- 剩余：P3-3将访问契约逐模块接入真实业务，动态身份及mailbox绑定、真实审批授权/消费及撤销、生产连接安全/凭据轮换、完整最小权限/RLS、事务所有权/业务锁次序和真实配置数据、编号及队列发送与签名安全；P3-5更完整断线/提交ACK丢失/池饱和/重启恢复及长期压测。当前不得开启生产PG。

复现：
```bash
runtime/pg_rehearsal/driver_env/bin/python -m pip install --only-binary=:all: -r scripts/requirements-postgres-rehearsal.txt
runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_p3_runtime_rehearsal.py --bin /path/to/private/install/bin
```


## P3-3 全业务适配分批验收（2026-11-28）
- [x] P3-3A 首批原生客户目录、客户资料维护、原版/正式联系人创建、原版/正式报价登记、报价列表、产品目录、人工任务创建/改期/完成；真实双库核心路径通过。客户详情/时间线/邮件来源及完整权限矩阵尚未迁入。
- [ ] P3-3B 审批、额度、配置及草稿：复用真实approval_budget_service统计/准入、全部额度模式/配置版本/owner、邮箱权限/签名/草稿审核与撤销，不能用P3-2缩小fixture冒充实际业务。
- [ ] P3-3C 自动任务/Worker/调度与状态机，持久化领取、优先级、租约、状态迁移及幂等；逐项审计SQLite事务和异常重试。
- [ ] P3-3D 潜客、采购背调、AI provider/成本和调用账本，证据、任务晋升、失败恢复及额度。
- [ ] P3-3E 邮件接收/发送/4193/WhatsApp、原线程、签名、投递不确定性及退信；先确定主库/私有队列架构，不触发真实网络。
- [ ] P3-3F 通知、系统管理、剩余客户/联系人及业务接口，完整授权矩阵、历史原始SQL及懒DDL收敛；全业务覆盖清单与P3-4/P3-5衔接。

### P3-3A 证据及边界
- server/crm_business_repository.py 显式SQLite/PG查询及固定表/字段绑定；非任意SQL翻译。原版/正式写入路由调用共享in_tx函数，保留原HTTP payload/验证/返回值/SQLite事务边界。services.log_change统一构造原字段与审计上下文，仅PG调用显式writer；SQLite仍原参数化INSERT。原SQLite读取身份检查不变，PG必须session_user匹配，真实PG角色通过独立SCRAM连接池。
- scripts/postgres_p3_business_rehearsal.py 使用P3-1完整154普通表候选schema（含约束/触发器）与SQLite真实init_db，双方仅插入相同合成fixture；不复制真实数据。PG实际执行8写3读，共享原业务逻辑，响应/选定字段/审计逐项相等（原版报价与产品完整响应）；4个业务拒绝、身份冒用拒绝、5项数据库级越权防护（跨客户插入、自动任务状态修改无影响、直接改编号账本、读取凭据/邮件拒绝）。手动任务PG行级隔离比legacy直接查询严格，故不宣称所有错误码及自动任务语义等价。
- PG业务显示ID采用受保护的事务级计数器、fixture高水位；12并发实际联系人创建唯一连续，事务回滚后ID可复用且无残留联系人；原SQLite IdGen不变。正式生产高水位种子/编号所有写路径和防任意直接分配尚待迁移验证。父客户FOR SHARE或编辑FOR UPDATE，任务先锁父再锁任务并重检归属；真实归属转移等待已授权写提交，转移后旧员工拒绝、新员工允许。
- PG授权仅实验角色：共享客户/联系人/报价/产品查询，列级员工身份字段，所属客户写入、人工任务RLS；不授邮件与凭据。业务角色仍能直接写获准列（例如可绕开部分应用校验、伪造本身份审计内容或任意ID），不能将其视为最终生产最小权限；后续需要完整受控写API、审计不可伪造、任务状态迁移数据库门禁、真实身份绑定、动态撤销和其他业务安全边界。PG尚未接入真实HTTP路由/生产连接路径。
- 85项初批回归、最终126/126通过（22.148s，含原生HTTP SQLite业务、额度、迁移及访问层测试）；PG真实专项通过，cluster停机清理。生产只读同一快照两位员工新旧2页目录、报价及产品完整响应相等。无真实业务写入/数据拷贝/外部网络或新备份，生产Schema不变。P3-3总项未完成，不能直接进入P3-4宣称全业务可切换。

复现（独立driver_env复用当前应用库，只用于测试）：
```bash
PYTHONPATH="$(pwd):$(pwd)/server:$(pwd)/.venv/lib/python3.13/site-packages" runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_p3_business_rehearsal.py --bin /path/to/private/install/bin
CRM_TEST_MODE=1 PYTHONPATH="$(pwd):$(pwd)/server" .venv/bin/python -m unittest test_multi_sales_formal_business test_multi_sales_original_ui_contract test_p11_page_queries test_database_access test_schema_version_manager test_postgres_value_preflight test_p12_live_ledger_projection test_account_limit_config test_approval_budget_service
```
- 发布验收：65e2514源码已推送；2026-11-28 06:12左右等待自然空闲45s超时，发布任务明确返回“No idle window; services were not held”，未重启、未设置hold。P3-3A生产SQLite代码仍待安全发布；PG未启用。下次继续时先确认最新HEAD及生产发布状态，再按原发布保护流程处理。P3-3B为下一开发子阶段。

### P3-3B-1 审批额度、配置及草稿持久化首批（2026-11-28）
- [x] 复用真实 approval_budget_service 核心判定：显式 SQLite/PG repository，SQLite默认入口及原业务配额规则不变；保留legacy总额度、按渠道company/per_account混合、无总上限、held排除、邮件冻结owner回退、WA按customer owner、未分配/停用及归属变化拒绝。生产读取确认email per_account 25，本阶段不修改配置。
- [x] account_limit_config 提取共享v5 normalize/apply_update（原文件锁/fsync/replace不变），PG候选单配置行JSONB及原完整历史同事务更新；只在隔离服务角色中调用。PG读REPEATABLE READ或持本事务共享配置锁；拒绝无锁RC及过期事务xid锁证明。候选statement trigger对outbox、customer、crm_users全部占用变化先获取共同配置锁，真实业务全路径锁次序仍需审核，禁止将临时夹具直接视为生产DDL。
- [x] approval_draft_persistence 固定列及命名参数SQL用于三个原有SQLite写入点（email_followup_service、email_ai_service、task_work_service WhatsApp）与native挂起CAS；SQLite原有收件人/发件人冻结/签名/线程/审计及人工审批链保持在原业务函数中。真实PG仅调用已提取的持久化SQL与真实quota check，不执行完整AI/签名/批准/调度链。隔离worker角色列授权+RLS拒绝直接写已批准/发送状态和持久化恢复挂起；真实恢复待审必须完整验证HELD_POLICY/QEV及旧收件人证据，不移除生产旧入口安全校验。
- [x] PG17.12真实全映射154表，合成SQLite init_db选定数据：152完整快照/准入结果逐字段相同（另8次分组usage），覆盖legacy、4个channel mode组合、0 cap、挂起及新增；3个真实持久化契约全部字段含content hash相同；4个hold CAS正负例。真实SCRAM角色并发24次公司准入5/拒19，24次个人准入9/拒15、最终各9；配置切换锁竞争、草稿/配置历史rollback、6个权限拒绝、resume fail closed、过期锁拒绝。PG临时实例每次停止删除；0真实数据/0真实发送/0 provider调用。测试使用特定夹具cap不是生产值，内部worker仍可直接写获准pending列，配置role可直接更新配置字段；正式授权和不可绕过业务准入仍待完成，不暴露这些角色给普通用户。
- [x] 生产mode=ro/query_only同一快照新旧110完整响应一致（两活跃员工、50客户×2渠道等）。初轮扩大376项回归1错误：原本未修改的legacy resume-review直接查询不存在的lanjing_generic_draft_reviews（可选旧表）；改用已有HELD_POLICY.record_manual_resume，与native同一精确条件，无改动原恢复授权；5项专项通过，新增匹配台账/无关台账不变回归。
- [ ] P3-3B整体尚未完成：B-2迁真实原版审批列表/人工批准与撤销、手动草稿、签名及邮箱冻结、完整恢复待审授权、编号分配和原线程安全，完整受控角色/占用种子/全部变更锁次序；采购/潜客日额度真实账本留D。不得跳过B-2宣称全链路兼容。生产仅SQLite，P3-3A及B-1代码待安全发布；本批无schema变更、无备份、无生产PG连接。

复现：
```bash
PYTHONPATH="$(pwd):$(pwd)/server:$(pwd)/.venv/lib/python3.13/site-packages" runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_p3_approval_rehearsal.py --bin /path/to/private/install/bin
```
- [x] 最终扩大回归377/377通过（66.311s，包含真实SQLite审批/草稿/跟进/回复/任务/WhatsApp/员工原生API；初轮376项与复测重叠不累加）。仅普通代码发布，无生产Schema变更。实际生产上线及自然终态另记录。
- 发布记录：7d647ac已推送。06:21左右合并A+B-1自然空闲45秒超时，明确返回No idle window; services were not held；未强制结束Worker、未重启CRM。后续先验证HEAD与服务状态，再择安全窗口发布，继续B-2，不跳过剩余审批安全链。

### P3-3B-2a 手动草稿、独立邮箱冻结、撤销批准（2026-11-28）
- [x] mailbox_identity_repository 显式双库读取绑定、员工、签名、客户owner、账户列表；复用multi_sales_mailbox原身份与hash逻辑，SQLite管理员Alex别名4193检查保持原行为；PG隔离仅已匹配登录邮箱的sales角色，admin别名/唯一owner registry验证未移植时拒绝。未接入实际SMTP或生产身份认证。
- [x] manual_draft_repository及M688 create_in_tx 共享实际手动草稿逻辑（客户归属、唯一邮箱、邮箱核验、签名、收件人、任务、查重、正文/HTML/hash及审计），原SQLite HTTP事务入口及附件/owner-test政策不变；PG未移植的附件和owner-test拒绝。PG候选单一事务锁域覆盖员工/客户/联系/绑定/签名/任务/outbox/交接意图变化；编号实验高水位10、无每次MAX+1。独立SCRAM角色和RLS保护本人邮箱及签名、其他员工旧草稿仅由最小布尔查询检查存在性，不暴露内容。当前隔离授权仍允许部分直接pending INSERT/审计字段及编号分配调用，不能视为最终生产最小权限；需整合B-1和A的共同锁域及封装所有直接写、真实编号seed、动态授权、签名和审计防篡改。
- [x] 原版撤销审批抽取revoke_in_tx；SQLite保留原_mine、handoff检查及更新审计；PG受控NOLOGIN definer独立复查session_user/sales/owner/邮箱绑定，定时/即时交接任一存在均拒绝，禁止员工直接更新approval列；撤销与字段审计同事务，原正文hash保留，重复撤销无变化。隔离测试使用已有批准的合成行（非PG批准成功），PG测试临时安装原M700即时意图DDL、SQLite夹具安装原M645/M700 DDL；生产目录缺即时表需在P3-3E/版本化迁移处理，不做生产懒DDL。PG撤销审计以本人和实际前后值写入，人工fixture等价；通用审计上下文及防伪仍待完整方案。
- [x] 实际PG17.12映射154表+两独立登录合成fixture：M688手工草稿全部23写入字段、返回、内容hash及审计相同，签名冻结/失效、5组业务拒绝、跨员工读/冒名拒绝、附件fail-closed、跨原owner活跃草稿查重、两事务同联系人仅一胜；3直接权限拒绝（批准、计数器、凭据）。撤销实际返回/字段/审计相等；定时和即时交接双层拒绝、他人撤销拒绝、回滚后保持已批准及审计计数、幂等复验。PG批准最后CAS提取为固定双库模板，仅现有SQLite正式writer调用（全部前置检查及附件冻结保持原样）；真实PG普通角色执行批准SQL拒绝，未开放PG批准。P3-3B-1 PG专项152完整对账及并发回归再次通过；临时PG全部清理、0生产行/发送/网络。
- [x] 生产mode=ro/query_only两活跃员工邮箱ID、实际员工身份(含Alex别名)、签名及最近50待审/批准outbox身份校验，共56项新旧结果完全相同。初批59项回归通过。扩大247项先出现6个M656 fixture错误（测试引用已不再存在的mail_iris_m655；M655 fixture实际使用seed.mail），修正后2处诊断代码断言过时（未修改的M656 policy区分approval_version_invalid和approval_not_released）；仅测试引用/断言更新，原生产审批门禁未放宽。M656专项11项通过。
- [ ] B-2剩余：正式批准前置业务检查完整PG化（QEV、收件人证据、国家/本地时区、真实线程父邮件、附件receipt及tracking、产品主张、业务用途/客户澄清等），管理员4193别名registry、手动恢复安全策略、审核列表与私有投影/签名来源、审批版本/撤销/交接锁及审计统一受控角色，不能只以CAS成功替代完整批准。B-2仍未全部完成。
- 发布保护：A、B-1及B-2a尚未部署。ORC-011496 06:23:15自然完成，ORC-011497 06:26:18及011498 06:29:21均在inbound_sync失败，现有服务PID未变化；约06:31只读签名审计Alex replies/bounces age1508/1503s不健康，Iris69/67s健康。CRM/4193 HTTP健康、hold/draining false。未判明原因，不归因于尚未上线的修改；先恢复并验收真实收件/自然Worker周期再择安全发布窗口。无生产schema、备份、数据修改或重启。

复现：
```bash
PYTHONPATH="$(pwd):$(pwd)/server:$(pwd)/.venv/lib/python3.13/site-packages" runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_p3_manual_draft_rehearsal.py --bin /path/to/private/install/bin
```
- [x] 最终扩大414/414回归通过（71.713s；包含M651实际SQLite批准writer、M656诊断及所有本批相关业务链；初轮回归不累加）。B-2a核心验收通过，B-2总项仍未完成。

### P3-3B-2b-1 审批证据读取与规则对账（2026-11-28）
- [x] approval_evidence_repository.py 明确双库只读查询契约，SQLite仍为生产入口。PG仅隔离p3_evidence_reader受信任内部服务角色，REPEATABLE READ READ ONLY、固定schema及必需表存在性检查，无批准/草稿/证据写权限；跨邮箱历史证据只能由可信内部服务使用，尚非员工可访问接口。未移植完整角色授权与事务内批准重验，不能将独立读快照当作批准凭证。
- [x] 原QEV缓存、无效To/CC、缺证据、accept-all/role安全判定、历史可达性、较晚退信否决、临时投递冷却、联系证据复用原实际Python规则；PG缺失表拒绝，缓存未开通不豁免。原始名片source-ledger证明仍未移植，PG风险地址只凭该类来源时fail closed；owner-test特例仍拒绝。原SQLite规则未改变，未调用付费QEV/DNS/SMTP。
- [x] 原批准预览拆出共享thread_errors，复用已有已发父邮件校验及来信引用，Alex 4192→4193历史线程精确证明仍保留；不允许跨邮箱、客户、联系人或错引用。官网表单回复证据、人工编辑来源审计、客户country/tz及DST、人工指定时间原规则共用；恢复待审仅迁读资格（替代联系研究、QEV invalid、人工挂起审计、info偏好挂起与sales禁止），实际PG恢复写仍禁用。
- [x] 真PG17.12全映射154表合成fixture专项：23 QEV及退信、17线程、20工作时间（含韩/美及DST）、7官网询盘、9恢复资格，共76业务结果对账；5只读权限/缺表负例，81/81；0真实业务数据、0批准写、临时PG清理。夹具曾有重复回执及SQLite默认Alex身份唯一键冲突，修正fixture，未削弱约束。生产SQLite只读同快照51待审/已批准邮件×4结果、41挂起资格，共245/245一致，无匹配异常。扩大最终507/507回归通过(82.441s)，专项69项含过时China文案断言：改用原仍有效的Re/Fw首次开发结构限制测试真实官网询盘例外，不更改业务门禁。
- [ ] B-2b剩余：原始名片source ledger、完整INITIAL客户/国家/联系限制及MX证据、EOS技术主张/用途/落款、客户澄清、商业覆盖、附件安全/凭证/追踪、个人release/身份策略、正式批准/恢复写入的共同事务锁与受控角色、审核列表/私有投影、admin alias，真实端到端批准及撤销/交接一致性。B-2仍未完成，不提前进入C，不授权生产PG。
- 生产发布保护：本轮06:38只读核验Alex两签名流age1920/1915s，Iris健康，ORC-011499~011501均inbound_sync失败；06:44 CRM/4193 HTTP正常、PID未变、未drain/hold。旧M672独立monitor退出记录最后日志11-23，不能据此认定当前Alex根因；生产收件恢复未完成，暂不发布A+B-1+B-2a/B-2b-1，不强制重启、不修改生产DB/schema、不新备份。

复现：
```bash
PYTHONPATH="$(pwd):$(pwd)/server:$(pwd)/.venv/lib/python3.13/site-packages" runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_p3_approval_evidence_rehearsal.py --bin /path/to/private/install/bin
```

### 2026-11-28 operational gate
Production incident: editing the live source tree invalidated 4193 safety
policy version. Recovery completed 06:49:20, four signed streams healthy
and ORC-011506 completed 12/12 by 06:59:09. P3-3A/B through 3f07b7d
now running the existing SQLite production path; PostgreSQL remains
isolated only. Further P3 development must occur in an isolated Git
worktree; pause P3 implementation until account fault-isolation design and
release safety gates are addressed. See docs/MAIL_HEALTH_ISOLATION_20261128.md.

### P3-3B-2b-2 名片原始来源凭证（2026-11-28）
- [x] 独立 worktree/branch p3-approval-gates（基线01265ea）继续开发，生产main不直接编辑。07:05:38 CRM及4193真实业务HTTP 200、四条签名收件/退信流均健康，ORC-011506自然完整12/12，P0已验收；账号故障隔离仍须按独立P1方案验收，未放宽全局门禁。
- [x] 名片原始入库记录及精确 ledger receipt 通过显式双库只读查询进入已有匹配函数，保留原来源、客户、联系人、姓名、邮箱、source_key、identity_resolved 条件以及原有限定行数、稳定排序、QEV技术核验和禁联规则。异常JSON类型拒绝成为证据。不是名片标签即放行，不增加采购意向或在职结论。PG读取依然要求受信任隔离角色及只读RR快照，未授予写权限。
- [x] PG17.12真实154表演练：原81项+11名片正负例=92/92；0生产数据行迁入，0批准写入，临时实例停止清理。SQLite QEV/历史可达性/入库专项85/85 (14.560s)。生产只读新旧名片来源相关793联系人，原始匹配均102，含QEV证据分类的结果指纹完全一致 daa54c02d7c831dc552c2ab48896a082e13adb975eb955f3ad428bdb22b208cf；两次独立短只读快照而非单一共享快照。07:07:54 CRM及4193仍HTTP200、原PID未变、4193策略当前且自动调度启用。无生产部署、数据改写、schema迁移或服务重启。
- [ ] B-2b继续：完整INITIAL客户/国家/联系人/MX门禁、EOS主张用途落款、澄清/商业覆盖、附件安全及冻结凭证/追踪、个人release/admin alias、正式批准/恢复受控事务及投影和端到端验证。不能因原始来源凭证适配而开放PG审批写入。

复现（独立 worktree，`--schema-source`仅以SQLite mode=ro/query_only读取明确指定的正式表结构目录，不读取业务记录；禁止链接或复制生产DB/runtime/配置至开发树）：
```bash
PYTHONPATH="$(pwd):$(pwd)/server:/path/to/crm/.venv/lib/python3.13/site-packages" /path/to/isolated/driver_env/bin/python scripts/postgres_p3_approval_evidence_rehearsal.py --bin /path/to/private/install/bin --schema-source /path/to/crm/server/data/lanjing_crm.db
```

### Main-line resumption decision (2026-11-28)
User directed first-batch mail isolation closeout then return to database
upgrade. Keep future P1 isolation as separate backlog; no requirement to
complete C-2..E before P3. Release protection is in place, with the scoped
first-touch pilot off until commissioned. Continue P3-3B-2b in the existing
p3-approval-gates worktree, preserving its original-card evidence commit
1010371 and merging the latest production base. No live source editing,
production PostgreSQL migration or premature approval-write authorization.

### P3-3B-2b-3 任务用途、真实发送计数及开发节奏（2026-11-28）
- [x] 主线恢复：在独立p3-approval-gates工作区合并已测试P1首批5098a89（保留1010371名片来源进度；仅文档尾部合并冲突，两个记录均保留）。P1-2未完事项独立管理，首封隔离试点开关默认关闭。
- [x] 真实EOS.task_purpose_errors与Lanjing cadence stage_validation_errors共享显式双库证据查询；缺任务/错客户、报价跟进误用首次开发、首封真实SMTP证明、重复Message-ID（大小写归一）、sent_archive_failed、非真实排程不计数、D7/D15/D30阶段重复/跳阶/最早工作日时间均保留原判断。SQLite入口和写入/发送权限不变；PG只读RR内部角色，任务列授权仅补note，无批准写权限。PG固定排序使用C collation对应SQLite BINARY；没有修改开发节奏。
- [x] PG17.12真实154表合成92项旧验收+32任务用途/真实发送对账及阶段正负例=124/124，0生产数据迁入、0批准写，临时实例已清理。初次fixture默认品牌不是lanjing造成门禁不执行，修正测试显式澜晶品牌后全通过，未改实际规则。
- [x] 生产mode=ro/query_only同快照，683封有关联任务的邮件用途判断（34阻断）、315客户真实发送记录列表，共998/998新旧完全一致。最终132/132可复现SQLite回归（21.131s）。首次扩大100项包含2个导入错误：M691/M688引用初始Git隔离名单中未追踪的test_multi_sales_original_edits_m632.py；其余98项通过。未复制未审查本地fixture或声称两组通过；后续须审查并恢复可移植测试依赖。
- [ ] B-2b剩余：完整INITIAL历史/国家/联系人及MX门禁、EOS技术主张/落款与澄清/商业覆盖、附件安全凭证/追踪、个人release/admin alias、实际批准/恢复统一受控事务及私有投影、端到端测试。P3-3B未完成，不进入C，不授权生产PG。当前主线改动仅在独立分支，未部署生产。
- P1生产发布：5098a89已按双排空源代码promotion于10:00:15开始、10:01:51双排空并安装源、10:02:55完成；CRM28086→40525，4193 86995→40498，维护约159秒（其中约95秒排空），非零停机。10:03:17 HTTP200、runtime_policy_current=true、自动调度恢复、两服务hold=false；四签名流健康，仍是发布前扫描（年龄237–244秒）；ORC-011526排空前结束10/12（daily_acquisition停点）。发布后新扫描及自然完整周期尚待验收。main本地/远端5098a89一致。无生产数据库迁移或人工业务触发。

### P3-3B-2b-4/5 原审批门禁及原生批准事务（2026-11-28）
- [x] 原INITIAL联系人/国家/历史联系限制及sales真实回复、原始抄送、人工软挂起例外，复用原知识查询服务；合成独立知识档案验证历史硬限制；非生产历史数据。
- [x] 原产品目录、技术主张、澄清及商业覆盖、落款、员工身份/管理员别名、附件与追踪证据接入显式双库契约。PG缺失必需关系直接拒绝。
- [x] 隔离PG内部批准角色执行实际APPROVE CAS，保留待审状态/本人身份/哈希门禁；同一事务保存附件字节哈希、旧签名重绑定和初始化、追踪时间证据修复，以及人工挂起/恢复。前置结构由已存在的立即意图DDL显式创建，缺失不视为无意图。无正式HTTP/SMTP入口。
- [x] 真实PG 188项只读证据 + 33项写事务，共221/221。真实QEV变更事务占有共享证据锁，批准会等待并重新读取失效结果；批准与挂起竞争、重复批准仅一方成功；签名初始化、追踪修复、附件凭证错误均回滚。最终合成批准9封（竞争结果可能不同），0生产行迁入、0生产审批、0实际发送。隔离实例已清理。
- SQLite扩大回归261项，254通过，4失败、2错误均在原794c46d基线复现；另1个模块M672依赖未纳入Git的M632测试fixture而无法导入。新增签名调用兼容失败已经修正。不能宣称全量通过。
- [ ] B-2b仍未关闭：内部投递自测PG路径目前明确拒绝；原私有审核详情投影未完成（工具阻止改动，未写入）；完整实际HTTP身份认证及非绕过写授权、版本化DDL/历史附件轮换及跨模块端到端验收仍需补齐。当前内部角色具有受限列直接写权限，不是最终生产授权边界；全局证据锁只在此合成演练实现，性能与生产写者接入尚未验证。不得标记P3-3B完成，不启用生产PG。

### P3-3B-2b-6 授权撤销、交接意图与权限回归（2026-11-28）
- [x] 新增12项真实PG写事务/权限检查：邮箱owner授权撤销、员工suspended、客户转移后原owner拒绝；已有即时发送needs_reconcile意图时批准与挂起拒绝；审批内部SQL角色不得改QEV、客户归属、邮件正文、SMTP标识、即时发送意图，不得读取凭据引用、删除历史附件凭证。首轮fixture误用disabled被真实CHECK拒绝，改为原schema的suspended，未改门禁。
- [x] 同轮重验14597c2已包含的附件轮换两项：旧凭证原样归档、新凭证匹配新版，核验失败整体回滚且原凭证不变。累计188只读+47写事务=235/235，较此前记录221增加14（新增12+此前未计入的2个轮换验证）。本轮10封合成批准，未发送；生产数据行及批准写入0，临时PG实例停止并清理。
- [ ] 私有详情投影、内部自测、正式HTTP身份绑定、全业务写入权限/版本化迁移及端到端验收仍未完成。未再次尝试先前被安全工具阻止的私有投影修改。内部角色仍拥有部分直接审批列写权限，本轮验证不能证明不可绕过的生产授权。生产保持SQLite；P3-3B尚未关闭。

### P3-3B-2b-7 版本化审批前置结构与签名HTTP联动（2026-11-28）
- [x] 隔离PG新增固定V1迁移模块postgres_p3_approval_schema.py，复用原立即发送意图表DDL、共享审批证据锁、34张表的语句级触发器；固定源码SHA256，私有实例/admin/显式事务验证，账本记录实际catalog SHA256。列、约束、索引、函数owner/security definer/search_path/ACL、触发器及结构表/列ACL纳入验证；未版本化的预存意图表/锁拒绝自动接管。该迁移只适用于当前隔离合成目录，不是生产升级脚本。
- [x] 12项真实PG迁移测试：重入无变化；账本、列、触发器删除/停用、锁单例、函数权限/身份及列权限漂移拒绝；源码pin变化拒绝；迁移中途故障回滚与重新应用。未修改业务门禁。
- [x] 11项隔离进程内HTTP测试使用原sales_auth_context签名协议和临时随机fixture密钥，真实PG approve事务；缺签名、伪造用户、正文/路径变化、过期、跨owner、非法payload、冒名批准及suspended拒绝；有效请求通过、重复提交拒绝。仅测试fixture，没有正式HTTP路由、网络监听或读取真实密钥。
- [x] 最终188证据+47原生写事务+12版本化迁移+11签名HTTP=258/258。合成批准11封（竞争结果可变），实际发送0，生产数据迁入/审批写入0，隔离实例停止清理。TestClient有上游httpx弃用警告，未变更生产依赖。
- [ ] B-2b未关闭：先前受工具限制的私有详情投影仍未实施；内部投递自测PG仍明确拒绝；实际网关身份与原生产路由切换、不可绕过的数据库写授权、全量业务写者接入同锁域/性能、端到端正式验收仍待完成。本次签名fixture不等于正式HTTP身份或生产权限验收，内部角色仍有直接列写权限。SQLite扩大回归仍254/261；未重跑全量。不部署PG，不重启生产。

### P3-3B-2b-8 独立审批授权及数据库受控转换（2026-11-28）
- [x] 隔离PG审批结构V2：独立p3_approval_authorizer SCRAM角色签发45秒UUID授权，绑定actor/email_id/原审核SHA256；writer在同一证据锁事务绑定txid_current，批准CAS消费授权。撤销writer直接更新批准状态、批准人、批准时间、内容哈希和两个身份/签名快照哈希的权限；固定NOLOGIN definer执行状态转换，二者均无授权表直接读写权限。原SQLite路径未改。
- [x] 历史签名重绑定复用原Python字节证明，PG另核对限定Alex/邮箱、原迁移元数据、未发送未挂起状态及原授权，记录新digest；普通批准只能使用原digest，合法历史重绑定只能使用记录的新digest。批准、授权消费、附件及修复仍在同一事务。V2源码pin及catalog/ACL记录，合成安装重入无变化。
- [x] 真实PG最终188证据+47写事务+12 V1结构+11签名HTTP+22一次性授权检查=280/280；新增无凭证、随机、错员工/邮件/版本、过期、跨事务绑定、未绑定apply、错误digest、非旧稿重绑定、消费及复用拒绝、writer直接修改批准字段/哈希或签发凭证/读写凭证表拒绝、authorizer直接读邮件或凭证及执行apply拒绝。合成批准11封（竞争结果可变化），生产行及批准写入0，真实发送0，临时实例清理。
- [ ] 仍非最终生产授权边界：持合法凭证的受信内部writer仍可调用definer跳过部分Python商业判断；签发角色尚仅接隔离签名HTTP夹具，未接正式网关。旧签名哈希的语义/字节证明仍由Python负责，挂起/附件/追踪等其他写入权限未全部收敛。V2尚未纳入完整生产版本化迁移、全写者及性能验收。先前受工具限制的私有详情投影不重试，内部投递自测仍未开放PG。SQLite扩大回归仍254/261，未重跑全套。保持B-2b实施中，不部署或重启生产。

### P3-3B-2b-9 原审批HTTP契约独立PG服务（2026-11-28）
- [x] 将原先测试脚本内临时签名端点替换为可复用server/postgres_approval_http.py单路由应用，沿用正式POST /api/email-outbox/{email_id}/approve、原ApprovalIn和实际完整批准返回字段；同原gateway HMAC校验方法/路径/查询/正文/用户/时间。校验后才由独立authorizer签发一次性凭证；当前身份、归属、邮箱及原门禁在真实writer事务复核。线程池执行同步数据库工作，16KiB请求上限，响应no-store及安全头。禁止混入SQLite、普通连接、错角色/不同隔离实例；仅CRM_TEST_MODE=1的私有RuntimePool可建立应用，无正式路由注册或监听、密钥由夹具注入。
- [x] 原280项全部复验；新增12项原接口契约/安全边界检查：完整原响应及安全头、无排程路由或docs、超大请求拒绝、唯一端点；模拟提交结果不确定及锁等待错误只调用一次且返回不自动重试提示，关闭批准开关拒绝、恢复后本人重新请求成功；错池/错角色/同角色及非测试模式拒绝。真实隔离PG累计292/292，合成批准12封（竞争结果可变）；没有生产行迁移/审批写入/实际发送，临时PG已停止清理。
- [ ] 仍需正式网关路由接线和部署资格，不应在SQLite写服务旁混挂本应用；实际签名服务到真实独立进程的部署验收未完成。模拟OutcomeUnknown不是已提交ACK丢失实测。原HMAC协议时间窗内重放与撤销后重放需在正式网关端处理，单次数据库票据不等于请求级防重放。其他业务写权限、私有详情（此前工具操作受限）、内部自测及全量端到端仍未完成。未重跑SQLite扩大回归（254/261），不关闭B-2b、不发布生产。

### P3-3B-2b-10 签名审批请求防重放（2026-11-28）
- [x] 隔离结构V3版本化迁移，固定源码pin、V2父目录验证、独立请求指纹唯一账本及函数/表结构权限证据。通过原HMAC验证及payload检查后，以签名SHA256而非原签名或密钥记录请求；签发与记录在同一独立授权事务内原子完成，批准失败不撤销已接受请求。DB复查45秒窗口；重复请求返回409，禁止自动重试。两个真实并发连接争用同一指纹仅一个签发成功。
- [x] 真实PG累计300/300（原292+新增8：suspended恢复后、结果不确定、锁失败、开关关闭后的原签名重放拒绝；并发唯一签发；两个角色禁止直接删除防重放记录；DB过期断言拒绝）。合成批准12封，实际发送/生产数据行/生产批准写入0；实例停止清理。
- [ ] 原签名协议秒级时间戳下同一秒完全相同的合法新请求也会保守拒绝；正式网关须增加签名随机request ID/nonce并完成持久化过期清理策略；当前仅隔离HTTP入口调用V3，内部受信签发角色仍保留V2普通签发接口。不能把此测试当作全业务不可绕过授权。正式网关部署、挂起等写权限、私有详情（此前工具限制）、内部自测仍待完成。SQLite全量回归未重跑（254/261）；没有生产发布。

## Owner批准的最终交付标准：统一数据库类型切换与回滚（2026-11-28）
用户最新决定改为全量迁移后手动切换统一配置，不做持续双写；以下S1-S6为现行P3-7验收标准，不代表已授权生产迁移或启用开关。
- [ ] S1 统一引擎配置：CRM_DB_ENGINE=sqlite|postgresql，默认SQLite；业务repository、连接池、事务、Worker及CRM相关服务统一读取。未知配置、错误连接、结构不兼容或切换资格未通过时拒绝启动/写入；禁止模块私自选库、自动回退或双写。配置原子更新，凭据独立安全保存。
- [ ] S2 最小管理员操作入口：提供受控手动配置/命令及只读预检报告，展示当前引擎、目标连接/schema、迁移校验及失败原因；不要求开发专用管理页面、实时同步面板或一键协调器。人工操作须可审计，不暴露凭据。
- [ ] S3 P3-4/5全部双库业务语义、权限、并发、完整HTTP/Worker及压力验收后，按P3-6另行获得真实数据演练授权和备份决定；全量迁移工具验证全部表、历史、主外键、值域、序列、业务ID、线程/队列/文件引用及内容摘要。在线演练快照不能作为后续正式切换的最终数据，必须在源停写后重新取得最终快照。
- [ ] S4 手动切换手册与必要校验命令：目标隔离预演→owner确认维护窗口→暂停所有关联写者/排空并核对外部动作→最终一致性快照与全量导入→一致性验收→owner手动变更统一引擎配置→受控重载依赖服务→只读健康检查→恢复写入。整个最终快照至切换期间不得恢复SQLite写入；不能证明安全则维持维护或原主。独立邮件控制/队列存储若仍为SQLite，明确边界及一致性合同；不重放外部SMTP/AI动作。
- [ ] S5 保留原SQLite和获批准的备份；PG开始业务写入前，确认目标零新业务写入及无外部动作后可手动恢复源配置。PG已产生业务写入后禁止直接切回旧SQLite；若必须回切，停写并另行授权及验收完整离线反向迁移（或经批准的恢复方案），确保新数据、删除、序列及投递事实不丢失。持续反向同步不属于本次交付。
- [ ] S6 正式切换须owner单独授权及备份决定；演练实际停写耗时、故障处理和恢复边界；正式验证双服务、签名流、自然Worker终态及管理员通知。不得提前修改生产配置。

## 历史方案（已撤销必交范围）：在线全量迁移与不停机双写（2026-11-28）

历史记录：D1-D8曾作为在线双写设计。根据owner最新决定，本节不再是本次交付验收条件，不继续实现CDC、镜像、反向实时同步、自动协调器或管理面板；保留已有隔离原型和历史证据供将来选择。现行范围以P3-6/P3-7、S1-S6及末尾M1-M5为准。

- [ ] D1 拓扑及写入权：SQLite PRIMARY → PostgreSQL SHADOW；正式切换后 PostgreSQL PRIMARY → SQLite SHADOW。应用只读写当前唯一权威主库；“双写”指同事务持久捕获+可补偿的异步镜像，不是请求中两次独立COMMIT，更不是两库同时承担业务主写。副本严格无业务Worker、调度、邮件发送、AI调用。统一控制面持久化主库epoch、迁移ID、复制方向、阶段及提交水位；使用互斥和写入fencing，旧世代写者不得越权提交。主库不可用禁止未经核验自动故障切换。
- [ ] D2 在线捕获：先完成所有主库写入入口、SQLite原生事务/脚本/后台Worker/4193相关CRM写者的盘点与覆盖验收。采用事务型变更日志（CDC/outbox；必要时采用表级触发器），业务变更及日志同一SQLite事务提交或回滚；捕获INSERT/UPDATE/DELETE、原主键与新主键、行值/NULL/BLOB精度、事务标识及有序提交水位，保留跨表原子性、级联变更及删除墓碑。SQLite触发器本身不提供可靠的跨语句事务ID，必须通过统一事务入口或经真实验证的等价捕获机制保留事务边界；未覆盖写者不得在镜像模式下继续不受监控地写入。版本化DDL期间锁定结构版本；不通过updated_at猜测变更。源日志持久保留至目标水位及校验确认，容量监控、退避、报警；镜像故障通常不阻断SQLite业务，接近磁盘/积压安全上限时按明确限流/停写策略保护主库，绝不无声丢变更。
- [ ] D3 在线全量初始化：先原子启用捕获再取SQLite一致性快照（经验证的Backup API/WAL方式），快照和起始CDC水位来自同一个一致性视图；不能用快照开始/结束的墙钟时间猜水位。快照包括源普通业务表、历史和必要运行状态，排除仅源复制基础设施及可重建索引；源结构映射、类型/外键、序列高水位、主键及文件引用保持。目标隔离COPY批量导入、校验与持久化初始manifest，按精确快照水位之后追增量，不丢失快照过程中新增、更新或删除。未获得真实数据授权前只用合成数据。
- [ ] D4 可靠双写Worker：按真实提交顺序/事务单位读取未确认变更，在PG同一事务执行全组镜像操作并写唯一事件/事务幂等账本与目标checkpoint；目标提交成功后才确认源进度。ACK丢失或任一进程崩溃后先查持久账本再幂等重放；不可仅靠进程内去重。遇无法映射、序列断裂、事务缺失或约束冲突时停止该复制流、保留证据、阻止切换，不能跳过坏数据。不得触发目标业务副作用、重新生成业务ID、重复扣费或发送邮件。同步写目标专用角色，不能伪造生产业务状态。持续监控水位、积压数量/字节、最老未同步时间、P95/P99延迟、失败、重试及磁盘空间。
- [ ] D5 双写期验收：实际压测全量导入吞吐、CDC写放大、源WAL/锁等待、主库业务请求P95/P99、资源及复制延迟；阈值与连续稳定观察期由实测和owner确认，不凭经验承诺零延迟。以同一源/目标确认水位做各表计数、分块/逐行类型化SHA-256、主外键、ID、序列、历史排序、附件引用、邮件投递/任务事实核对；允许可重建的派生数据按合同验证。镜像滞后与真实差异分别展示；无未处理冲突、无未知提交、无缺失事务方可切换。支持只读影子业务查询对比，不以镜像结果执行真实业务。
- [ ] D6 一键切换：完成在线追赶及预检后建立短时写入交接屏障，所有关联写者排空并撤销旧epoch写权，期间读取保持可用，新的写请求仅在具备幂等/持久意图和边界验证时排队，否则返回明确可重试维护状态；不承诺绝对无请求停顿。记录最终源提交水位，等待PG准确追平，最终对账、序列/队列及副作用状态检查，通过后原子发布新引擎/epoch并使所有依赖服务按新配置恢复写入；任何验证失败则保持安全原主或维护状态。禁止在PG尚未追平时切换，禁止SQLite与PG同时成为业务主库。
- [ ] D7 回滚窗口：PG取得主写权之前先建立经演练的反向CDC边界与SQLite镜像接收端，切换后PG→SQLite同事务捕获、幂等应用，明确复制来源避免正反向回声/循环；反向镜像不启动业务Worker。保留源库、切换水位、全部反向日志和独立恢复材料，定义回滚窗口、空间及模式兼容要求。需要回切时重新执行短时写入屏障、反向追平和一致性校验，再原子切换epoch；不得把过时SQLite当主库。反向同步失败时禁止回切，保留PG主库和证据，通知管理员。
- [ ] D8 管理页和故障演练：提供初始化全量迁移、开始/暂停镜像、检查点/延迟/一致性可视化、切换预检、明确确认后一键切换及安全回滚。权限和审计独立控制。用真实隔离PG/SQLite并发合成业务验证事务回滚、主键修改、级联删除、全量过程中新增删除、目标断连、源/目标ACK丢失、Worker中断重启、磁盘压力、重复批次、DDL漂移、旧世代写者、切换前后未知提交、反向循环及回滚失败；实际完整HTTP/Worker与邮件投递事实无丢失/无重复。只有实际容量/停顿/性能验收通过，才可向owner承诺在线迁移及一键切换能力。当前尚未实施D1-D8，继续P3-3B及后续全业务双库兼容主线。

### D2-D4 首批在线迁移机制原型（2026-11-28）
- [x] 新增 scripts/postgres_p3_online_replication.py 与 postgres_p3_online_replication_rehearsal.py；仅CRM_TEST_MODE及既有私有临时PG root内新建的0600 SQLite合成库。固定4表合同（customers/events/email_outbox/type_fixture），非生产表映射。PG独立SCRAM p3_cdc_replica角色与schema，未启动任何CRM业务/外部动作。
- [x] D2子项：SQLite WAL业务事务由统一fixture入口BEGIN IMMEDIATE取得单写锁、分配事务序号、注册事务ID/类型编码UDF；12个表触发器捕获INSERT/UPDATE/DELETE完整旧新行，日志同事务提交、最终封存事件计数和SHA256。跨语句及级联保持事务分组；撤销或失败整体回滚；裸连接无UDF拒绝业务写；fixture authorizer限制事务控制/CDC日志/指定DDL，schema漂移拒绝。类型编码保留NULL、空字符串、中文、BLOB、64位整数及有限double，拒绝不支持的值。
- [x] D3子项：源先捕获，在同一SQLite WAL只读事务建立精确水位和快照；PG COPY在目标事务导入并验证类型化按主键顺序的各表数量/SHA256，初始化manifest与目标checkpoint原子提交。快照已经取得后源另连接正常提交新增、更新、级联删除；后续只消费水位以上的事务。按行计算摘要，不在Python构建全量行清单。
- [x] D4子项：单同步器按连续提交序号读取封存事务，目标锁定checkpoint，按事件前像CAS验证后应用完整事务并保存唯一receipt+checkpoint；目标提交之后才确认源水位。模拟中途失败整体回滚；目标提交后ACK中断，重建独立连接池后读取目标receipt与源seal核对并恢复确认，不重复应用。目标池关闭期间源继续提交；错误前像、事件缺失、DDL漂移均停止流而非跳过。只读一致性对账要求源high、ACK、目标checkpoint一致。
- [x] 真实SQLite/PG专项25/25（capture7、snapshot3、fault_recovery6、typed_data3、concurrency3、permissions3）；9行初始合成数据，最终210行逐表数量及内容摘要一致，事务水位127。4并发源写者80事务、随后40事务与同步器重叠，39个在源写入任务未结束时已应用。最终复测80事务源写0.071秒、追平0.175秒，仅小夹具测量，不是正式库性能承诺。首次测试的预期客户行数85是夹具算术错误，修正为实际净变化84；未改变同步规则。原审批PG300/300全量复验通过，两临时实例均停止删除。生产行复制/生产写入/实际发送均0，审批回归仅只读schema来源。
- [ ] D1-D8总项仍未关闭；尚需全部154+业务关系的映射/写者覆盖与真实主库授权隔离、生产序列及派生表、版本化CDC DDL、真实数据库断电及连接故障（当前提交ACK丢失为故障注入、目标关闭为连接池关闭）、全量初始化提交ACK丢失的安全恢复（当前明确拒绝自动恢复）、持久化故障状态/Worker调度及容量/保留策略、单同步器跨进程互斥与并发初始化、完整身份/角色限制、可扩展服务端分页/游标和真实规模压测、反向CDC/epoch fencing/切换回滚协调器及管理页。原型replica角色可直接改合成业务列，不能当作生产防绕过证明；源SQLite fixture受信代码可访问原始连接，不等于覆盖正式所有写者。生产仍SQLite，P3-3B剩余与P3-3C-F、P3-4/5原主线继续；该原型先验证在线迁移合同，不提前安装生产捕获或开启真实双写。

## Owner最新范围收敛：全量迁移 + 手动切换（2026-11-28）
本节优先于之前在线双写及一键自动切换设计。此次升级重点回归统一数据库访问层和全业务兼容，避免为一次性切换建设常驻复制系统。
- [ ] M1 完成原P3-3B-F、P3-4/5剩余业务及双库验收；统一引擎选择，默认SQLite。原业务规则不重写。
- [ ] M2 全量迁移工具：固定结构映射及版本校验、分批COPY、类型/主外键/逐表内容摘要、ID和序列高水位、业务及投递事实、文件引用核对。可复用四表原型中的快照、类型编码、COPY和摘要思路，不要求启用其CDC触发器/复制角色/账本。隔离真实数据演练须另行授权及备份决定，测试耗时、容量、失败清理和重复执行；禁止用早期演练快照直接切换。
- [ ] M3 最终迁移维护窗口：暂停全部实际SQLite业务写者和调度/邮件外部动作，排空或核实未知提交；允许的只读访问视服务架构和实测而定。取得最终一致性快照，完整导入独立PG，校验通过。直到切换/放弃前SQLite保持停写。失败时不得开启目标业务，可核实后恢复原SQLite。
- [ ] M4 owner手动确认及统一引擎配置切换；提供最小预检、操作手册及受控重载命令，确保全部业务服务连接同一主库。先验证新主库读与健康，再恢复Worker/写入。生产切换单独批准，不能自动回退。
- [ ] M5 保留源SQLite；目标未产生新业务写入且无未知外部动作时可安全恢复源。PG开始写入后，原SQLite仅为历史恢复基线，不再实时同步；回切必须另外做离线反向迁移与一致性验收，或明确批准恢复范围，绝不直接覆盖新数据。不将常驻反向同步作为此次交付条件。

已实现的D2-D4四表原型25/25、审批PG300/300历史验收保留；无须删除代码或重做此前测试，不再扩大在线双写范围。当前修改仅为方案收敛，未改生产配置、未复制数据、未停机。

### P3-3B-2b-11 内部投递自测审批兼容（2026-11-28）
- [x] 复用原严格固定测试范围；仅在模块级整理原固定范围（非环境变量或可配置白名单），SQLite识别与已有例外保持不变。PG另要求明确本人邮箱/冻结身份与签名字段、原客户所属精确联系人邮箱、无DNC及明确核验失败；完整审批还必须通过现有身份/签名及业务门禁。
- [x] 三处PG自测未移植阻断改为共享证据判断。PG仅允许原自测缺失QEV缓存时的例外，已知invalid、临时投递冷却及已有风险结果继续拦截；首次开发国家/文案例外沿用原严格识别；未来北京时间计划必须大于2分钟，禁止立即发送，无真实发信。
- [x] 真PG新增14项（完整人工批准1、普通邮件/缺授权/CC/缺身份/错联系人/过去时间/带时区偏移拒绝7、DNC/invalid/冷却拒绝3、时间边界及禁止send-now3），累计314/314，原300项回归通过。隔离fixture通过patch替换专用自测范围，仅合成地址，无真实自测地址/客户数据写入，合成批准13封，实际发送0；临时PG清理。实际SMTP自测/调度/正式网关仍需后续完整验收，不等于已发送。
- [ ] SQLite定向回归43项：35通过，8项test_global_local_hours_policy因独立工作区缺少历史备份fixture，在setUp无法打开数据库，非断言失败；未复制正式数据，不标为全通过。既往扩大回归254/261不替代本次结果。私有详情先前工具受限、正式网关部署、其他业务写权限、完整端到端仍未完成。按最新全量迁移后手动切换方案继续，不开发双写，不发布生产。

### P3-3B-2b-12 隔离审批签名随机请求标识（2026-11-28）
- [x] 新增版本域分离的HMAC签名契约，绑定128位随机nonce、原method/path/body/actor/timestamp；隔离PG批准入口强制新契约，缺失、格式非法、篡改nonce及旧协议均拒绝。沿用原数据库签名指纹唯一账本与一次性授权事务；原SQLite签名函数、网关及发送路径不变。
- [x] 真PG全专项320/320（原314+6），同秒独立请求可区分，旧请求重放仍拒绝；同秒锁失败/未知提交/开关关闭后的新人工请求测试通过，不自动重试。合成批准13封，0生产行迁入、0真实批准写入/发送，临时PG停止删除。SQLite定向身份、统一网关及数据库访问29/29通过。上游TestClient弃用警告仍在。
- [ ] 仅隔离HTTP契约已完成，尚未接生产网关；正式网关需明确生成新nonce并剥离外部同名头，持久化账本过期清理、其他业务权限、私有详情（此前工具受限）及完整正式链路验收仍未完成。不关闭B-2b，不进入生产PG，不重启或修改生产数据；继续M1及后续全量迁移/手动切换，不扩大双写原型。

### P3-3B-2b-13 审批授权账本生命周期（2026-11-28）
- [x] 隔离版本V4：在原V3结构/权限验证之后建立独立归档表，记录DDL摘要及catalog摘要；重复安装无变化，未版本化归档表不接管。归档仅私有演练管理员可执行，业务角色及guard无直接归档表权限。
- [x] 使用数据库时间与原审批证据锁，按固定顺序原子分批归档超过7天的失效授权，保留actor、email_id、摘要、绑定与消费状态，将原UUID换为SHA256。单批1~1000条，失败回滚，无自动重试。不删除签名重放指纹，不修改业务记录；7天仅演练参数，并非已批准生产保留期限。
- [x] 真PG新增17项（安装重入、非法批量、结构/列权限/版本漂移、回滚、批次上限、重入、审计保存、有效/近期授权保留、重放指纹保留及角色隔离），累计337/337。合成批准13封，生产数据复制及真实批准写入0，临时实例清理。未修改SQLite业务实现，本轮未重跑SQLite回归。
- [ ] 生产归档保留期限、索引容量及调度需另行确定，未建立自动清理任务；签名指纹保留以避免重放，未实施自动删除。正式网关、审批内部写权限收敛及私有审核详情仍待完成，不关闭P3-3B，不发布生产。

### P3-3B-2b-14 真实网关代码与隔离PG审批联调（2026-11-28）
- [x] auth_gateway.create_app 新增显式隔离演练参数，必须CRM_TEST_MODE=1、多用户、私有临时身份fixture、进程内ASGI transport及显式合成凭据；不接受环境变量直接启用，不修改生产启动入口。仅登录/退出与原审批POST可达，禁止其他业务/令牌路由、Bearer、跨源POST及转发浏览器cookie。网关剥离客户端身份、签名及nonce头，使用已登录身份重新签名；单次转发，无自动重试或SQLite写入回退。
- [x] 使用真实网关登录、真实PG审批事务、合成用户及私有临时集群新增12组契约检查（登录/匿名、跨源、Bearer、无关路由、伪造身份及nonce、审批与防重放、跨员工、未知提交、会话撤销、非测试模式/非ASGI及身份路径边界）。累计PG专项349/349，合成批准14封；0真实行迁入、0生产批准写入、临时实例清理。
- [x] SQLite可复现身份/网关/登录后缀及访问层回归37/37；初次扩大运行40项中37通过、3个模块因独立分支缺少未纳入Git的test_multi_sales_native_gateway_e2e_m640依赖而无法导入，未将其计为通过；现有SQLite资源与TestClient弃用警告仍在。默认网关继续使用原签名协议，仅新增剥离外部nonce头。
- [ ] 此轮仍使用临时SQLite身份fixture验证实际网关代码，并非PG原生身份读取、正式生产网关接入或最终单主库切换；后续必须完成PG身份查询/会话版本校验、审批内部权限收敛、私有审核详情、完整端到端及缺失测试依赖。未合并生产、未重启、未启动持续双写，不关闭P3-3B。

### P3-3B-2b-15 PostgreSQL原生网关身份认证（2026-11-28）
- [x] 独立只读身份仓库与专用p3_identity_reader连接池：仅授权用户身份必要字段、邮箱所有者关系及别名查询所需列，不授予业务邮件读取、审批授权或用户修改权限。用户及Alex别名查询使用同一PG只读事务；拒绝错误角色，不接管生产身份凭据。
- [x] 隔离网关改用同一私有PG实例的身份仓库，显式拒绝SQLite身份路径、非演练模式与非匹配实例；保留原登录全称/短名/Alex别名、session_version检查和停用校验。身份库不可用返回503且不回退SQLite、不转发审批。原SQLite默认模式仍沿用原身份读取、原签名协议。
- [x] 原12组网关联调改为真实PG身份与审批同库验证，新增18组身份查询、角色隔离、短名/别名、错误密码、停用与不可用验证；显式禁止测试期间回退SQLite身份函数。PG累计367/367，合成批准14封，生产数据迁入与审批写入0，临时实例已清理。SQLite定向37/37；此前缺少旧测试依赖的3个模块仍未完成，现有资源及TestClient弃用警告仍在。
- [ ] 仅隔离审批网关原生身份链完成，不代表全业务身份/API令牌/员工管理路由完成PG适配；正式生产接入、飞行中签名与会话撤销的事务级关联、审批内部写权限收敛、私有审核详情及整体验收仍待完成。不关闭P3-3B，不重启生产，不启动双写。

### P3-3B-2b-16 审批附属写权限收敛（2026-11-28）
- [x] V5在V4之后安装：取消审批writer直接修改追踪rendered_hash、创建账号签名的权限；改为固定search_path的guard函数。必须持有当前事务绑定且未消费/未过期的授权、匹配员工及邮件、当前摘要、活跃所有者绑定及待审状态，不允许已排程/已发送/存在发送意图的稿件。追踪更新仅匹配旧摘要及归属；签名初始化仅限符合迁移元数据的Alex邮件、现有公司签名内容与目标账号，不接受任意内容。
- [x] 真实PG新增8组权限/授权绑定负向测试及3组权限/函数结构漂移测试，原跟踪修复和签名初始化及回滚测试全部通过；累计378/378，合成批准14封，154表结构映射，0生产数据迁入或审批写入，临时实例已清理。仅修改PG路径，本轮未重跑SQLite。
- [ ] 数据库函数约束票据和行级范围，业务语义、完整历史摘要证明与正常应用事务最终提交仍由原Python审批流程负责；尚未独立强制附属写入在提交时必须消费票据。附件凭证与审核挂起/恢复、审计写权限及飞行中会话撤销仍待收敛，私有审核详情和完整生产兼容验收未完成。不关闭P3-3B，不部署生产。此前缺失旧测试依赖的3个模块仍待补齐。
