# P2-3 PostgreSQL 隔离验证与生产迁移门禁（2026-11-27）
状态：真实 PG17.12 核心隔离实验通过；并非全量生产兼容或切换授权。

## 私有依赖与运行
Homebrew dry-run 显示会升级8个既有依赖（另安装PG及3个依赖），故不安装/升级系统软件，不启动brew services。使用官方源包17.12、发布SHA-256 9cf136a703d8ee2f83465c43be4e9e8e7930c82b0bfba13be7e2537be769ac55，私有临时目录编译（-j2，without-icu/readline/zlib，未启用SSL）；用于Unix socket单机实验，非拟上线安全/功能配置。Python驱动3.2.12独立venv，不改CRM .venv。
```bash
bash scripts/build_postgres_rehearsal_toolchain.sh
# 注：macOS 会定期清理 $TMPDIR 下长期未访问的临时文件（例如导致 install/share/postgresql/postgres.bki 丢失）。
# 若需长期保留私有 PG 17.12 工具链，可将其编译安装到已被 .gitignore 排除的 runtime/pg_rehearsal/pg17/install/bin，
# 并在后续 --bin 参数中指向该目录。
.venv/bin/python -m venv runtime/pg_rehearsal/driver_env
runtime/pg_rehearsal/driver_env/bin/python -m pip install --only-binary=:all: -r scripts/requirements-postgres-rehearsal.txt
# --bin 指向上一步真实输出的私有 install/bin
runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_isolated_rehearsal.py --bin /path/to/private/install/bin
runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_isolated_rehearsal.py --bin /path/to/private/install/bin --employees 20 --iterations 300
runtime/pg_rehearsal/driver_env/bin/python scripts/postgres_isolated_rehearsal.py --bin /path/to/private/install/bin --employees 20 --iterations 600 --recycle
```
实际启动pg_ctl临时目录、0700 socket、listen_addresses为空、专用fixture role及数据库；仅允许受限路径，不接受任意DSN，拒绝ambient libpq endpoint overrides；连接校验data_directory、数据库、角色及无TCP地址。私有目录内trust仅用于临时实验，不用于生产。每次退出先pg_ctl fast stop再删除该临时目录，stop失败不继续删除。私有编译工具链及驱动保留供复测；不入Git。真实生产SQLite仅只读PRAGMA和schema catalog，不复制业务数据，不启动CRM/AI/SMTP/IMAP。

## 真实PG证据
- 普通表154、1901列、182主键列和顺序，TEXT→text、INTEGER→bigint、REAL→double precision候选全部在PG实际创建并逐项核验。SQLite影子表5及虚表1不直接搬运。
- 213/226非PK普通索引（40唯一），验证实际索引有效、唯一标志、列顺序与ASC/DESC；218/218外键约束/列引用，验证实际校验标志、两侧列顺序、ON UPDATE/DELETE动作；329/342字面量默认值成功建表。空表DDL通过不等同实际业务数据约束/排序/默认值语义一致。
- 待适配12部分索引+1非BINARY索引、13表达式默认值、11自增表、9触发器、CHECK约束完整映射、137未显式NOT NULL的PK列实际值审计、FTS/历史rowid/时区/混合类型/运行时DDL。不能简单用目标空表作为正式Schema。
- 核心8表/队列合成迁移按PK排序、记录数及逐行SHA-256一致。20员工样本1200客户+1200事件+2历史邮件+1历史租约+1额度配置+3类型样本+60队列=2467行。测试NULL/空字符串/引号、CJK、64位整数、无效历史JSON和日期文本保真；保留文本不表示已迁jsonb/date。目标重复键/外键失败事务回滚，源未变；非真实生产切换恢复演练。
- 共享额度稳定配置行FOR UPDATE，模式切换走同锁域，锁后重读；repeatable read read only快照不受另一连接提交改变。200ms故障注入PG SQLSTATE 55P03正常退出，不重放写入。4并发租约仅1胜，旧token CAS拒绝、过期可重新获得。scheduled使用SKIP LOCKED，immediate明确ID等待锁并超时，提交后独立连接可观察sending，不再次领取。两个NOLOGIN队列角色真实拒绝跨schema访问；由fixture超级用户SET LOCAL ROLE演示，不等同生产认证/独立登录/完整员工权限验收。
- 中文及型号搜索：PG simple原始分词漏292/1010，复用显式CJK/ASCII token预处理后8个查询命中集合一致；高亮片段、更多语言/标点/全文排序和全量作者隔离未证明，保留SQLite FTS生产路径。

## 同负载性能证据与限制
同一Mac、同一合成核心工作量，每员工60客户，每组4Worker。线程各独立持久连接；不是P1-4完整CRM API、多进程/监控开销或HTTP，不能直接比较其绝对吞吐；每组单次短时实验受缓存/负载波动影响。首轮60次/线程，2/5/10/20员工 SQLite ops/s 11658/7062/5167/3670 vs PG3161/3455/3599/3510；20共享额度2318 vs3881。20个人模式审批P99 202.405→32.653ms，20共享191.661→27.787ms。后续带历史记录全矩阵复测20个人195.111→20.041ms，20共享202.286→31.421ms。
- 7200次/引擎20员工+4Worker：个人SQLite5157.91 vs PG3917.77 ops/s，审批P95 20.861→24.210、P99 119.888→33.689ms、最大1078.402→58.628；共享4545.54 vs3733.23 ops/s，P99 140.945→59.333ms。两种均80/4准入正确及60唯一领取。
- 14400次/引擎、20+4持续创建/挂起：SQLite4196.27 vs PG4039.69 ops/s；创建2077/2063、挂起1997/1983，终态80待审、60唯一领取，均无超限/重复领取/错误。审批P95 21.535→25.324、P99 146.507→29.746、max1787.325→220.183ms；挂起P99 193.714→29.658ms。总吞吐相近、长尾降低，不声称所有操作加速；无全天耐久证据。
- 最终空库索引/FK详细元数据核验及2+4个人/公司短样本通过；所有实验cluster成功stop/清理，未常驻PG服务。

## 生产切换门禁
1. 当前生产保持SQLite。P2-2历史原始SQL、连接/结果契约、runtime DDL、真实配置存储与授权模型仍需逐模块完整PG适配；禁透明SQL翻译、混用两库写入或静默fallback。
2. 完成剩余Schema、约束/默认值/触发器/FTS/原子ID生成及历史rowid顺序、实际值可转换性和NULL PK审计；全量数据仅在owner另行授权及备份决定后隔离验证，不能上传客户记录或密钥到Git。
3. 真实PG全业务测试，生产等规模测试、长时间耐久、并发锁与恢复、池超时、异常提交、所有已签名收发/审批/额度/worker路径。明确队列仍本地SQLite或独立PG的架构决定，不能只迁主库同时遗漏4193的隐私安全。
4. 生产迁移需明确停写窗口、增量差异、源目标主键/约束/逐表计数及哈希对账、备份与恢复演练、原库保留和切换后异常回退路径；由owner单独批准，不在本阶段自动切换。
