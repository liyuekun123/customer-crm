#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核对 xlsx 台账里的客户是否都已进入 customer-crm。

用户要弃用 xlsx 改走 crm，弃用前必须确认库里没有信息缺口。只读，不改数据。

两个容易误判的地方，这里都处理了：
1. xlsx 的表头不一定在第 1 行（前面常有合并标题行）→ 自动探测。
2. 同一个客户在两边写法不同（`PODDAR PIGMENTS LIMITED` vs `PODDAR PIGMENTS`、
   `ROMIRA GmbH` vs `ROMIRA`）→ 归一化时去掉法人后缀再比。

退出码 0 = 无缺口；2 = 有未进库的行。
"""
import os
import re
import sqlite3
import sys

import openpyxl

HERE = os.path.dirname(os.path.abspath(__file__))          # customer-crm/scripts
PROJ = os.path.dirname(HERE)                               # customer-crm
ROOT = os.path.dirname(PROJ)                               # chem_research
XLSX = os.path.join(ROOT, "outputs", "01a07fef-9ff3-75a2-87f0-8060bdefa535",
                    "客户开发优先级与跟进记录.xlsx")
DB = os.path.join(PROJ, "server", "data", "luoke_crm.db")

# 法人后缀：比对时去掉，避免 "…LIMITED" 与 "…LTD" 被当成两家
SUFFIX = {
    "limited", "ltd", "co", "coltd", "company", "corp", "corporation", "inc",
    "incorporated", "gmbh", "sarl", "sa", "nv", "bv", "pvt", "private", "plc",
    "srl", "spa", "ag", "ab", "oy", "as", "kk", "llp", "lp", "jsc", "ojsc",
    "cjsc", "pte", "sdn", "bhd", "zao", "oao", "tov", "doo", "sro", "kft",
    "aps", "uab", "ou", "sas", "sl", "ind",
}
NAME_COLS = ("公司名称", "公司", "客户名称", "客户", "name", "company")
SPLIT = r"[;；,，/|、]"


def norm(s, drop_suffix=True):
    """归一到可比较的键：小写 + 只留字母数字；可选去掉法人后缀。

    先去掉点号再分词，否则 `S.A.` 会被拆成 `S` + `A`、`CO.,LTD.` 拆成 `CO` + `LTD`，
    与库里的 `SA` / `COLTD` 对不上。
    """
    s = re.sub(r"[.,]", "", str(s or ""))
    toks = re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", s)
    if drop_suffix:
        toks = [t for t in toks if t and t.lower() not in SUFFIX]
    return "".join(t.lower() for t in toks)


def key_set(value):
    """一个单元格可能写多家（`GRÜNPLAS / ZERO GRAU`）→ 拆开后给两组键：

    - strict：只留字母数字（`PODDARPIGMENTSLIMITED`）
    - loose ：再去掉法人后缀（`PODDARPIGMENTS`）

    返回 (strict, loose)。**库里和 xlsx 两边必须用同一套口径**，
    否则库里按 `/` 拆过、xlsx 没拆，就会把在场的客户误判成"未进库"。
    """
    strict, loose = set(), set()
    for part in re.split(SPLIT, str(value or "")):
        s, l = norm(part, drop_suffix=False), norm(part)
        if s:
            strict.add(s)
        if l:
            loose.add(l)
    return strict, loose


def find_header(ws, scan=12):
    """在前若干行里找表头行，返回 (行号, 公司名列索引)。"""
    for r, row in enumerate(ws.iter_rows(min_row=1, max_row=scan, values_only=True), 1):
        cells = [str(c or "").strip() for c in row]
        for i, h in enumerate(cells):
            if h in NAME_COLS:
                return r, i
    return None, None


def main():
    if not os.path.exists(XLSX):
        print(f"✗ 找不到 {XLSX}")
        return 1
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    db_strict, db_loose = set(), set()
    for r in conn.execute("SELECT name,aliases FROM customers"):
        for raw in (r["name"], r["aliases"]):
            s, l = key_set(raw)
            db_strict |= s
            db_loose |= l
    n_cust = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    print(f"customer-crm 客户 {n_cust} 家 · 可比较键 {len(db_strict)}/{len(db_loose)}（strict/loose）")

    total = missing = 0
    variants = []
    for ws in openpyxl.load_workbook(XLSX, data_only=True).worksheets:
        hr, ci = find_header(ws)
        if hr is None:
            print(f"\n[{ws.title}] 找不到表头（前 12 行无公司名列），跳过")
            continue
        names = []
        for row in ws.iter_rows(min_row=hr + 1, values_only=True):
            v = row[ci] if ci < len(row) else None
            if v and str(v).strip() and str(v).strip() not in NAME_COLS:
                names.append(str(v).strip())
        miss, same = [], []
        for n in names:
            sx, lx = key_set(n)
            hit_strict = bool(sx & db_strict)
            if hit_strict or (lx & db_loose):
                if not hit_strict:
                    same.append(n)          # 只有去掉法人后缀才匹配上 → 记下写法差异
            else:
                miss.append(n)
        print(f"\n[{ws.title}] 表头在第 {hr} 行 · 数据 {len(names)} 条"
              f" · 未进库 {len(miss)} 条 · 靠去后缀才匹配 {len(set(same))} 种写法")
        for n in sorted(set(miss)):
            print(f"    ✗ {n}")
        variants += same
        total += len(names)
        missing += len(miss)

    if variants:
        print("\n以下 xlsx 写法与库内名称不同（建议补进 customers.aliases，便于以后搜全称）：")
        for v in sorted(set(variants)):
            print(f"    · {v}")
    print(f"\n合计：xlsx 数据行 {total}，未进库 {missing}")
    conn.close()
    return 0 if missing == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
