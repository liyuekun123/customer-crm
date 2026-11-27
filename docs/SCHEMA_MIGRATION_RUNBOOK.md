# CRM Schema 版本管理与生产切换门禁（P2-1）
状态：2026-11-27，隔离库执行器及正式生产只读审计就绪；**生产版本账本未安装，生产 apply 不提供入口**。

## 可执行命令
在 customer-crm 根目录：
```bash
.venv/bin/python scripts/schema_migration_audit.py audit --db server/data/lanjing_crm.db
CRM_DB="$(pwd)/server/data/lanjing_crm.db" .venv/bin/python server/migrate.py --check
.venv/bin/python scripts/schema_migration_audit.py rehearse
CRM_TEST_MODE=1 PYTHONPATH="$(pwd):$(pwd)/server" .venv/bin/python -m unittest test_schema_version_manager
```
audit/--check 为 mode=ro + query_only 一致性读快照，不创建数据库、不迁移、不调用服务启动。rehearse 只创建并清理私有临时合成库；不能指定生产写入路径。

## 版本契约
- server/migrations/versioned_registry.json 是受 Git 审核的注册表。production_migrations 初始为空，历史 replay 两份文件只用于隔离演练，禁止当成生产 pending 版本。
- 生产初始观测基线：schema SHA-256 2b16fbfd24ed6e91db16770c7d6840912bf21a2d990f76c03c4fda353eab070c；160表（含 FTS shadow）、186显式索引、9触发器、0视图；user_version=0。此观测不是 owner 授权，不代表历史迁移成功。catalog hash 按 type/name/table/SQLite 存储的 SQL 精确计算，排除 sqlite_* 系统内部对象和新 ledger 本身。仅限当前 SQLite catalog 比对，不能直接作为 PostgreSQL schema 等价性证明。
- baseline 版本0只记录采用时的观察结构；不回填历史版本成功日期。后续每个版本的文件字节 SHA-256 固定，ledger checksum 还绑定版本/名称。不得修改已执行文件、重排、删除历史；有变化新增版本。
- 当前只支持 CREATE TABLE / CREATE INDEX 与受限简单 ADD COLUMN；不接受 destructive down、任意 DML、CTAS、ATTACH、PRAGMA、事务控制、多语句伪装。CREATE 的 authorizer 仅允许必要 catalog 写入。已有对象即使 IF NOT EXISTS 也拒绝无证据采纳。将来复杂数据回填、约束/重建、FTS 或 PostgreSQL DDL 需要独立 reviewed migration 类型及专门回滚/数据校验。
- 计划 hash 绑定结构与版本注册表；BEGIN IMMEDIATE 之后重新核验，整批 schema 与 ledger 同事务。失败回滚，包括进程崩溃后的 SQLite 原子恢复；重复执行须用当前 plan，已经执行的版本不重放。完整性和外键检查在提交前；已有外键问题也拒绝。ledger 不是防有权限管理员篡改的密码签名，Git 审批与独立备份/恢复证据仍不可缺。
- 历史 broad migrate.py 的生产 CLI 写入口已经拒绝；--check 仍允许只读。启动 app.py 目前继续原 init_db / legacy 补列、回填及 ensure_schema 流程，本阶段**未改变启动行为**。只有把各 runtime schema 入口、FTS、回填依赖逐项版本化并通过独立旧库升级验证，才能切换生产启动为 verify-only；不能因 ledger 存在就直接跳过旧 init_db，否则可能遗漏运行时表或业务初始化。

## 生产启用的独立步骤（尚未授权/执行）
1. 最新只读 catalog 与注册表对照；若 hash 漂移、历史文件 hash 不符、ledger 异常，停止，先调查，不能自动重置 baseline。清点 runtime lazy DDL、隐式 startup 补列、回填；核对新库98表和生产160表的差异。
2. 提交精确 schema 变更范围、旧/新应用兼容性、锁窗口、完整性和数据对账指标；按 AGENTS.md 向 owner 说明具体风险并取得备份决定。不得自动创建备份或执行生产 mutation。
3. 实现经审核的生产 apply 独立入口和 verify-only startup 门禁；当前不存在可绕过的生产 apply。专用受控维护窗口排空 CRM/4193 工作，确认无写入任务和代码漂移。只按明确审批的版本和 plan 执行，不调用 broad migrate/init_db 代替。
4. 采用 version 0 仅建 ledger 并登记精确已观察 schema；实际新增 DDL 使用新的生产版本。执行前后原业务表记录数、关键业务字段/主外键约束、schema 指纹、quick_check/foreign_key_check 对账。原始业务数据不写 Git、不复制到测试。
5. 原子失败：回滚并停止发布。提交后发现问题：不可擅自 DROP 或回退真实业务；遵照 owner 决定采用明确的前向修复或经验证的备份恢复，保留审计。
6. 兼容性验证通过后按既有 graceful_release 发布，确认两服务健康、自动化、收件签名流和自然 Worker 终态；解除 hold 只在验收条件成立后。真实迁移回滚和完整恢复演练仍需要单独验证。

## P2-2 / P2-3 衔接
抽离 SQLite 方言和数据库契约；基于完整生产 catalog（非仅 schema.sql）生成对象差异清单，区分业务表、FTS shadow、历史/运行时表、索引与触发器；独立 PostgreSQL fixture 实现 schema 映射/约束/锁语义/查询等价性。不得用当前 catalog hash 代替跨引擎数据逐项对账。生产切换独立审批。
