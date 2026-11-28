# CRM 数据库性能治理实施与验收计划（2026-11-27）
状态：实施中。每阶段必须记录实际测试、commit、远程核验和部署证据；未通过不得标记完成。

## 基线与安全边界
主库约 2.51 GiB，WAL，161 表、367 索引；Worker runs 1144.83 MiB / 11399 行，steps 1190.35 MiB / 134334 行，两表约 90.7%。近期 run JSON 平均 150 KiB。
目标：消除重复 JSON，控制增长，保留完整业务事实和追溯能力；以实测决定 PostgreSQL 迁移。
禁止改变客户、任务、审批、发送、退信、额度归属及冻结洛可库；测试只使用虚构数据和 mock。生产迁移、批量更新、归档及 VACUUM 须按 AGENTS.md 先取得用户备份决定；不擅自复制生产库。归档不得提交 Git。发布遵循 graceful_release；核验 drain、健康与发送状态。

## P0-1 Worker 去重与精简
- [ ] 枚举 run/step JSON 消费者；新 run 仅保存元数据和步骤引用，step 保存完整结果，详情重建原 payload；旧格式兼容。
- [ ] 更新直接读取 run JSON 的业务消费者；保留异常、恢复证据、partial failure、跳过与 drain 语义；列表与详情分离，兼容现有接口。
- [ ] 合成数据验证内容等价、恢复证据、异常及存储字节下降；不截断关键审计。
## P0-2 生命周期
- [ ] 定义正常热数据30天、异常90天的建议策略；先核对所有历史读取窗口。长期保留运行摘要和业务审计；空转压缩不影响统计。
- [ ] dry-run 容量报告、可回读归档、逐条校验和、幂等重试、批量上限、失败不删源；独立授权开关。
## P0-3 历史归档与瘦身
- [ ] 合成库验证原文、hash、行数、外键、恢复、中断重跑与磁盘余量。
- [ ] 用户决定备份后才允许生产操作；仅处理终态旧记录，保留活动 run、读者所需窗口和摘要；前后核验业务不变量。
- [ ] 受控维护窗口回收空间（VACUUM 有额外空间和写锁要求，或离线切换）；integrity_check、foreign_key_check、服务健康、回滚；报告实际主库及归档大小。
## P0-4 连接及事务
- [ ] 清点实际生产连接、超时和锁；统一策略、短事务、网络调用不占写锁；仅幂等操作有限退避，禁止重试不明邮件发送。
## P1 高频查询与观测
- [ ] P1-1 高频 SQL/EXPLAIN、精确列、分页、owner+状态+时间索引；评估写入代价及统计信息维护。
- [ ] P1-2 员工/周期/事件汇总表增量更新，账本对账、时区、幂等、隔离和重建；正确后切换。
- [ ] P1-3 查询与事务 P95、BUSY/LOCKED、WAL、增长、空转告警；不记录敏感参数；先测基线再定阈值。
- [ ] P1-4 合成多员工、多进程压力测试：吞吐、P50/P95/P99、锁失败、状态一致性；无真实网络。
## P2 可迁移架构
- [ ] P2-1 版本化迁移账本、校验和、幂等、回滚测试；生产 schema 变更独立审批。
- [ ] P2-2 清点 PRAGMA/FTS/INSERT OR/rowid/日期函数/占位符，抽离访问契约，SQLite 回归。
- [ ] P2-3 PostgreSQL 隔离环境验证 schema、数据映射、唯一约束、事务隔离、队列锁、FTS、迁移对账及回滚；不自动迁生产。
## 交付门禁
按阶段完成代码、隔离测试、git diff/敏感检查、commit、push、远程 SHA 验证。无 schema 变更的安全阶段可独立发布；不得绕过备份决定。记录所有未完成项与阻塞。

## 首阶段验证记录（2026-11-27）
- [x] 运行结果引用编解码：保留 step 原文，按 run_id、step_index、名称和 SHA-256 精确核验；不匹配保留 inline；旧 JSON 可读；不改 schema。
- [x] 三条运行结束路径（正常、失败、排空）接入；更新旧跟进恢复与最近运行 API 的解码，新增兼容的 include_details=false 摘要选项（默认仍保留原详情契约）。
- [x] 初轮 55 项隔离回归通过；100 条真实终态 run 只读模拟全等价，15,528,697 -> 215,915 UTF-8 bytes（98.61%）；生产库无修改。
- [ ] 全部外部报表/旧脚本读者核验，生命周期归档与实际物理瘦身。不得在旧版本不支持引用时直接回滚写入代码；兼容解码必须保留，或经审批先无损展开引用。步骤记录不得独立删除、归档或变更而破坏已存在引用。
- 生产库归档/批量重写/VACUUM 等待用户明确备份选择。仅安全代码发布不触碰历史数据。

## 第二阶段准备与发布记录
- [x] 第一阶段源码提交 babf5f1，远程 SHA 一致；CRM 发布控制器 completed，旧 PID 58662 → 75603；4193 PID 26284 未变，健康检查 OK，自动化原偏好仍开启。存在受控重启期间短暂不可用，不宣称零停机。
- [x] 历史直接依赖审计：acquisition_commercial_feedback_v3 使用 120 天；acquisition_cohort_v3 与 prospect_inventory_v3 的来源/指纹判断没有固定历史窗口。因此30/90天建议不可直接执行。必须先迁移历史投影或提供归档等价读取，暂不移除任何 step。
- [x] server/orchestrator_log_history.py 只读分页预览；历史 run 原文 gzip + SHA256 回读校验、短事务 CAS 更新、失败回滚、重跑幂等，仅内存或临时测试库可执行写入。
- [x] 旧100条终态 run 预览：99条可去重，合计5881005 → 204919 bytes（仅符合条件的 JSON）；未写生产。
- [x] 10项隔离 codec/history 测试通过，涵盖原文回读、冲突回滚、保护生产、临时库 VACUUM 物理回收、integrity_check 和 foreign_key_check。
- [ ] 生产库全量批次预估、真实归档方案、备份选择、受控生产执行和瘦身；上线后的自然 run 仍待终态验证，不主动触发真实业务作为测试。
- [ ] P0-4 / P1 / P2 尚未开发；遵守原顺序，不以部分提交替代完成。

## 专项备份及生产去重执行门禁
- [x] 用户明确同意本次专项备份和继续实施。在线一致性备份已完成，2,698,915,840 bytes，quick_check OK，私有备份目录含 SHA-256 manifest。
- [x] 发布后首个自然完成 run 使用引用格式，JSON 2582 bytes。
- [x] 新增显式维护 CLI：核验备份文件 SHA、权限、终态 ID 截止点、WAL；100条以内事务，逐批归档原文，CAS 更新、幂等恢复；不删除 step 或任何业务记录。11项隔离回归通过。
- [ ] 执行全量历史去重；保留归档 preimage；统计实际处理条数及空间。先确认所有历史 run 可还原。
- [ ] 控制器排空 CRM 及 Hub 后在受控维护窗口回收主库空闲页，检查完整性和所有表行数；健康后释放 hold，不重启或切换旧备份覆盖新增业务。

### P0-2 安全补充：纯诊断快照无损压缩
- 仅对白名单 notification_cleanup、recalculate_today 的大 JSON 采用同库可逆压缩；直接 SQL 依赖的 daily_acquisition、general_task_worker 等步骤保持原始 JSON，不删记录、不截断字段。现有消费者审计：业务 SQL 读取 daily_acquisition 和 general_task_worker；运行编解码与管理员执行审计为详情读取入口，须全部兼容。
- 压缩格式含版本、原始长度和 SHA-256；无法解压或校验不符必须显式失败。小记录、不划算记录仍保持原格式。新旧读取兼容；原始 JSON 字符串完全还原。不得先发布压缩写入再发布兼容读取。
- 历史压缩仅针对备份截止点内终态步骤；批量 CAS、验证 run 引用可还原、失败回滚、归档原文。此为生命周期的第一步，外部长期归档和历史投影仍待完成；不能按固定天数删除直接 SQL 依赖的数据。
- [x] 白名单快照编解码、运行引用及管理员审计兼容、终态历史快照压缩工具；76项隔离回归（含真实代码路径的合成持久化、审计脱敏等价、活跃记录及直接 SQL 字段保护）通过。
- [x] 只读抽样各100条：notification_cleanup 3276352→655842 bytes（79.98%）；recalculate_today 3890114→1014670 bytes（73.92%）；原始 JSON 完全相等。
- [ ] 先发布兼容读取及新写入，再执行历史快照压缩；物理回收在本轮所有历史压缩完成后统一进行。
- [x] 备份截止 ORC-011400 内全量运行记录扫描11400条，11017条采用引用格式；原JSON 1190104175→23885438 bytes。
- [x] 两类诊断快照扫描22626条，19491条压缩；全部快照原JSON 464463978→112808761 bytes；134352条历史步骤和11400条运行总数不变；跨时间段200轮原文及步骤内容对照备份完全一致。
- [x] CRM 快照版本 0445e4f 已发布，PID 81620，Hub PID 26284 不变；源码远程一致。
- [x] 第一次物理回收在排空阶段超时，控制器安全 abort 并释放自己的 hold；未执行 VACUUM，运行中采购背调未被打断。增加无 hold 的有界自然空闲窗口等待，仅在空闲后排空；禁止强杀。

## 生产历史去重与物理瘦身验收（北京时间 2026-11-27 19:01）
- [x] P0-3 本次范围：备份、历史 run 去重、两类诊断快照压缩、归档原文、受控 VACUUM、恢复服务全部完成。备份保留，未覆盖线上新增数据。
- [x] 正式维护前后主库 2698915840→1183002624 bytes，减少56.17%（约1.41 GiB）；155张逻辑表行数、5张核心业务表内容指纹、schema 指纹、外键状态一致；foreign_key_check 0，quick_check OK，独立只读 integrity_check OK；WAL 模式保留，free pages 0。
- [x] 第二次维护捕捉到自然空闲；请求 4863893c8d2841e49f4d49b101a5c5f4 completed；19:00:32→19:01:27，未重启服务；CRM PID 81620 / Hub PID 26284 健康，hold 全部解除，自动化偏好仍开启。
- [x] 新快照存储自然运行已验证：压缩快照总数19493（历史19491加新运行2条）。
- [x] P0-1 核心存储去重/新写入/旧数据兼容已发布；summary 查询可选，原 API 默认详情契约保留。外部独立脚本兼容尚需盘点。
- [ ] P0-2 完整生命周期未收尾：30/90天不是可直接执行的删除规则，后续须迁移历史投影、验证全量查询、长期归档恢复和维护调度；不删除现有历史。
- [ ] P0-4 仅已处理本次维护锁竞争（有界重试）；生产连接与事务全路径治理尚未完成。P1-1～P1-4、P2-1～P2-3 保留未完成状态，后续逐阶段验收。

## P0-2 生命周期机制、冷归档原型和备份可恢复性
- [x] 冻结保留政策：所有运行/步骤元数据长期保留；仅两种已审计纯诊断快照 notification_cleanup、recalculate_today 纳入30天正常/90天异常分层；异常含 failed、stopped_after、步骤失败或错误；活跃/未完整终态/无效时间记录不动。daily_acquisition、general_task_worker 等直接SQL依赖全部原样保留，业务证据不清理。
- [x] server/orchestrator_log_lifecycle.py：统一候选规则、按步聚合只读容量评估、100条上限、CAS事务、原始 run 完整结果等价、错误回滚；Worker 每进程每日一次只读巡检（单独只读连接，1秒锁等待，查询进度中止保护；不自动改数据、不自动VACUUM）。
- [x] server/orchestrator_cold_store.py：实例数据库路径绑定、私有目录、内容寻址 gzip、SHA256、长度限制、原子发布和持久化后才允许引用；重复对象去重、缺失/篡改 fail closed；codec、运行详情、管理员审计、历史压缩兼容冷引用。
- [x] 标准备份 server/backup.py 支持引用还原成原压缩内联数据，先构建私有临时快照、quick_check、原子发布，再轮转；缺归档则失败，旧备份不动。测试恢复后的单一.db无需原归档目录。未触发真实生产备份。
- [x] 86项隔离回归通过，覆盖保留政策、同实例隔离、原文/运行引用还原、重复归档、缺失/损坏、失败回滚、备份还原及失败不轮转、只读巡检。
- [x] 生产只读预览：2491条、8581699 bytes（约8.18 MiB），notification_cleanup 1104条/3438080 bytes、recalculate_today 1387条/5143619 bytes；无冷引用。当前节省小，先部署读取兼容和巡检，不启用生产冷引用写入。
- [ ] 生产冷归档写入仍锁定临时测试库；正式启用前须核验所有独立备份、迁移、还原、外部报表脚本兼容（或按统一备份接口转换），单独确认专项批量操作备份决定。无自动删除、无归档对象GC；不得把旧备份覆盖新增业务。直接SQL证据迁移投影仍待单独验收。可在不启用外部引用情况下继续 P0-4。
- PostgreSQL 路线：P2 架构兼容及迁移演练为目标，不自动切换生产；待 P1 实测负载、P2 核对事务/数据/隔离/恢复后另行决定切换。
- [x] 兼容读取、备份原子发布和只读巡检版本 13d6b4c 已推送并生产发布（北京时间19:11:28，CRM 81620→90139；Hub 26284 不变；正常完成原有Worker再重启，健康和自动化偏好正常）。
- [x] 首次自然巡检返回 OperationalError，旧版仅记录异常类型，不能确定具体原因；业务Worker继续正常运行。只读复现同SQL冷读3.745s、热读0.328s；将预算从5s调整到15s，记录SQLite错误名，对BUSY/LOCKED/INTERRUPT最多两次、间隔5分钟的有界重试，非瞬态错误不重复；88项隔离回归通过。
- [x] 修正版独立只读连接直接验证生产数据库，2495条候选、8600111 bytes，2.666s成功；连续调用不重复扫描。冷引用数仍为0。未执行生产写入或新备份。
- [ ] 修正版发布需等待当前自然Worker结束，首次生产自动巡检成功仍需核验；不得以独立CLI成功冒充自然调度成功。

## P0-4 连接与事务治理：主干第一批（2026-11-27）
- [x] 代码盘点：712个Git已跟踪非测试Python文件AST解析成功；剩余原生connect 185处/103文件、直接with sqlite3.connect 77处/44文件、显式BEGIN IMMEDIATE 185处/98文件（第一批中途统计；包括离线、历史、模拟及现行路径，不等于全部是线上调用）。不能全局monkey patch或直接提高超时。
- [x] sqlite_connection_policy.py 明确 ro/rw/create、连接关闭责任、行工厂及外键配置、原有锁等待与隔离级别；只读连接不建库、不写数据，冻结库拒绝写，测试进程拒绝生产写；CRM 20秒、4193私有队列8秒、权限/证据查询原有5-6秒均保留，不改WAL/synchronous。
- [x] CRM get_conn、app 3处权限/会话/收件统计只读入口、company_runtime_scope、日志生命周期巡检、4193已投产的调度、账号运行池、SMTP/交接授权与物理审批核验、私有队列连接和5处显式写事务接入统一原语。with sqlite3.connect 不等于关闭连接，明确closing；不改变业务SQL、所有权/发件审批/SMTP一次性claim、不添加事务体或COMMIT重试。
- [x] Worker连接获取失败/关闭异常释放运行锁；外部工作步骤前要求协调连接没有未提交事务。子服务各自事务仍需独立审计，不能宣称全部AI/网络调用均已无锁。
- [x] 第一轮196项回归发现2个重复出现的Sent证明旧缺陷、1个测试导入路径错误；未修改基线0bb6364的隔离代码副本复现Sent同样失败（因远程基线仍有早期排除文件，缺失模块从原本地源码补充导入；不复制生产DB）。定位旧合成Sent MIME读取超出mock，修复为虚构MIME在mock内部完成摘要，保留真实精确匹配验证；独立commit 4ac326a。未发送真实邮件；初次旧测试有潜在非预期IMAP连接路径，不能断言当时没有网络尝试。纠正PYTHONPATH后readiness 6项通过。首次测试仍有其他未关闭连接ResourceWarning，后续应追踪分配栈，不将警告过滤当作问题已修复。
- [x] 最终204项隔离相关回归全部通过（63.602秒，CRM_TEST_MODE=1，项目和server PYTHONPATH；测试路径为合成数据/邮件）。包括锁冲突、运行锁释放、队列单次投递及不明结果不重放、员工权限隔离、Sent MIME签名、Hub切换及生命周期。web-push测试进程访问生产路径被原安全门拦截，未连接生产库。
- [ ] 仍需逐项分类剩余入口，覆盖真实登录/员工管理/其他业务写入及跨进程事务持锁测量；历史脚本/只读/模拟不盲目迁移；统一错误分类及有限幂等重试仅针对有明确事务边界的数据库操作。P0-4不标记全路径完成。
- [ ] 发布本批代码及上一阶段0bb6364巡检修复；确认无其他未提交改动，CRM及4193按已有控制器自然空闲排空，实际健康及自然巡检验收后追加记录。
- [x] 本批代码 commit d968f8b 及合成Sent隔离修复 4ac326a 已推送、远程SHA已核验；随后并行写信策略任务新增 9cb839f，包含本批祖先提交。自然空闲发布守卫检测HEAD变化后安全中止，未设置hold、未重启；CRM PID90139 / Hub PID26284 健康。不得将Git推送误记为生产发布。合并版本必须重新验收后才允许发布（含0bb6364巡检修复）。
- [x] 发布前只读诊断：主库约1.1GiB；19:22:19瞬时CRM fd37/SQLite相关18、Hub fd19/SQLite相关0；仅基线不代表泄漏已完全解决。最终AST 713文件、原生connect 186处/104文件（含统一策略自身）、direct-with 77处/44文件；剩余在线高频入口优先 sales_auth_context、router_self_mailbox_m678、router_staff_admin_m679、router_admin_mail_gate、router_admin_mailbox_m677、multi_sales_formal_channels；保留明确所有权与发送状态。

## P0-4 第二批及收尾验收（2026-11-27）
- [x] 员工登录、员工邮箱自助/管理员查询、邮件拦截审计、正式员工业务写事务、员工新增/暂停/恢复、客户归属转移统一连接策略；只读明确closing、写入仍保留审批和原事务语义。正式员工业务锁等待实际10秒不变。
- [x] 恢复员工登录：先只读核验并关闭连接、外部Keychain检查，再短事务复核管理员session_version和员工唯一邮箱/状态/session_version，拒绝并发变化；成功仍只启用登录。合成跨进程测试3项通过，凭据检查中另一进程获取写锁0.03–0.11ms，非生产延迟。
- [x] 签名测试原有预期与Git基线公司Logo统一规则冲突，修正测试为拒绝关闭Logo且保持原签名，允许直接编辑文字；不修改生产签名规则。
- [x] 合并版本377项回归全部通过（102.153s），包含上一批204项、员工/签名、写信策略和身份测试。原有web-push测试进程真实库访问被安全门拦截。测试使用临时库/模拟数据。
- [x] 下层邮箱注册表、私有队列状态与审计、投递核查、审批发现、私有控制库初始化均明确连接关闭。分配栈追踪实证定位m673队列初始化未关闭，修复且保留ATTACH双库原子事务、原有权限和禁发保护；synthetic runtime连接亦关闭。
- [x] 收件Worker租约及审计、首封生成的claim/finalize接入统一事务原语，网络/Provider入口前要求协调连接无事务；收件原设计先远程读再事务应用，保留游标、租约、签名和所有权检查。首封保留一次性claim、无重放规则。专项149项通过（90.702s）；队列初始化/审计/只读Worker56项通过（50.258s）。三组测试范围有交叉，不能累计为独立用例数量。
- [ ] 低频密码创建/轮换/初始化 router_login_password_m683 涉及Keychain与SQLite跨系统补偿，仍持写锁；不能简单移出外部调用导致竞争或失配。独立设计持久化操作意图、串行身份边界、补偿恢复测试后再重构；本批不改变密码安全行为。
- [ ] 其他历史/维护/模拟/在线模块剩余原生连接分类及全链路持锁实测仍待完成；ResourceWarning仍出现，已定位和修复部分，但不能声称全部泄漏解决。P0-4核心范围通过，完整范围保留未完成；后续P1-3/P1-4观测与压测需对长事务及连接数进行专项验证。
- [ ] 合并版本生产发布及自然巡检验收待记录。无生产Schema变更或批量数据修改，不额外备份。
- [x] e0a2483 已推送并受控双服务发布，2026-11-27北京时间19:34:10–19:34:51，CRM PID 90139→98272、Hub 26284→98252；两服务健康、hold解除、自动化开启。实际重启有访问中断，不宣称零停机。
- [x] 上一阶段生命周期修正版首次自然巡检成功：2509条/8664553 bytes，冷引用0、无自动apply；P0-2巡检发布验收通过，外部冷归档写入仍未启用。
- [x] 发布后首轮ORC-011407在signed inbound gate安全停止；Alex两个扫描流发布前最后成功19:14:43/45，已超过900秒阈值，非新事务保护报错。19:36四条扫描流自然恢复，独立只读audit healthy、无findings、签名4/4；ORC-011408通过收件/退信门槛进入背调。Alex旧进程长期未扫描的深层原因仍应单独审计，未改游标、未跳过安全门。
- [x] 第三批：客户录入Token、原生身份查询、通知已读、原始回复审查、发送/取消/回执证明、员工只读邮箱连接、密码操作共13个模块统一连接及关闭责任。密码创建和轮换保留跨Keychain补偿事务，未改变安全语义；不得把这项例外当作已解决外部持锁。
- [x] 第三批完整354项回归（105.575秒）通过；首轮120秒执行器超时未算通过。静态复盘713文件，统一连接调用64处/39文件，原生connect 141处/77文件（含policy及显式关闭），直接with sqlite3.connect 42处/19文件（原77处/44文件）。剩余模块：历史模拟/演练 m660/m664/m665/m666/m667/m668/m669、离线scheduler、schema release m650、step5 commission、跨进程恢复演练m762、历史归档/维护/修复与quota审计；只读commission m670、preflight m661等仍可能被运营接口调用。此为静态分类，不证明每个剩余调用已无泄漏。
- [ ] 第三批发布及完整自然业务回归待核验；全量连接生命周期及低频跨系统密码长事务仍需独立治理，后续压测必须检查真实并发持锁。P0-4不得宣称全路径无锁或零泄漏。
- [x] 第三批43188fa 已推送并受控发布：ORC-011408 19:43:54 自然完成，双服务19:43:56开始排空，19:44:17完成；CRM PID 98272→2040，Hub 98252→2017；健康、自动化、四条签名流最近成功记录、无hold、WAL均核验。主库仍约1.1GiB。此次维护窗口约21秒，有短暂访问中断。
- [x] P0-4 已实施的三批主干连接及事务治理均完成隔离回归、Git推送、生产发布；第二批后完整自然运行ORC-011408成功。第三批发布后尚未观察到完整终态自然运行，不能以服务健康替代该验收。
- [ ] 严格全路径验收剩余：低频跨系统密码写事务的持久化意图/补偿重构、其他原生连接生命周期和真实多进程锁延迟实测、仍出现的未关闭连接警告追踪。未获新生产schema迁移或批量修改授权，不自行执行。核心已上线但不宣称P0-4全路径100%完成，压力观测需继续保留。

## P1-1 高频列表、SQL与索引评估（2026-11-27）
- [x] 前置P0-4最后版本自然运行 ORC-011409 19:44:54–19:47:56 completed；核心发布后的终态已核验，低频跨系统事务和全量连接观测仍为明确遗留。
- [x] 生产只读基线：803潜客/2883潜客联系人/208匹配；1198客户、755事件、36入站邮件、704出站邮件（采样时刻）。正式员工原生列表而非旧全局API：500客户1009 SQL；300潜客1276 SQL。旧全局客户列表另有大字段及重复子查询，非当前员工前端正式路径，本批不改旧历史契约。
- [x] 原生客户列表批量聚合当页事件/回复；复用原权限谓词，正向IN集合匹配替代逐事件相关子查询（EXPLAIN由重复SCAN i/o变为LIST SUBQUERY）。不变更邮件来源证明、owner/渠道/人工私有权限、待办日期或计数定义。潜客摘要精确列、批量联系人/匹配/持久化分数，批量客户归属证明；详情仍保留完整证据。新增客户/潜客offset（按total夹紧，稳定id末级排序）；前端原默认limit/筛选口径保持，不改变工作台计数。分页未接入前端翻页控件，跨并发变更不是稳定快照。
- [x] 在同一生产只读事务中执行Git旧版和新代码，两个员工所有样本逐字段一致：500客户1009→11 SQL，5次中位541.70→14.73ms /715.43→10.58ms；100客户209→11，116.02→16.62ms /124.22→6.01ms；300潜客1276→7、3次中位22.42→7.60ms /20.60→4.16ms；200潜客852→7；3详情54→48（小样本耗时有波动）。非HTTP端到端、非并发P95。分页两段与同一整页一致。
- [x] 索引实查：Worker started_at,id已有索引；邮件状态与owner、客户owner筛选、潜客排序存在临时排序。合成90k行、20次中位候选评估：customers(owner_user_id,excluded,name,id) 2.028→0.031ms；email_outbox(sales_owner_user_id,status,updated_at DESC,id DESC) 1.536→0.023ms；prospect_candidates(review_priority DESC,total_score DESC,updated_at DESC,id DESC) 3.383→0.079ms，排序消失；三索引额外954页，合成3000插入后rollback中位9.69→15.46ms。候选与真实排序collation/过滤需按最终实际负载再核对，不把合成收益当生产收益。现阶段不新增生产索引、不ANALYZE/PRAGMA optimize写入、不改schema.sql；待P1-3/4观测证明需要后按备份审批实施。
- [x] 初批112项回归通过；最终147项隔离回归通过（58.874s），覆盖分页边界（超大offset）、权限、分数缺失、联系人聚合、原UI/原生API/审批及账号。未发真实邮件或触发真实AI。
- [ ] 本批生产发布、只读健康核验；后续前端分页及其他热点基于真实观测逐项优化。P1-1首批为无DDL收益，不宣称全SQL优化完成。
- [x] P1-1 d8a7dbe 已受控发布：19:58:50 CRM PID2040→7228，Hub PID2017不变；ORC-011410在19:58:08自然完成，健康/无hold。后续前端翻页及其他热点仍留待逐项测量。

## P1-2 工作台与额度：实时汇总第一批（2026-11-27）
- [x] 只读基线：正式员工workbench/task-overview/agent-queue、公司及员工审批额度、管理员额度用量；明确显示计数与准入计数的原有不同口径（保留）；不改变审批、发送、采购联系人或潜客规则。
- [x] approval_budget_service.pending_usage 两个渠道各一次按归属聚合；公司计数含未分配/无客户的历史记录，个人计数只包含有客户记录且归属匹配的记录；邮件原COALESCE(NULLIF(发送归属,''),当前客户归属)、held排除、sent/cancelled排除、WhatsApp原归属语义不变。配置在同一审批快照中只读一次，全部公司/个人/混合模式按现有caps计算。
- [x] 管理员用量：采购Provider按日期一次汇总公司/所有归属桶；沿用真实准入的同一outcome分类，保留录制归属优先、历史当前归属估算、不确定调用计费、已证明无调用不计费、未分配/停用账号差额。原实时采购准入保持独立账本查询供对账，未引入额外写入或跨请求缓存。
- [x] 工作台intake进度直接SQL条件聚合，不把全量研究行读入Python；任务总览复用完全相同的人工作业查询及日期分类，不再构造不用的全量工作台、回复和研究进度。保留北京日期前缀及未来7天边界。
- [x] SQLite read_snapshot：无调用方事务才启动短延迟读事务并释放，已有写事务绝不提前提交/回滚；公司和员工额度同一数据库快照核算。写入准入继续由原BEGIN IMMEDIATE保护、实时查询，不从持久化缓存授权。
- [x] 真实生产同一只读事务逐字段对比Git旧版和新代码（管理员as_of时间字段排除）：公司审批13→6 SQL、5次中位6.25→2.14ms；管理员用量42→13、44.48→24.82ms；两位员工审批9→5、3.15→4.24ms及9.51→3.11ms；任务总览8→4、13.55→6.25ms及23.79→8.40ms。workbench/agent queue耗时有波动，不宣称普遍加速；原账本、个人/公司/历史用量对账一致。此为已有读事务内测量，独立请求还有BEGIN/ROLLBACK，非并发P95。
- [x] 新增6项合成测试：2→32员工查询次数不增长、未归属/孤儿/held/混合模式、事务回滚/并发提交/配置切换即时生效、WAL读快照一致、调用方事务归属、跨日Provider计费及历史归属。初轮107项中两项获客分类断言失败，Git基线d8a7dbe独立归档源码复现相同失败（缺失历史排除模块仅从本地源码导入）；旧sales@样本与现行禁止sales转介规则冲突。修正为procurement@合法渠道，增加sales@不进入类别复核且保留研究证据的测试；不修改实际准入逻辑。最终151项隔离回归全部通过（46.215s），包含预算、采购研究、潜客连续性、员工权限/UI、分页与工作台。
- [ ] 原P1-2持久化增量汇总表暂不实施生产Schema变更：目前统计查询10–45ms量级，无足够收益证明；优先实时汇总，无新持久化副本。若P1-3/4证实需要，设计按数据库实例/员工/业务日期/指标及规则版本为键的增量投影；来源ID+版本去重、状态变化前后差量、事务内维护、缺归属单列、原始账本仍为准；重建在隔离库比对每个桶，双读差异告警，非零差异回退原读，只有独立备份决定/迁移审批后可部署。审批与发送准入不得依赖异步汇总。
- [ ] 本批发布及生产自然运行验收；P1-2实时预聚合第一批完成，不宣称持久化物化表/跨进程增量已部署。
- [x] P1-2代码9cce110已提交并推送main，远程SHA核验一致（同时包含此前独立登录提示提交552b592，其余并行改动未纳入本批）。生产发布守卫在自然空闲等待中检测server/auth_gateway.py及server/sales_auth_context.py存在并行未提交改动，于北京时间20:04前后安全中止；未设置hold、未重启。CRM PID7228、Hub PID2017健康。P1-2尚未上线，合并版本需要重新测试后才能发布；不替其他任务提交或回退其源码。

## P1-3 数据库性能观测与告警第一批（2026-11-27）
- [x] 前置审计：P1-2 9cce110仍未上线（生产CRM PID7228、Hub PID2017）；本批包含后续登录别名/Provider/UI合并提交，相关回归覆盖。ORC-011411 在 general_task_worker 真实出现 database is locked，后续 ORC-011412 于20:15:06 completed。主库约1.1GiB、WAL采样约2.3MiB；P1-1/2实际只读耗时作为临时阈值参考，不将单点视为全天基线。
- [x] sqlite_performance_monitor.py 接入统一连接factory和正式员工只读入口；CRM/4193真实服务各自启动独立分钟采样线程，测试和CLI不自动启动；CRM_DB_METRICS=0可关闭。固定直方图P50/P95/P99上界、操作次数、错误/BUSY/LOCKED、begin_write耗时、事务时长/活跃事务年龄、连接数、未close即GC计数；慢操作>=250ms仅静态server文件名/行号，限32细分桶及固定other桶。无SQL、参数、客户/邮件、全路径、账号或完整堆栈。事务时长从观测到in_transaction转换计算，非实际精确写锁时长；cursor迭代、原生直接connect及脚本内部分事务未覆盖，不可宣称全库精确P95。
- [x] 每分钟stat数据库/WAL、剩余磁盘、文件增长速率，不做checkpoint、ANALYZE、VACUUM或schema变更；4193 launchd stdout为/dev/null，改为server/data/sqlite_performance/{crm,hub}.log固定角色轮转文件，目录0700、拒绝符号链接、单服务2MiB×4份，总约16MiB；不提交Git。scripts/sqlite_perf_report.py 只读取最近有界日志。当前单进程服务；多个同角色进程前必须调整写入分离。
- [x] 预警：实际BUSY/LOCKED、观察到事务>=10s（可能是读事务）、单库WAL>=128MiB、磁盘<2GiB、容量采样失败；慢查询连续3窗每窗>=100次且>5%超过500ms；文件增长连续3窗>=16MiB/分钟。初始工程阈值待自然基线调整；仅告警，不自动重试、停止任务或修复业务状态。CRM现有notification_cleanup去重消费近10分钟告警，缺失/超过180s样本不解警，启动后不足10分钟不自动解警，沿用仅管理员系统通知/push范围。Hub告警在独立日志，不冒充CRM进程数据；空转沿用现有scheduler_incident/state_invariant watchdog，尚未增加跨进程汇总/送达验证。
- [x] 隔离监控开销5次中位：10000内存库SELECT+fetchone 13.81→97.02ms，额外8.32微秒/次；强制开启观测的46项业务/连接测试通过（4940次操作）。初批278项、登录/Provider合并43项、后续316项最终组合回归通过（67.826s）；末次仅修改轮转落盘，9项最终监控测试通过（0.048s），隔离采样线程文件和reader实证成功。测试有重叠，不累计独立数量。原有web-push测试尝试真实库被安全门阻断，未实际连接或发送；不以模拟成功替代线上推送验收。
- [ ] 生产发布两服务、P1-2合并部署验收、自然采样至少CRM/Hub各一窗；持续运行基线、精确持锁和未统一原生连接的覆盖率、真实告警送达及慢查询/增长阈值调优仍待验证。未经独立备份决定，不新建生产表或批量修改。
- [x] P1-3源码efa650d提交并推送，远程SHA核验一致。自然空闲发布等待180秒超时（ORC-011413正在intake_research），控制器明确返回No idle window; services were not held。未执行重启、未设置维护锁；P1-2/P1-3仍待合并生产发布及采样验收，不能标记已上线。

## P1-4 合成多员工/多进程数据库压力验收（2026-11-27）
- [x] 建立 scripts/db_concurrency_benchmark.py 可复现实验：Mac 8逻辑核/16GiB内存；每次全新私有临时目录，初始化真实CRM schema及合成用户/客户/私有事件（每员工60客户，20人=1200客户），两份独立合成v2邮件队列，每份30个scheduled fixture；不复制生产数据库，不接受外部DB路径，CRM_TEST_MODE=1、显式临时CRM_DB、子进程阻断常见socket连接/DNS入口，不启动真实服务或执行AI/SMTP/IMAP。使用spawn独立进程同步开始，实际 scoped customers/approval_budget.check/queue.claim_due+finalize/SQLite monitor；写入和挂起为合成fixture事务，不是完整HTTP审批/发送链，预置队列不测试签名enqueue。队列模拟不确定投递而不是成功发送；结束清理所有临时库。
- [x] 2/5/10/20员工各加4Worker，每进程60次闭环操作，生产20s写锁等待，含拒绝/空队列轮询；吞吐分别509.71/562.14/569.13/565.43 ops/s，操作数360/540/840/1440，客户60条列表P95 5.43/5.62/6.59/6.63ms，审批P50 5.03/5.64/6.48/7.82ms，P95 42.95/121.68/123.88/455.45ms，P99 205.41/360.64/359.63/1171.84ms，锁失败0、计数/权限/一次性领取全部通过。单次测试，非生产HTTP SLA；吞吐计数不含尾部额外排空领取，时间含排空，实际负载非每次审批均写入。
- [x] 20员工+4Worker，公司共享额度模式1440次操作，551.86 ops/s，审批P95/P99 455.32/1172.36ms，恰好允许4条待审而非80条，516次正常额度拒绝；60个队列任务一次性领取。20员工个人模式恰好80条（每人4）。两种均零锁失败、无跨员工私有事件泄漏、quick_check及主库foreign_key_check通过。
- [x] 20+4、7200次短时扩展（300次/进程）：12.81s、562.17 ops/s，4000列表P95/P99 8.02/11.68ms，2600审批P95/P99 465.82/1621.58ms，最大5410.47ms，600队列轮询P95/P99 6.06/8.98ms，零锁失败，80待审/2520正常拒绝、60次唯一领取。观测事务最大44.86ms，审批长尾主要为竞争等待及调度，不能把所有耗时等同于写锁。
- [x] 2s严格等待压力（非生产策略）：首轮2/5/10员工通过，20+4出现2次审批BUSY/520次审批尝试（0.385%），仍只允许80草稿，60个唯一领取；初版断言因锁失败正确退出非零，保留失败结果。后续改为区分数据不变量和锁失败，20+4复测0失败，审批P95/P99 455.70/1287.00ms、max2002.82ms，说明竞争长尾具有波动，禁止用延长超时消除证据。
- [x] 持续真实写入/模拟人工挂起循环（--recycle）：20+4，每进程600次，14400次操作/24.71s/582.65 ops/s；8000列表P95/P99 7.40/9.38ms；3200审批P95/P99 456.00/1464.82ms（max3219.82ms）；2000挂起P95/P99 461.48/1788.53ms；1200队列轮询P95/P99 3.90/5.63ms。实际2073条新草稿-1993条挂起=80待审，1127次正常额度拒绝，60个一次性领取终态delivery_unknown/attempt_count=1；0锁失败、0观测未关闭连接/GC，最大观测事务35.99ms，主库WAL采样峰值5187112字节、关闭后0。较普通压测更强写负载，但只有约25秒，不是全天耐久测试。尾部队列排空计数不计入操作吞吐。
- [x] 实际跨进程故障注入：独立进程持写锁并未提交修改，200ms等待策略实测BUSY 210.93ms（首轮223.30ms），WAL读取2.41ms（首轮2.74ms）且无脏读；超时连接未开启事务、未产生草稿、原写事务回滚、正确归属可重新独立准入/错误归属拒绝。4进程实际inbound._acquire同一租约仅1胜、3 already_running，过期/错误token不能释放现有租约，正确token释放成功。仅在临时库忽略生产维护标记。最后版本2+2小样本、2+4 recycle与故障专项复测全部通过；压测脚本不修改生产业务代码。
- [x] 结论：当前2员工规模下短事务/只读分页明显足够，20员工场景单写者长尾显著，未来更高写并发及多实例部署适合评估PostgreSQL；不因合成P95或单次BUSY立即迁生产，不扩大20s超时、不自动重试邮件。建议生产观测重点为begin_write等待、general_task_worker锁错误、长期持锁Keychain事务；按业务需求制定并发SLA与实测阈值。P2继续版本化schema、访问层解耦、独立PostgreSQL同负载对比与迁移对账。
- [ ] P1-4核心合成压测验收通过，长期耐久/完整HTTP并发与生产P1-3基线尚未完成；本次未触碰生产schema/批量数据，无新增备份。P1-2/3先前部署未完成，需在自然空闲窗口合并发布并验证两服务真实监控样本。
- [x] P1-4脚本及数据验收提交0216655，远程SHA一致。合并P1-2/3生产发布成功：ORC-011414 20:36:25自然完成（general_task_worker耗时242.57秒，原因未证实）；双服务20:36:25–20:36:39受控重启，CRM 7228→22090、Hub 2017→22069，健康检查通过、无维护锁、自动化开启、四条签名扫描流保有成功记录，主库WAL、约1.1GiB。存在约15秒维护窗口及短暂访问中断，不宣称零停机。
- [x] P1-3生产双采样首窗真实落盘：Hub PID22069 20:37:25，CRM PID22090 20:37:30，各约60秒；CRM观察107219次execute/fetch等操作（含启动期，不是HTTP次数）、execute P95桶上界0.5ms、BUSY/LOCKED合计1、未close即GC 0、打开连接2；Hub主库404次、两个私有队列334次、锁错误0、打开连接0。主库1186525184 bytes、WAL510912 bytes；两私有队列2977792 bytes、WAL0。首窗即发现crm:lock_error，说明监控生效但不能据此定位根因或证明全天稳定。日志保存在0700目录，不提交Git。管理员告警实际送达及长期基线仍待验收。
- [ ] P1-2合并版本已上线、此前只读账本对账/隔离回归通过；发布后完整自然运行与真实通知终态仍待观察。P1-4合成核心验收完成；完整HTTP、长期耐久与基于生产基线的优化保留后续。下一阶段P2-1版本化迁移机制仅在合成库开发测试，生产迁移须独立备份决定。

## P2-1 Schema 版本管理（2026-11-27）
- [x] 生产只读审计：160表（含FTS影子表）、186显式索引、9触发器、0视图，user_version=0，无统一ledger；传统WANTED/EXPECTED_TABLES缺项均0（不等价于全量schema完整）。生产结构SHA-256 2b16fbfd24ed6e91db16770c7d6840912bf21a2d990f76c03c4fda353eab070c。历史邮件追踪两份SQL的11对象catalog定义逐一精确匹配生产；仅结构证据，不冒称历史执行已受版本管理。全新init_db合成库98表/169显式索引/5触发器，重放后106表/172索引，与生产结构有差异，P2-2需核对runtime/历史表、FTS及回填。
- [x] server/schema_version_manager.py：version 0观测基线与后续实际迁移记录分开；固定注册表JSON、版本连续/唯一、文件字节SHA-256和版本/名称绑定校验、schema前后hash链、计划hash；BEGIN IMMEDIATE后二次核验，整批DDL及ledger原子提交，quick_check及FK校验，不自动重试。支持CREATE TABLE/INDEX和简单ADD COLUMN，拒绝任意业务DML、破坏性DDL、CTAS、ATTACH、PRAGMA、事务控制、未跟踪的已有对象；注册表和ledger防误变更，不声称抵御有权限管理员篡改。当前执行器仅私有全新临时fixture、CRM_TEST_MODE=1，拒绝生产/非私有/符号链接/共享inode；无生产apply入口。
- [x] server/migrations/versioned_registry.json：真实只读基线审计与历史重放文件校验和；production_migrations为空，不将两份历史脚本列为生产pending。scripts/schema_migration_audit.py audit/rehearse：前者mode=ro/query_only/一致性读，不创建库；后者全新隔离库回滚预演、应用、重复幂等、合成业务行不变。旧migrate.py --check真实只读，缺失路径不创建，旧广谱CLI生产写入明确拒绝，开发库保留原行为。
- [x] 两份实际历史文件隔离重放版本1/2，预演与提交同结构hash 6398bdc2e11840596f6f276e35da3e7b850e7b4d3e02ac0ebfefdb8d8fe29fce，重复应用0版本；生产11/11结构对应。初轮12专项、88合并通过；新增真实子进程强制退出后原子恢复及生产CLI拒绝测试，首轮90项因测试夹具未传timeout失败，修正后最终90/90通过(14.647s)，含15新增版本管理测试、旧schema/迁移/连接回归。双进程竞争同一计划仅一成功，脚本篡改/漂移/旧计划/已有对象拒绝，批次失败保留原schema/ledger，WAL进程退出无半迁移；全为合成库。
- [x] docs/SCHEMA_MIGRATION_RUNBOOK.md 记录命令、版本契约、失败回滚及生产启用门禁；不新建生产表、不新增备份、不触发真实业务。生产启动legacy init_db/ensure_schema及回填仍保留，未自动切换verify-only。工具不属于服务运行路径，无需重启；当前CRM22090/Hub22069健康。下一阶段P2-2完整方言/访问层审计；P2-3隔离PG对比。
- [ ] 生产版本账本安装、完整旧启动/懒迁移接管、复杂回填/FTS/DDL支持、已提交生产迁移的恢复演练：独立审计并向owner说明具体风险及备份决定后实施；不能跳过legacy init_db导致缺失初始化，不得把隔离回归等同生产迁移完成。核心版本管理及回滚机制已交付。

## P2-2 数据库访问层解耦首批（2026-11-27）
- [x] 静态审计 scripts/database_portability_audit.py：改造前715跟踪非test Python，qmark候选4526/485文件、PRAGMA257/137、BEGIN IMMEDIATE173/93、catalog125/77、INSERT OR60/40、UPSERT54/40、rowid9/8、日期23/16、JSON42/18、NOCASE5/3、GLOB3/2、group_concat10/3。AST字符串候选而非完整SQL解析/运行频次；不盲目替换。
- [x] 生产只读catalog与独立init_db合成库差异：154普通+1虚表+5shadow vs92普通+同FTS结构，生产额外62普通表/17显式索引/4触发器，共有265对象原SQL相同、7定义不同（contacts、crm_integration_tokens、crm_prospect_research_snapshots、customers、email_outbox、idx_crm_prospect_research_candidate、provider_call_audit）。脚本输出差异对象名，未读/复制生产业务记录。raw SQL差异待语义对账，不随意删除历史表，不直接搬运FTS影子数据。
- [x] database_access.py 集中显式命名参数绑定/候选PG SQL、SQLite catalog/main文件身份、读快照/审批写边界、待审count/group、inbound租约条件领取、私有队列scheduled/immediate一次性CAS、原业务编号查询、客户NOCASE/date验证、审批历史rowid查询；员工工作台12处catalog调用抽离、5个布尔SUM改标准CASE。实际执行只用SQLite，保留原权限、状态、提交和外部工作边界；IdGen并非无锁全局分配器，不宣称已解决PG主键并发。sqlite_search_repository.py隔离原FTS SQL，保留CJK、snippet、作者隔离、索引重建和原提交语义；不提供静默PG或SQLite回退。
- [x] 新增6专项测试（命名绑定、标识符、回滚、租约过期、队列CAS、CJK与私有作者）；114项初批、112项后续回归均通过。扩大291项首次有1项旧签名夹具失败，Git基线5fbb63b独立归档重现，旧测试要求关闭公司Logo与当前规则冲突；仅改夹具启用Logo并添加拒绝关闭断言，未修改签名生产规则。最终291/291回归全部通过(76.096s)，包含入站、队列、权限、迁移、额度、列表、时间线。测试组重叠不累加。生产同一只读事务两个员工的公司/个人额度、客户4种排序（100条）、工作台、任务总览、Agent队列、审批列表逐字段相等。
- [x] P1-4复测：5员工+4Worker 540操作/1.32s，零BUSY/LOCKED，20草稿上限/60唯一领取，连接0/GC0，WAL关闭后0；故障注入200ms超时实测218.16ms，WAL读取4.43ms，4租约竞争仅1胜，旧token不能释放、错误owner拒绝。均合成，无网络/真实邮件。
- [x] docs/DATABASE_PORTABILITY_CONTRACT.md 记录PG隔离验证门槛：共享额度同锁域、队列SKIP LOCKED与明确ID语义、事务及异常、NULL/类型/排序/日期/rowid、原子编号、JSON/FTS/DDL及完整对象对账。PG模板未运行，未改变生产引擎/schema，未复制生产数据，未新增备份。
- [ ] P2-2核心首批完成；剩余大量原始SQL、连接类型、隐式runtime DDL、全量schema差异及真实PG驱动尚未迁移。P2-3首先隔离验证已抽离契约，再逐模块完成剩余适配，不能声称全部兼容。生产发布及自然终态待验收。

## P2-3 真实 PostgreSQL 隔离验证（2026-11-27）
- [x] P2-2 6112956上轮发布自然空闲等待240秒超时，未设置hold/重启，ORC-011418后自然完成21:05:48。PG开发期间生产SQLite保持原服务，ORC-011419 21:13:52自然完成。
- [x] Mac真实PG17.12官方源码SHA-256核验，私有临时目录编译（-j2，without-icu/readline/zlib），独立venv psycopg3.2.12；brew dry-run会升级8依赖故不全局安装。仅私有Unix socket、无TCP监听、独立fixture数据库/角色及路径身份校验；临时cluster成功stop并清理，不自动启动或迁移生产，不复制业务数据。
- [x] scripts/postgres_catalog_shape.py 生产schema-only映射154普通表/1901列/182PK列，逐项核验PG实际结构；213/226普通索引含40唯一（列顺序、ASC/DESC、有效/唯一）、218/218外键（列、动作、validated）、329/342字面量默认值实际创建。空表候选不是业务等价。仍有13特殊索引、13表达式默认值、11自增表、9触发器、CHECK完整映射、137未显式NOT NULL的PK列实际值审计、FTS/rowid/日期/类型/运行时DDL。
- [x] server/postgres_rehearsal_adapter.py 与 scripts/postgres_isolated_rehearsal.py：真正PG驱动、隔离连接、显式事务及Row契约、共享额度锁域、原子租约、按mailbox角色队列一次性领取；核心8表/队列合成迁移按PK记录数和SHA逐行对账（20员工2467行），重复键/FK错误rollback、NULL/CJK/引号/64位/无效JSON及日期保真。实际PG lock_timeout约201–203ms SQLSTATE55P03、4租约仅1胜、旧token拒绝、immediate明确ID不跳过锁/提交后不重领、repeatable-read快照、跨角色读拒绝。初始FTS默认分词漏292/1010，显式token候选8查询命中等价，snippet/全语义仍未完成。
- [x] 2/5/10/20员工+4Worker同合成简化负载（持久独立连接，非完整P1-4 API）：首轮吞吐SQLite11658/7062/5167/3670 vs PG3161/3455/3599/3510 ops/s；20共享2318 vs3881。20个人审批P99 202.405→32.653ms；7200次个人119.888→33.689ms（吞吐5158→3918），共享140.945→59.333ms；14400次持续写入+挂起SQLite2077-1997=80、PG2063-1983=80；60唯一领取，吞吐4196.27→4039.69、审批P99 146.507→29.746ms、max1787.325→220.183；挂起P99 193.714→29.658ms。零超限/重复领取，测试均正常结束。最终带历史数据完整规模矩阵及索引/FK元数据2+4短样本复验通过。短时单次波动，不夸大全部性能提升，不是全量生产耐久。
- [x] docs/POSTGRESQL_REHEARSAL_RUNBOOK.md 固化复现命令、实测数据、完整迁移阻断清单；不新增生产备份、不改schema、不引入生产PG驱动或运行路径。
- [ ] P2-3核心实证完成；完整生产兼容、实际业务数据全量迁移、回切演练、权限认证、长期基线和全业务测试仍未完成，生产继续SQLite。后续须逐项完成剩余适配及明确owner备份/迁移审批，不能直接切换。
- [x] P2-2合并SQLite代码已受控发布：源版本8788d7c，ORC-011419 21:13:52自然完成；发布21:15:53–21:16:31，CRM PID22090→41441、Hub PID22069→41415，两服务健康、无hold/draining；约38秒维护窗口，不宣称零停机。21:16:42只读审计4条Alex/Iris收件签名流健康（最后记录早于本次重启，尚非重启后完整扫描/Worker终态），SQLite journal=wal。临时PG cluster无残留目录/进程；未启用PG生产服务。P2-2首批已上线，P2-3核心隔离实证通过，完整PG切换仍未授权/未完成。

## P3 PostgreSQL 全业务兼容与生产迁移准备（2026-11-27）
- [x] 建立P3-1至P3-7实施路线 docs/POSTGRESQL_P3_IMPLEMENTATION.md，P3-1首批实际PG验证：154表/1901列/182PK，226非PK索引、218外键、342默认值、11identity、67CHECK，9源触发器契约映射6目标触发器及任务互斥账本。只读源触发器digest守卫；禁止任意源DDL透传。20轮真实双事务跨渠道竞争各仅1胜，终态/删除释放、跳过插入无孤儿、回滚及人工保护、事件快照通过。序列seed保留删除后的高水位，PG回滚空号差异明确。
- [x] 生产只读聚合扫描154/154表、最终319048行，类型/必填及PK NULL/NUL/REAL范围精度异常0；11有效序列，另一次FK检查0。无实际生产数据复制。24单元测试及真实PG隔离专项通过，PG cluster停止清理。
- [ ] 仍需完整语义、最小权限角色/互斥账本保护、已有数据占用种子、全量SQL/业务链路、全文检索与实际UTF8/日期/JSON、长时耐久、全量迁移和回切验证；P3-2下一阶段。本阶段生产SQLite不变，无生产Schema变更、无额外备份、无服务重启。

## P3-2 真实PG运行时与权限核心验收（2026-11-27）
- [x] 独立driver_env增加psycopg-pool3.2.8；server/postgres_runtime_pool.py固定角色/Schema、有限池/等待队列、READ COMMITTED写、REPEATABLE READ READ ONLY读、DISCARD ALL归还、断线丢弃及错误分类。生产venv/连接配置不变；无自动事务重放。
- [x] 实际5 SCRAM登录、3 NOLOGIN definer及RLS，36项拒绝、个人8/公司4配额准入、配置锁域一致、跨渠道1胜、两邮箱4唯一领取。禁止篡改内部账本/配置/直接outbox、关闭trigger/RLS/TRUNCATE/跨账户。缩小fixture非完整生产权限。
- [x] 实际55P03/57014/40P01/40001，池饱和、会话清理、快照、回滚、提交前backend断开保守commit_unknown，独立对账不重放。初轮队列上限8拒绝，复测仅测试等待12，20并发/600操作/0.328s/4连接/P95 14.327ms/P99 16.402ms/0错误、20最终待审。真实PG P3-1专项+24单元回归通过，临时cluster清理。
- [ ] P3-2核心隔离验收完成；P3-3真实CRM业务全路径接入及身份/签名/权限矩阵、真实ACK丢失与长期负载留P3-5。详见docs/POSTGRESQL_P3_IMPLEMENTATION.md。未触碰生产Schema或数据、未重启、未新增备份、不得切换PG。

## P3-3A 原生业务双库适配首批（2026-11-28）
- [x] crm_business_repository.py；原版/正式客户联系人报价及人工任务等8个写操作共享真实业务函数，目录/报价/产品3个读接口共用仓储；审计记录构造共用。SQLite现有生产入口保留；PG显式隔离角色和方言，无隐式fallback。
- [x] 真实PG完整154表候选schema和SQLite init_db合成fixture：8写3读结果、选定业务字段及审计对账，4业务拒绝、身份冒用拒绝、5数据库权限负例、回滚、12并发ID、客户归属转移串行化通过；126/126单元及SQLite原生API回归，生产只读两员工目录/报价/产品新旧结果一致，临时PG清理。
- [ ] P3-3A首批核心通过；P3-3仍有B-F业务链、真实权限矩阵/审计完整性与编号写入门禁、客户详情/时间线等。详见docs/POSTGRESQL_P3_IMPLEMENTATION.md。未改变生产Schema、无真实PG连接、无额外备份；代码发布待安全窗口及健康验收。

## P3-3B-1 真实审批额度和草稿持久化（2026-11-28）
- [x] approval_repository显式双库、真实审批服务判定共享、配置v5规范及历史复用；PG配置/占用共同锁、RR快照及事务xid防旧锁，原SQLite入口保留。真实PG154表合成152完整结果、3草稿列/哈希、4挂起CAS、公司24准入5拒19、个人24准入9拒15且各9、回滚和权限6拒绝，生产只读110结果一致；email仍每员工25。
- [x] 原跟进/回复/WA写入及native hold共享固定SQL；旧版恢复待审缺可选台账问题改共用原安全helper，新增精确台账回归。377/377最终回归通过(66.311s)，PG隔离cluster清理。无真实数据/网络/备份/生产schema变更。
- [ ] B-2审批列表、手动草稿、实际批准/撤销、邮箱签名冻结、原线程及恢复授权、真实权限与业务准入防绕过待完成；PG本次仅持久化契约及真实额度逻辑，不宣称全审批链完成。详见P3实施文档。A+B-1待安全发布。

## P3-3B-2a 手工草稿及邮箱身份/撤销批准（2026-11-28）
- [x] M688实际手工草稿/邮箱身份及签名共享仓储，154表真实PG两独立登录合成数据，23列/返回/hash/审计一致、跨旧owner查重、并发1胜、身份/签名/邮箱/收件人权限拒绝；撤销审批共享真实业务函数及受控PG definer，交接/即时/他人拒绝、回滚/幂等及审计对账。原SQLite批准CAS抽取，不授PG批准权限。
- [x] B-1 PG专项复验、生产只读56结果一致；初轮M656旧测试fixture与诊断代码修复，专项通过。未修改生产业务规则；无真实数据、外部发送、生产schema变更、备份。
- [ ] B-2仍需全套人审门禁、恢复/审核投影、admin身份、完整受控授权；A+B-1+B-2a暂不发布，ORC-011497/011498签名收件异常，Alex两流约25分钟未更新、Iris健康，HTTP健康不代表全流程健康。待真实收件恢复并确认自然Worker后发布。详见P3文档。
- [x] 最终414/414回归通过（71.713s）。本批仍无生产发布。

## P3-3B-2b-1 审批证据读取（2026-11-28）
- [x] QEV缓存/历史/临时退信、原线程（含旧Alex）、官网询盘及当地工作时间、恢复待审资格显式双库仓储/真实原规则复用。PG仅隔离受信任只读RR服务，必需表缺失拒绝，名片风险证据及owner-test未迁场景fail closed。
- [x] 真实154表PG合成81/81（76业务对账+5权限/缺表），生产SQLite只读245/245一致，最终507/507回归通过(82.441s)，无生产写/真实发送/新增备份，临时PG清理。详见P3实施文档。
- [ ] B-2b尚需完整批准其余规则、附件/追踪/名片证据、实际批准与恢复写入及统一锁/授权、审核投影。Alex签名收件仍异常，生产发布暂缓，未更改生产服务。
# Today prospect result-only read model (2026-11-28)

- Today calls GET /api/daily-acquisition/today-results only for its prospect card.
- The new endpoint reads stored candidate states and persisted mail outcomes. It makes six SQL statements on the measured production snapshot, without evidence evaluation, AI, QEV, promotion preflight, history audit, external lookups, or mutations.
- Candidate counts are company-shared. Personal promoted customer counts require current ownership; mail counts additionally require recorded sales ownership and mailbox provenance. Active approval counts exclude held drafts. The three mail stages count distinct customers and can overlap. Sent means attempted, not delivered.
- Today shows current stored status rather than claiming a fresh qualification assessment. The 14-day period is the current Beijing calendar day and preceding 13 days.
- Detailed engine diagnostics and human commercial-review controls moved from Today to Prospect Workbench and load only when explicitly requested. The existing full/compact workbench endpoints and qualification/promotion safeguards remain unchanged.
- Read-only production measurements: Alex 9.98/2.73/2.64 ms; Iris 2.25/2.13/2.12 ms; response about 0.43 KB. Prior compact report took approximately 5 seconds in the preceding benchmark; the two measurements are separate snapshots, not an HTTP latency guarantee.
- Regression: 22 backend tests, 5 frontend tests passed. Synthetic Chrome mobile DOM test verified one prospect request on Today, 17 diagnostics requests only upon deliberate action in Prospect Workbench.
- No production business data changed. Actual signed mobile network latency and intermittent internal-signature 401 remain separate acceptance items.

## Background acquisition report snapshots (2026-11-28)

- [x] Today still reads only persisted prospect results; daily autonomous controller outcomes are now read from a saved background snapshot, never recalculated in the request.
- [x] Independent report scheduler, 30-second polling, one report per admission, cross-process flock, atomic private local JSON writes, no database schema migration. Missing reports bootstrap automatically; worker-completion and research-input changes trigger refresh; conversion 30 minutes, quality/efficiency 60 minutes, mature D7/D30/D60 cohorts once per Beijing calendar day. These intervals are due times, not guaranteed completion deadlines.
- [x] Statistics connection context is read-only, including nested existing queue/report connections. Missing stored V2 score is not recalculated during read-only report assembly. Actual development/approval paths retain the original authority and live checks. No Provider/QEV or outbound action.
- [x] Report API validates employee identity, exposes only shared candidate qualification/commercial review and aggregate outcomes to sales employees; other diagnostics remain admin-only. Runtime snapshots remain in ignored local data directory. No raw personal customer list in conversion-summary. Stale/error metadata preserves last success and page never computes fallback.
- [x] UI uses cached qualification and diagnostics endpoints; individual promotion/human review remains live and revalidated. No live complex report request from Today or prospect diagnostic buttons.
- [x] Final regression: 72 backend + 7 frontend tests passed, including actual read-only builders on synthetic DB, connection context, persistence, non-overlap, scope, cadence, stale/missing data, and frontend API contracts. Production read-only sample: Today candidate result 2.86–37.15 ms; research signal scan 1298.54 ms, background only. No live customer actions, schema change, backup or network AI tests.
- [ ] Production release and naturally scheduled snapshot generation acceptance; signed iPhone/network response and unrelated intermittent internal signature 401 remain distinct checks.

## Today owner workload and candidate review restoration (2026-11-28)

- [x] Restore Today candidate category-review entry by reading saved qualification IDs and stored candidate identity. Filter current rejected/promoted/linked rows; preserve real preflight and manual approval, no live scoring or promotion from Today.
- [x] Consolidate Today task and Agent workload reads into a verified owner-scoped endpoint, using existing owner-filtered task and intake projections. Company operational health is admin-only and generated in background every 5 minutes; absence/age displayed in its own technical section. Full legacy reports retained for dedicated pages.
- [x] Single genuine module failure notice rather than separate duplicate banners; no false zero or concealed failed business reads. Native signed assertion rejection logs distinguish known verification causes without logging identity, secrets, URL or body; underlying intermittent 401 cause not yet established.
- [x] 33 backend and 8 frontend regression tests passed; synthetic mobile Chrome rendering and exact candidate-button dispatch passed. Read-only production check: 25 existing snapshot candidates still in active/held unlinked state; owner bundle plus review approximately 994 ms Alex and 58 ms Iris. No actual promotion, external sending, database mutation or new schema.

## Remaining Today issues: scoped clarifications, signature freshness and WA scan (2026-11-28)
- [x] Native signed AI clarification list and human answer routes for both employee accounts; current customer ownership AND inbound mailbox provenance, legacy Alex unbound history remains owner-scoped; other employees' questions cannot be read or answered. No Provider or send call.
- [x] Gateway creates assertion immediately before each actual upstream attempt; bounded GET/HEAD retry for exact internal-signature rejection only. No replay on ambiguous write, unchanged 45-second signature verification and session checks. Previous intermittent production 401 cause not reproduced; this corrects a concrete stale-signature risk, not proof of original root cause.
- [x] WA local-day touch query limits historical event scan to conservative Beijing-date envelope; all original owner/transport predicates retained. Production read-only fixed-snapshot comparison across three reference dates matched every WA group and count. Workbench 0.251–0.325 s before, 0.123–0.134 s after in direct DB benchmark.
- [x] 76 backend tests and 8 frontend tests passed. Historical native test with hardcoded past date corrected locally; that historical file is ignored/untracked and not part of Git change. New synthetic tests include foreign-mailbox/foreign-customer/unbound rejection and no write replay. No live AI, approval, send, or production-data changes.
- [x] At 09:03 all 23 production report snapshot files contained success data, zero errors; repeated half-hour/worker updates observed, first D7/D30/D60 cohort generated. Daily rollover and second hourly cycle require actual scheduled boundary to pass; not claimed as verified.

## 2026-11-28 P3主线恢复
P1故障隔离首批179/179、已安全发布5098a89；试点默认关闭，剩余独立专项。P3-3B-2b-2名片凭证1010371保留，B-2b-3任务用途/真实SMTP去重和原D7/D15/D30规则完成双库只读适配。真PG124/124（新增32）、生产只读998/998、SQLite132/132可复现回归。两旧测试模块依赖未追踪fixture尚未复验。开发在独立p3-approval-gates分支，未上线主线新代码，生产仍SQLite。完整批准链尚未完成；详见P3实施文档。

## 2026-11-28 P3-3B-2b审批事务阶段验收
原审批门禁188/188、原生PG批准/恢复及历史修复、附件、锁竞争33/33，共221项真实隔离PG验证。SQLite扩大回归254/261，6项基线既有失败/错误、1项未追踪测试依赖。私有投影和内部投递自测仍未验收，保持B-2b实施中；不得将合成内部角色接到生产HTTP/Worker。生产继续SQLite，无发布、重启或生产数据变更。

## 2026-11-28 P3审批授权补充验收
真实PG证据188/188、写事务47/47，共235/235（新增12项身份撤销/归属/交接/SQL权限检查，另两项历史附件轮换复验）。生产数据及批准写入0，临时实例清理。私有详情、内部自测及正式HTTP权限验收未完成，仍保持P3-3B-2b实施中。没有生产部署。

## 2026-11-28 P3审批前置结构与签名HTTP演练
新增独立V1审批结构迁移及SHA256账本，12项真实PG迁移正反例，11项签名HTTP到原生审批事务测试。最终258/258（188+47+12+11），合成批准11封，无真实发送、无生产数据迁移或审批写入。仍缺私有详情、内部自测、实际网关与不可绕过写授权、全业务端到端验收，保持P3-3B-2b实施中。SQLite生产未发布或重启。

## 2026-11-28 P3审批独立授权
B-2b-8隔离PG V2一次性授权：独立签发角色、45秒原版本凭证、同事务绑定消费、受控批准及历史签名重绑定；取消writer直接更新批准字段和哈希权限。真实PG280/280（原258+新增22），生产数据及审批写入0、真实发送0。合法凭证后的完整业务门禁仍依赖受信应用层，正式网关、私有投影、内部自测和全业务端到端仍待完成。不得视作已达生产切换条件。

## 2026-11-28 原审批接口PG独立服务
P3-3B-2b-9将临时HTTP夹具换成可复用原URL/原签名协议/原批准返回结构的隔离PG单路由应用；原280项及新增12项接口检查通过，共292/292。提交不确定/锁异常为故障注入验证，拒绝自动重试与SQLite回退；生产路由、网关实际部署、请求级防重放、剩余业务权限及端到端尚未完成。生产继续SQLite，无发布或重启。

## 2026-11-28 统一数据库切换验收目标
Owner确认最终提供CRM_DB_ENGINE=sqlite|postgresql、管理员数据库管理页、一键安全切换及反向增量回滚；详见P3实施文档新增S1-S6。所有业务适配继续按原顺序，不提前开放开关。B-2b-10完成隔离V3请求防重放，真实PG300/300（原292+8）；原秒级签名的同秒重复保守拒绝，正式nonce、过期清理、实际网关及剩余业务权限仍待完成。生产仍SQLite，无数据写入、发送、发布或重启。

## 2026-11-28 Owner确认在线全量迁移+不停机双写
原停写全量重导首选调整为在线全量一致性快照、同事务CDC/可靠异步双写、持续对账、最终短时写入交接屏障与统一引擎切换、PG主库后反向镜像及安全回滚。仅一套权威业务主库；非两库独立提交、非自动故障回退。P3文档D1-D8为新增未完成的正式验收约束；S1/S3-S5与P3-6/7据此解释。尚未复制生产数据、安装生产捕获或切换主库；实际最终写入停顿须实测，正式迁移/备份决定另行授权。当前主线保持P3-3B后续顺序。

## 2026-11-28 在线迁移D2-D4首批实现
隔离真实SQLite WAL→PG四表原型：同事务捕获及seal、精确在线快照水位、COPY及类型化摘要、目标事务/receipt/checkpoint原子提交、ACK恢复。25/25；初始9行、最终210行相等，水位127；80并发源事务，40在线新增（其中39在写入任务结束前已同步）；审批PG300/300复验。全部为合成数据，实例清理，未复制生产业务数据。全业务写入覆盖、真实规模/故障、反向同步、切换及管理页仍未完成；详见P3文档。不得认定D2-D4整体关闭或生产可切换。

## 2026-11-28 Owner最新决定：取消持续双写，改为全量迁移后手动切换
以P3文档现行P3-6/7、S1-S6和M1-M5为准。D1-D8双写/实时反向同步/自动切换协调器/专用管理页退出本次必交范围，四表原型及25/25历史证据保留。继续原P3业务适配主线，交付全量迁移与对账工具、统一CRM_DB_ENGINE、最小预检及手动操作手册。正式切换须停写排空至最终迁移、校验与人工切换完成；停写时长实测。PG新写入后不得直接回旧SQLite，另行离线反迁移/恢复验收。未授权或执行正式迁移、生产修改或重启。

## 2026-11-28 B-2b-11内部投递自测审批适配
真实PG314/314（原300+自测14），合成批准13，无实际发送/生产写入；固定自测范围、PG额外本人身份及联系人证据，保留已知invalid/冷却拒绝、未来计划及禁立即发送。SQLite定向43项35通过、8因缺旧历史备份fixture无法启动；未复制真实数据。正式网关、剩余权限、私有详情及完整端到端仍待完成。按最新M1-M5推进，停止双写开发。
