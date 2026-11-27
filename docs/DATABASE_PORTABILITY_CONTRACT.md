# P2-2 数据库访问契约及 PostgreSQL 隔离验证清单
状态：2026-11-27，首批核心业务访问抽离，SQLite 仍为唯一实际运行后端。
不允许通过环境变量、SQL 自动重写、透明驱动切换或静默回退连接生产 PostgreSQL。

## 已交付入口
- server/database_access.py：Statement 明确命名参数集合；SQLite :name 与 PostgreSQL %(name)s 两套手写模板，绑定值与SQL分离，不扫描/替换任意SQL的问号。PostgreSQL 字段仅是待审候选，Statement.execute 仍只运行 SQLite SQL。
- table_exists / main_database_path：SQLite catalog 与物理文件归属在访问层。账户额度 JSON 的文件名与 DB 实例绑定保持原行为；跨主机部署须提供独立、经审核的配置存储契约，不能拿 PG 的数据库名当文件路径，也不能默认读取另一个租户配置。
- reserve_approval_write / read_snapshot：复用 SQLite 写保留锁和一致性读；由调用方拥有事务和提交/回滚。已存在事务沿用原调用契约（入口须已拥有写边界，in_transaction 本身不证明写锁）。不得自动提交或重试外部动作。
- pending_approval_count/groups：原待审定义、held排除、owner COALESCE、全公司包含孤儿记录、员工必须有客户关联；仅允许既定两张表。统计逻辑与实际准入仍共用原账本。
- acquire_inbound_lease：原INSERT OR IGNORE及条件UPDATE，保留token、到期、owner前置核验与提交边界。
- due_queue_row / claim_queue_row / queue_row：仅scheduled候选，mode及明确ID约束、attempt_count=0条件更新、提交后方可进入真实传输。原未知投递不可自动重领、账户隔离与签名验证不变。
- last_display_id/display_id_exists：原业务编号规则不变；校验表标识符，现有IdGen不保证任意无写锁调用之间的并发唯一性。未来PG必须用事务锁计数器或sequence，不移植MAX+1作为并发分配器。
- CUSTOMER_ORDERS/VALID_TASK_DUE_DATE_SQL/LATEST_APPROVAL_ANALYSIS_SQL：原SQLite排序、日期合法性判定及最新rowid排序集中管理，未以LOWER/直接cast/业务ID随意替换。
- sqlite_search_repository.py：保留原FTS5索引增量/重建事务、CJK预分词、snippet及手工私有作者过滤。search.py保持业务接口。PG需要明确自建tsvector或替代索引方案及查询等价性。

## 静态与结构审计
运行 scripts/database_portability_audit.py；只读生产catalog，新库由私有临时fixture初始化。不复制真实业务行、不调用网络。静态计数来自跟踪的非test Python AST字符串候选，不是实际执行次数；动态拼接、SQL文件及其他语言须另行核查。基线715个文件：qmark4526/485文件、PRAGMA257/137、BEGIN IMMEDIATE173/93、catalog125/77、INSERT OR60/40、UPSERT54/40、rowid9/8、日期23/16、JSON42/18、NOCASE5/3、GLOB3/2、group_concat10/3。不能把自动全量替换视为安全迁移。
生产154普通表+1 FTS虚表+5影子表，初始化92普通表+同样FTS对象。生产额外62普通表、17显式索引、4触发器；共有265对象原SQL相同，7定义不同：contacts、crm_integration_tokens、crm_prospect_research_snapshots、customers、email_outbox、idx_crm_prospect_research_candidate、provider_call_audit。原始SQL不同不一定代表语义差异，后续须检查列/约束/索引/默认值及触发器。审计脚本输出全量对象差异名称，不将业务数据写Git。历史/运行时表不得仅凭名称认定可删除；FTS影子数据不作为业务行直接迁移。

## P2-3 PostgreSQL 真实验证前置契约
| 范围 | 要求 |
| --- | --- |
| 参数与结果 | 实际PG驱动绑定类型；命名模板、重复参数、NULL类型、日期、百分号和JSON运算符；同时支持调用者依赖的按列名/序号访问和dict(row)，不能假装sqlite3.Row等价 |
| 连接与错误 | 明确独立fixture DSN与company/queue身份；只读、池归还前事务清理、超时、SQLSTATE 40001/40P01/55P03及约束错误分类；断线/提交结果未知不自动重放SMTP、研究调用或业务写 |
| 配额 | 对公司与个人混合模式采用共同锁域，PG中必须锁定稳定公司级锁行或审核的transaction advisory lock，READ COMMITTED下锁后重新读配置和计数；若切换配置模式须同一锁域。不能只锁现有outbox或个人行造成空表/跨员工超限 |
| 租约 | 显式 ON CONFLICT(account_id,stream,folder) DO NOTHING + conditional UPDATE/rowcount；检查约束错误不同于SQLite INSERT OR IGNORE，不吞非法值。真实并发只一胜，过期及旧token CAS |
| 队列 | PostgreSQL候选FOR UPDATE SKIP LOCKED、原子CAS及事务提交验证；明确immediate指定ID时被占用的返回契约，不能用空结果冒充不存在；未知投递保持终态，不重放。每员工独立账户边界不得因共享PG而丢失 |
| 数据类型 | 初期保持业务TEXT/整数标志及原NULL语义，评估BIGINT/BOOLEAN/TIMESTAMPTZ时独立逐项对账；SQLite混合类型、空值与无效日期需显式异常分类，不能假定严格cast成功 |
| 排序和时间 | SQLite NOCASE与PG collation/NULL排序不同；北京业务日及UTC审计时钟明确；rowid必须保存历史相对顺序/稳定替代键，禁止用ctid作为业务顺序 |
| UPSERT | INSERT OR REPLACE具有删除再插入/级联语义，不等同ON CONFLICT DO UPDATE；每个目标冲突约束与副作用逐项验证 |
| JSON、FTS、DDL | TEXT JSON异常输入及NULL行为、jsonb映射、中文逐字分词和隐私、索引重建、触发器、外键、版本化迁移全部实际验证 |
| 全量业务 | 优先高风险intake/task/agent/email路由，其余原始SQL逐项移出；当前候选模板不是完整双后端；任何未迁移接口在PG实验中明确标记不支持，不回退SQLite生产 |

先在隔离环境验证上述契约，使用合成负载与P1-4对比，再做完整对象映射和业务回归。生产迁移需独立批准、备份决定、逐表数据校验、停止写入与可恢复切换；当前生产不改变Schema或数据库引擎。
