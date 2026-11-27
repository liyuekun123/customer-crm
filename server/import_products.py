"""UP-08 · 把 PRODUCT LIST-LUOKE CHEM.pdf 解析进 products 表。

用法
----
    ./.venv/bin/python server/import_products.py            # 写入
    ./.venv/bin/python server/import_products.py --check    # 只看解析结果

为什么要有这张表
--------------
SOP 明确「只能推荐洛可当前产品清单中存在的产品」，历史上反复出现
把 CEPPA / TBC / Sb2O3 写进邮件的情况。有了 products 表，录入时就能
用 `/api/products/check` 立刻拦住清单外的牌号。

解析约定
--------
PDF 是一张四列表：两列 (Product, CAS No.) 并排。分节标题只占第一列。
牌号里有三类噪音，都要剥掉：
    「Octocrylene UV-3039」 → 描述词在前，真牌号在后
    「BP-12/UV-531」        → 斜杠是两个牌号，互为别名
    「AO-DLTDP(PS800)」     → 括号里是客户常用简称，作别名保留
"""
import os
import re
import sys

import pdfplumber

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db import get_conn, init_db, now_str  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)                     # customer-crm/
_WS = os.path.dirname(_ROOT)                       # chem_research/
# 产品清单原件放在工作区根目录；允许用环境变量指定别处
PDF = os.environ.get("CRM_PRODUCT_PDF") or next(
    (p for p in (os.path.join(_WS, "PRODUCT LIST-LUOKE CHEM.pdf"),
                 os.path.join(_ROOT, "PRODUCT LIST-LUOKE CHEM.pdf"),
                 os.path.join(_HERE, "PRODUCT LIST-LUOKE CHEM.pdf"))
     if os.path.isfile(p)),
    os.path.join(_WS, "PRODUCT LIST-LUOKE CHEM.pdf"))

# 分节标题 → 中文分类
CATEGORY = {
    "UV STABILIZER": "紫外线吸收剂",
    "HINDERED AMINE LIGHT STABILIZERS": "受阻胺光稳定剂",
    "FLAME RETARDANT": "阻燃剂",
    "ANTIOXIDANTS": "抗氧剂",
    "OPTICAL BRIGHTENERS": "荧光增白剂",
    "NUCLEATING AGENTS": "成核剂",
    "BLENDERS": "复配",
}

# 用户已明确确认「洛可可以提供」但不在 PRODUCT LIST 上的产品（AGENTS.md 例外条款）
USER_CONFIRMED = [
    ("UV-1", "UV-1", "57834-33-0", "紫外线吸收剂",
     "液体甲脒类紫外吸收剂；用户确认可供", "", "用户确认例外"),
    ("THOP", "THOP", "80584-85-6", "抗氧剂",
     "四苯基二丙二醇二亚磷酸酯；用户确认可供", "", "用户确认例外"),
    ("HALS-783", "HALS-783", "", "受阻胺光稳定剂",
     "高分子量受阻胺光稳定剂（HALS）；用于 PE、PP、EVA 等聚合物的耐候稳定，适用场景包括户外薄膜、土工布等；可提供颗粒或粉末。软化点 50–140 °C；实际供应规格、组成和文件以具体批次及澜晶现行 TDS/SDS 核实为准。", "HALS 783", "用户确认例外"),
    ("UV-328", "UV-328", "", "紫外线吸收剂",
     "目录外用户已明确确认可销售；具体规格及文件以实际 TDS/SDS 为准", "", "用户确认例外"),
    ("BDP", "BDP", "", "阻燃剂",
     "目录外用户已明确确认可销售；具体规格及文件以实际 TDS/SDS 为准", "", "用户确认例外"),
    ("AO-1520", "AO-1520", "", "抗氧剂",
     "目录外用户确认可销售；用户确认商业对应 BASF KV10 / Irgastab Cable KV10；具体组成、规格及文件以实际 TDS/SDS 为准",
     "KV10,BASF KV10,Irgastab Cable KV10,IRGASTAB CABLE KV10,Irgastab® Cable KV10", "用户确认例外"),
]

CAS_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")
CODE_RE = re.compile(r"[A-Za-z]{1,6}[-‑]?\d{0,4}[A-Za-z]{0,3}")


def split_code(raw: str):
    """把一格的文字拆成 (主牌号, [别名])。"""
    s = (raw or "").strip().replace("\n", " ")
    if not s:
        return None, []
    aliases = []

    # 斜杠：BP-12/UV-531 → 两个牌号
    if "/" in s and " " not in s:
        parts = [p.strip() for p in s.split("/") if p.strip()]
        if len(parts) >= 2:
            return parts[0], parts[1:]

    # 括号：AO-DLTDP(PS800) → 主牌号 AO-DLTDP，别名 PS800
    m = re.match(r"^([^()]+)\(([^()]+)\)\s*$", s)
    if m:
        main = m.group(1).strip()
        inner = m.group(2).strip()
        if inner and not CAS_RE.match(inner):
            aliases.append(inner)
        s = main

    # 前导描述词：Octocrylene UV-3039 → UV-3039，Octocrylene 作说明
    toks = s.split()
    if len(toks) >= 2:
        codes = [t for t in toks if re.search(r"\d", t)]
        words = [t for t in toks if not re.search(r"\d", t)]
        if codes and words:
            code = codes[-1]
            aliases.append(" ".join(words))
            return code, aliases
        if len(codes) >= 2:                    # Etocrylene 之类不会走到这
            return codes[-1], codes[:-1]

    return s, aliases


def parse_pdf():
    """返回 [(code, name, cas, category, applications, aliases, source)]。"""
    out, seen = [], set()
    with pdfplumber.open(PDF) as pdf:
        table = pdf.pages[0].extract_tables()[0]
    cat = None
    for row in table:
        cells = [(c or "").strip() for c in (row + [None, None, None, None])[:4]]
        a, b, c, d = cells
        if a and not b and not c and not d:
            cat = CATEGORY.get(a.upper(), a)
            continue
        if a.lower() == "product" or b.lower().startswith("cas"):
            continue
        for code_raw, cas, ratio_cell in ((a, b, b), (c, d, d)):
            if not code_raw:
                continue
            code, aliases = split_code(code_raw)
            if not code or code in seen:
                continue
            seen.add(code)
            cas = cas if CAS_RE.match(cas or "") else None
            app = None
            # 复配产品：CAS 列写的是配比。⚠️ 必须取本行自己的那一格——
            # 曾经固定读 b 列，导致 AO-900 抄成了 AO-B215 的配比。
            if not cas and ":" in (ratio_cell or ""):
                app = f"配比 {ratio_cell}"
            name = code if not aliases else f"{code}（{'、'.join(aliases)}）"
            out.append((code, name, cas, cat or "未分类", app,
                        ",".join(aliases) if aliases else None,
                        "PRODUCT LIST-LUOKE CHEM.pdf"))
    for row in USER_CONFIRMED:
        if row[0] not in seen:
            seen.add(row[0])
            out.append(row)
    return out


def main():
    check_only = "--check" in sys.argv
    items = parse_pdf()
    print(f"解析到 {len(items)} 个牌号，来自 {os.path.basename(PDF)} 与用户确认例外\n")
    by_cat = {}
    for it in items:
        by_cat.setdefault(it[3], []).append(it[0])
    for k, v in by_cat.items():
        print(f"  {k:<14} {len(v):>3}  {', '.join(v[:8])}{' …' if len(v) > 8 else ''}")
    if check_only:
        print("\n--check 模式，未写库")
        return
    conn = get_conn()
    init_db(conn)
    for code, name, cas, cat, app, aliases, src in items:
        conn.execute(
            """INSERT INTO products (code,name,cas,category,applications,aliases,source)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(code) DO UPDATE SET
                 name=excluded.name, cas=excluded.cas, category=excluded.category,
                 applications=excluded.applications, aliases=excluded.aliases,
                 source=excluded.source""",
            (code, name, cas, cat, app, aliases, src))
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    print(f"\n已写入，products 表现有 {n} 行（{now_str()}）")
    conn.close()


if __name__ == "__main__":
    main()
