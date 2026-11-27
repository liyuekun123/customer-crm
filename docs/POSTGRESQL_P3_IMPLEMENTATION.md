# P3 PostgreSQL 全业务兼容与生产迁移准备
开始：2026-11-27。P3是新增阶段，不表示已经批准生产切换。遵守AGENTS.md：普通代码不例行备份，实际生产schema变更、批量修改或不可逆操作前必须向owner说明具体风险并取得备份决定。严禁真实数据、凭据、私有DB/日志进入Git。本阶段生产仍SQLite，独立PG仅使用合成数据。

## 阶段清单（每项保留独立验收证据）
- [x] P3-1 首批剩余Schema候选映射、实际PG安全触发器回归、生产只读值域/序列预检。尚需完整语义与角色审计，不标记可切换。
- [ ] P3-2 驱动/连接池/事务/读快照/错误契约、应用最小权限角色和队列隔离、配置存储锁域。明确不支持的操作，不静默回退；真实PG角色拒绝篡改互斥账本/关闭保护或TRUNCATE/DISABLE TRIGGER。连接断开与未知提交不重放外部动作。逐模块迁移入口而非正则全局替换。生产环境不引入PG默认连接。
- [ ] P3-3 全业务适配：客户/联系人、审批/额度、任务及状态机、潜客/研究、AI provider账本、报价、通知、邮件接收/发送/4193私有队列及WhatsApp；逐模块同fixture读写/错误/权限/并发对账，保留签名及发送确认，模拟外部网络。编号原子生成与迁移序列初始化、rowid历史顺序；所有懒DDL/启动回填纳入版本控制。决定主库与私有队列的最终架构。
- [ ] P3-4 语义兼容：NOCASE ASCII及NULL排序、时间/北京时间业务日、JSON/无效文本、中文/英文型号分词、FTS高亮/排名/权限、BINARY与真实collation、约束边界、旧数据UTF-8及精度。禁止把ctid当历史顺序，禁止将OR REPLACE一律改为UPSERT。
- [ ] P3-5 独立真实PG全业务回归、并发及耐久、完整HTTP和Worker链路、容量、池回收、死锁/断线/重启恢复；从全schema合成源迁移并逐表对账，不复制生产业务数据；版本化schema与迁移工具自校验。
- [ ] P3-6 经owner另行授权及数据保护/备份决定后，在私有隔离环境进行全量真实数据迁移演练。只读一致性快照/停写边界、所有业务表与历史日志/邮件元数据/队列、类型及主外键、数据SHA-256、序列高水位及历史排序、互斥账本种子对账；目标仅隔离，不触发真实业务或外部发送。保留源库。
- [ ] P3-7 生产切换与恢复方案：实际容量与必要性评估、精确停写窗口、最终增量、源/目标一致性、备份恢复演练、回切时反向增量/提交后新写入处理、独立owner批准。禁止无审批自动切换。部署验证要求双服务、签名流、自然Worker终态和管理员通知。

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
