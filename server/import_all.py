"""一键导入全部来源（按依赖顺序）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db import get_conn, init_db, DB_PATH                       # noqa: E402
from importers import (import_2025_table, import_jiang,          # noqa: E402
                       import_followup_csv, import_ledger_xlsx,
                       import_whatsapp, import_research_md)

ORDER = [
    import_2025_table,   # 客户信息表 2025 (展会总表)
    import_jiang,        # 客户分配蒋 (名片线索)
    import_followup_csv, # 客户开发跟进.csv (老客户台账)
    import_ledger_xlsx,  # 统一台账 (开发优先级 + 开发记录)
    import_whatsapp,     # WhatsApp 记录
    import_research_md,  # 客户调研报告
]


def main():
    conn = get_conn()
    init_db(conn)
    for mod in ORDER:
        stats = mod.run(conn)
        print(f"  {mod.__name__.split('.')[-1]:24} {stats}")
    n_cus = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    n_con = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    n_evt = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    n_tsk = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    n_exc = conn.execute("SELECT COUNT(*) FROM customers WHERE excluded=1").fetchone()[0]
    print(f"\nDB: {DB_PATH}")
    print(f"customers={n_cus} (excluded={n_exc})  contacts={n_con}  events={n_evt}  tasks={n_tsk}")
    conn.close()


if __name__ == "__main__":
    main()
