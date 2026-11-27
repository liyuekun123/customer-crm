"""UP-19 · 数据库一致性备份 + 轮转。

用法
----
    ./.venv/bin/python server/backup.py                # 备份并保留最近 14 份
    ./.venv/bin/python server/backup.py --keep 30      # 保留 30 份
    ./.venv/bin/python server/backup.py --list         # 只列出已有备份

为什么不用 cp
-----------
SQLite 在写入过程中，数据文件可能处于「日志已写、主文件未落」的中间状态，
`cp` 抄到这种瞬间会得到一个损坏或缺失最新事务的副本。
`VACUUM INTO` 由 SQLite 自己产出一份完整一致的文件，且顺带整理碎片，
是官方推荐的备份方式。这也让定时任务不需要先把 Web 服务拉起来。
"""
import datetime
import os
import sqlite3
import tempfile
from contextlib import closing
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db import DB_PATH, get_conn  # noqa: E402

BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backups")
DEFAULT_KEEP = 14


def list_backups():
    if not os.path.isdir(BACKUP_DIR):
        return []
    out = []
    for f in sorted(os.listdir(BACKUP_DIR)):
        if not f.endswith(".db"):
            continue
        p = os.path.join(BACKUP_DIR, f)
        st = os.stat(p)
        out.append({"name": f, "size_kb": round(st.st_size / 1024, 1),
                    "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")})
    return out


def _unique_dest(base_dir: str, stamp: str) -> tuple[str, str]:
    """VACUUM INTO 拒绝覆盖已存在的文件，所以同秒重复备份要换名。

    踩过的坑：文件名只到秒，连续调两次就 `output file already exists`。
    """
    name = f"luoke_crm-{stamp}.db"
    n = 1
    while os.path.exists(os.path.join(base_dir, name)):
        n += 1
        name = f"luoke_crm-{stamp}-{n}.db"
    return name, os.path.join(base_dir, name)


def make_backup(keep: int = DEFAULT_KEEP) -> dict:
    if not os.path.isfile(DB_PATH):
        raise SystemExit(f"数据库不存在：{DB_PATH}")
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    # Never expose a half-written or archive-dependent backup to rotation.
    # The temporary file has private permissions and no .db suffix.
    fd, pending = tempfile.mkstemp(prefix=".backup-pending-", dir=BACKUP_DIR)
    os.close(fd)
    try:
        with closing(get_conn()) as conn:
            conn.execute("VACUUM INTO ?", (pending,))
            from orchestrator_log_lifecycle import hydrate_backup
            with closing(sqlite3.connect(pending)) as snapshot:
                hydrate_backup(conn, snapshot)
                if snapshot.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Backup quick_check failed")
        with open(pending, "rb") as handle:
            os.fsync(handle.fileno())
        for _ in range(100):
            name, dest = _unique_dest(BACKUP_DIR, stamp)
            try:
                os.link(pending, dest)
                break
            except FileExistsError:
                continue
        else:
            raise RuntimeError("Could not reserve a unique backup name")
        dirfd = os.open(BACKUP_DIR, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.unlink(pending + suffix)
            except FileNotFoundError:
                pass

    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".db"))
    removed = []
    if keep > 0:
        for old in files[:-keep]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
                removed.append(old)
            except OSError:
                pass
    return {"file": name, "dir": BACKUP_DIR,
            "size_kb": round(os.path.getsize(dest) / 1024, 1),
            "removed": removed, "kept": len(list_backups())}


def main():
    if "--list" in sys.argv:
        items = list_backups()
        print(f"备份目录：{BACKUP_DIR}")
        print(f"共 {len(items)} 份")
        for x in items:
            print(f"  {x['mtime']}  {x['size_kb']:>9} KB  {x['name']}")
        return
    keep = DEFAULT_KEEP
    if "--keep" in sys.argv:
        keep = int(sys.argv[sys.argv.index("--keep") + 1])
    r = make_backup(keep)
    print(f"已备份：{r['file']}（{r['size_kb']} KB）")
    print(f"目录：{r['dir']}")
    if r["removed"]:
        print(f"轮转删除 {len(r['removed'])} 份：{', '.join(r['removed'])}")
    print(f"当前保留 {r['kept']} 份")


if __name__ == "__main__":
    main()
