# 澜晶 CRM SQLite → PostgreSQL 管理员手动切换与回滚操作手册（P3-6 / P3-7）

> **强制前置门禁（未满足前严禁执行本手册生产步骤）**：
> 1. 仅限 **Owner 明确书面授权** 并确认备份存储位置后，方可执行针对真实生产库 `server/data/lanjing_crm.db` 的 **P3-6 全量迁移演练** 及 **P3-7 生产维护窗口切换**。
> 2. 永久冻结历史归档库 `server/data/luoke_crm.db` 保持只读 SQLite，**严禁迁移、写入或切换**（迁移工具内置硬拦截）。
> 3. 全程采用 **停写排空 → 最终全量快照 → 离线 `COPY` 导入 → 逐表 SHA-256 密码学对账 → 管理员手动修改 `CRM_DB_ENGINE=postgresql` → 受控重启验证**；**不启用持续双写、不启用 CDC、不启用自动故障回退或双主写入**。
> 4. 本地 4193 邮件传输私有队列（各账号 `isolated_outbox.sqlite3`）继续作为本地 SMTP 传输队列保留在磁盘，CRM 主库表（`email_outbox` / `email_inbound` / `email_bounces` / `email_account_sync_leases` 等）随 `CRM_DB_ENGINE` 切换至 PostgreSQL。

---

## 一、角色与环境变量契约

PostgreSQL 运行时采用收敛后的 **3 角色最小权限模型**：

| 角色名 | 用途 | 权限边界 |
| :--- | :--- | :--- |
| `crm_migrator` | 仅在版本发布、初始化与离线全量迁移时使用 | 拥有目标 Schema（如 `lanjing_crm`）DDL 权限、序列与 `display_id_counters` 初始化权限；日常生产服务**严禁**使用该账号启动 |
| `crm_app` | FastAPI `app.py`、`worker_orchestrator_service`、`auth_gateway` 正式运行角色 | 仅具备目标 Schema `USAGE`、业务表受控 DML 及 `allocate_display_id(text)` 执行权；**无建表/删表/TRUNCATE/改 `display_id_counters` 权限**；受 `p3_customer_update/delete`、`p3_feedback_immutable`、`p3_active_task_guard` 触发器硬约束 |
| `crm_readonly` | 对账校验（`--verify-only`）、只读排障与报表核查 | 仅具备目标 Schema 全部表的 `SELECT` 权限；任何写入或 ID 分配立即报 `42501 InsufficientPrivilege` |

### 本机常驻 PostgreSQL 17 服务与凭据位置（2026-12-03 已就绪）

- **服务管理（macOS `launchd`）**：`~/Library/LaunchAgents/com.lanjing.postgres17.plist`（PostgreSQL `17.12`，仅监听 `127.0.0.1:5432` 与本地私有 Socket，启用 `--data-checksums`、`--locale=C`、`scram-sha-256` 认证）。
- **数据与日志目录（`.gitignore` 排除，不入 Git）**：
  - `PGDATA`：`/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/data`（`0700`）
  - Unix Socket：`/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/run`（`0700`）
  - 服务日志：`/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/logs/postgres.{out,err}.log`
- **三角色凭据环境文件（`0600`，不入 Git）**：
  - 应用运行（`crm_app`）：`/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/secrets/lanjing_pg_app.env`
  - 离线迁移（`crm_migrator`）：`/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/secrets/lanjing_pg_migrator.env`
  - 只读对账（`crm_readonly`）：`/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/secrets/lanjing_pg_readonly.env`
- **生产 Python `.venv` 驱动**：已安装锁定版本 `psycopg==3.2.12`、`psycopg-binary==3.2.12`、`psycopg-pool==3.2.8`（默认 `CRM_DB_ENGINE` 仍为 `sqlite`）。

### 生产运行环境变量（`CRM_DB_ENGINE=postgresql`）

切换前默认 `CRM_DB_ENGINE=sqlite`（未设置时同为 `sqlite`）。切换至 PostgreSQL 时，管理员显式配置：

```bash
export CRM_ACTIVE_COMPANY=LANJING
export CRM_OUTBOUND_BRAND=lanjing
export CRM_DB_ENGINE=postgresql

# 连接参数（亦可使用单一 CRM_PG_DSN）
export CRM_PG_HOST=127.0.0.1
export CRM_PG_PORT=5432
export CRM_PG_DATABASE=lanjing_crm
export CRM_PG_SCHEMA=lanjing_crm
export CRM_PG_USER=crm_app
export CRM_PG_PASSWORD='<SCRAM-SHA-256 强口令，存放于受保护环境文件 0600>'

# 连接池与超时保护（可选，以下为推荐生产值）
export CRM_PG_POOL_MIN=2
export CRM_PG_POOL_MAX=12
export CRM_PG_CONNECT_TIMEOUT=5
export CRM_PG_LOCK_TIMEOUT_MS=5000
export CRM_PG_STATEMENT_TIMEOUT_MS=30000
```

> **Fail-Closed 保证**：当 `CRM_DB_ENGINE=postgresql` 时，若任何必填参数缺失、PostgreSQL 不可达或 Schema 未初始化，进程启动立即报错终止，**绝不静默回退到 SQLite**。

---

## 二、Phase A：P3-6 真实快照隔离预演（不影响在线 SQLite 生产）

获得 Owner 对 P3-6 的明确授权后，先在不停止在线服务的前提下对一致性备份快照完成端到端预演并记录实际耗时：

1. **生成在线 SQLite 一致性只读备份快照**（使用 SQLite Online Backup API，禁止直接对写活跃中的 `.db` 裸 `cp`）：
   ```bash
   BACKUP_DIR="/Users/liyuekun/chem_research/customer-crm/backups/p36_rehearsal_$(date +%Y%m%d_%H%M%S)"
   mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
   sqlite3 /Users/liyuekun/chem_research/customer-crm/server/data/lanjing_crm.db ".backup '$BACKUP_DIR/lanjing_snapshot.db'"
   shasum -a 256 "$BACKUP_DIR/lanjing_snapshot.db" > "$BACKUP_DIR/lanjing_snapshot.db.sha256"
   ```
2. **执行源快照只读预检**：
   ```bash
   python scripts/migrate_sqlite_to_postgres.py \
     --source "$BACKUP_DIR/lanjing_snapshot.db" \
     --preflight-only \
     --report-json "$BACKUP_DIR/preflight_report.json"
   ```
   确认 `quick_check == "ok"`、`fk_violations == 0`、`nul_byte_columns == 0`、`cross_channel_conflicts == 0`。
3. **在独立预演 Schema（如 `lanjing_rehearsal`）创建三角色并执行全量导入与 SHA-256 对账**：
   ```bash
   CRM_PG_USER=crm_migrator CRM_PG_PASSWORD='<migrator_pwd>' \
   python scripts/migrate_sqlite_to_postgres.py \
     --source "$BACKUP_DIR/lanjing_snapshot.db" \
     --schema lanjing_rehearsal \
     --report-json "$BACKUP_DIR/migration_rehearsal_report.json"
   ```
   确认输出 `"ok": true`、`row_mismatches == []`、`digest_mismatches == []`、`unvalidated_constraints == 0`；记录完整迁移耗时作为 P3-7 维护窗口停写时长基线。
4. **清理或冻结预演 Schema**（切勿对预演库开启任何真实 SMTP/WhatsApp/IMAP 外部服务）。

---

## 三、Phase B：P3-7 维护窗口停写、最终迁移与手动切换步骤

获得 Owner 对 P3-7 正式切换窗口的独立批准后按序执行：

### Step 1：维护窗口开启，排空并停止全部 SQLite 写进程
1. 触发协作式排空并停止后台 Worker / Orchestrator、4180 Web 服务及 4192 收信同步（确保无在途 AI Provider 落库、无在途 4193 派发对账）：
   ```bash
   # 停止 CRM Web (4180) 与后台 Orchestrator / IMAP 同步进程
   # 确认无任何进程持有 lanjing_crm.db 文件句柄：
   lsof /Users/liyuekun/chem_research/customer-crm/server/data/lanjing_crm.db
   ```
   **门禁**：`lsof` 输出必须为空（0 个进程占用 `lanjing_crm.db` / `-wal` / `-shm`）。

### Step 2：落盘 WAL 并归档最终冻结 SQLite 生产备份
1. 以 SQLite Backup 生成最终冻结快照并校验完整性与 SHA-256：
   ```bash
   CUTOVER_DIR="/Users/liyuekun/chem_research/customer-crm/backups/p37_cutover_$(date +%Y%m%d_%H%M%S)"
   mkdir -p "$CUTOVER_DIR" && chmod 700 "$CUTOVER_DIR"
   sqlite3 /Users/liyuekun/chem_research/customer-crm/server/data/lanjing_crm.db "PRAGMA wal_checkpoint(TRUNCATE);"
   sqlite3 /Users/liyuekun/chem_research/customer-crm/server/data/lanjing_crm.db ".backup '$CUTOVER_DIR/lanjing_final.db'"
   shasum -a 256 "$CUTOVER_DIR/lanjing_final.db" > "$CUTOVER_DIR/lanjing_final.db.sha256"
   ```
2. 将原 `server/data/lanjing_crm.db` 权限设为只读（`chmod 440`）保留在原位作为冷备与回滚基线，**严禁删除**。

### Step 3：以 `crm_migrator` 执行最终全量导入与密码学对账
```bash
CRM_PG_HOST=127.0.0.1 CRM_PG_PORT=5432 CRM_PG_DATABASE=lanjing_crm \
CRM_PG_USER=crm_migrator CRM_PG_PASSWORD='<migrator_pwd>' \
python scripts/migrate_sqlite_to_postgres.py \
  --source "$CUTOVER_DIR/lanjing_final.db" \
  --schema lanjing_crm \
  --strip-nul-bytes \
  --report-json "$CUTOVER_DIR/cutover_migration_report.json"
```
> 说明：`--strip-nul-bytes` 仅剥离第三方抓取网页 HTML 中偶发的 PostgreSQL 禁止字节 `\x00`（如 P3-6 实测命中的 3 条抓取记录共 10 字节），保留全部前后有效正文并在报告 `nul_bytes_stripped` 精确审计，不丢失业务数据。

**门禁（任一不满足立即中止切换，恢复原 SQLite 读写）**：
- `report.ok == true`
- `verification.checked_tables` 等于源库全部普通表数（154+）
- `verification.row_mismatches == []` 且 `verification.digest_mismatches == []`
- `verification.unvalidated_constraints == 0`
- `verification.active_task_reservations == verification.expected_active_reservations`

### Step 4：以 `crm_readonly` 二次独立对账复核
```bash
CRM_PG_HOST=127.0.0.1 CRM_PG_PORT=5432 CRM_PG_DATABASE=lanjing_crm \
CRM_PG_USER=crm_readonly CRM_PG_PASSWORD='<readonly_pwd>' \
python scripts/migrate_sqlite_to_postgres.py \
  --source "$CUTOVER_DIR/lanjing_final.db" \
  --schema lanjing_crm \
  --strip-nul-bytes \
  --verify-only \
  --report-json "$CUTOVER_DIR/readonly_verify_report.json"
```

### Step 5：管理员手动切换 `CRM_DB_ENGINE=postgresql` 并先做只读健康验收
1. 在生产服务环境配置中将 `CRM_DB_ENGINE=postgresql` 及 `crm_app` 凭据写入（保持 `CRM_LANJING_PRODUCTION_READY=0` 等既有外发安全锁不变）。
2. 先启动 FastAPI Web 服务（4180），暂不开启后台写调度，验证核心只读与元数据接口：
   - `GET /api/stats` 返回客户数、待审数、未读通知数与切换前一致；
   - `GET /api/customers`、客户详情 `/api/customers/<id>` 与 `/timeline` 邮件线程引用、附件路径正常展示；
   - `GET /api/events/search?q=AO-1010` 及中文关键词检索正常返回高亮片段；
   - `python server/migrate.py --check` 输出 `新增列 0 个`、`缺少新表 0 个`。
3. 验证通过后，按原有授权范围恢复后台收信同步 / Orchestrator 服务，观察首轮 `worker_orchestrator_runs` 12 步状态全部 `completed`、PostgreSQL `pg_stat_activity` 连接池平稳无残留长事务。

---

## 四、回滚策略与数据边界说明

### 场景 1：PostgreSQL 尚未产生任何新业务写入（Step 5 只读验收阶段发现异常）
- **直接无损回退**：
  1. 停止指向 PostgreSQL 的 Web 服务；
  2. 将服务配置改回 `CRM_DB_ENGINE=sqlite`，恢复 `server/data/lanjing_crm.db` 写权限（`chmod 640`）；
  3. 重启原有 SQLite 服务，验证 `/api/stats` 正常即可恢复，**零数据丢失**。

### 场景 2：PostgreSQL 已开启运行并产生了新业务写入（如新收信入库、新审批状态变更、新客户/报价写入）
- **严禁直接把 `CRM_DB_ENGINE` 切回旧 `lanjing_crm.db`**！原因：旧 SQLite 快照停留在维护窗口时刻，直接切回会导致切换后新入库的客户来信、退信记录、人工禁联决定或已派发对账状态丢失，违反 `AGENTS.md` 权威沟通事实与防重复外发门禁。
- **正确处置流程**：
  1. 立即暂停后台 Orchestrator / 外发确认动作，保持数据库停写保护；
  2. 若属连接池参数、索引统计信息（`ANALYZE`）或超时配置问题，在 PostgreSQL 原地修正配置并恢复；
  3. 若确需退回 SQLite 引擎，必须先以 `pg_dump` 完整备份当前 PostgreSQL 状态，按表导出切换后新增的 `change_log` / `email_inbound` / `email_bounces` / `email_outbox` / `customers` / `contacts` / `events` / `tasks` 审计与事实增量，离线生成并通过与 `migrate_sqlite_to_postgres.py` 同等级别的逐表 SHA-256 反向对账且经 Owner 书面确认后，方可切回新生成的完整 SQLite 主库。
