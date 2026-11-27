#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""接口回归检查：把 server 的全部新接口跑一遍断言。

用法
----
    ./.venv/bin/python scripts/api_check.py

会在临时目录复制一份数据库（CRM_DB 指向副本），因此**不会改动真实数据**。
新增接口后请把用例补到这里，跑通再交付。
"""
import datetime
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRV = os.path.join(ROOT, "server")
sys.path.insert(0, SRV)

REAL_DB = os.path.join(SRV, "data", "luoke_crm.db")
TMP = tempfile.mkdtemp(prefix="crm-apicheck-")
DB = os.path.join(TMP, "test.db")
shutil.copy(REAL_DB, DB)
os.environ["CRM_DB"] = DB
os.environ["EMAIL_MCP_MODE"] = "fake"   # 回归测试绝不连接真实 SMTP/IMAP
os.environ["EMAIL_MCP_ALLOW_FAKE"] = "1"
os.environ["EMAIL_RESULT_SYNC_ENABLED"] = "0"  # 回归中用手工 sync，避免后台线程竞态
os.environ["EMAIL_BOUNCE_SYNC_ENABLED"] = "0"  # 退信回归只喂 fake IMAP，不连接真实邮箱
os.environ["EMAIL_REPLY_SYNC_ENABLED"] = "0"   # 回复回归只喂 fake IMAP，不连接真实邮箱
os.environ["EMAIL_AI_MODE"] = "fake"           # AI回归只用确定性 fake provider
os.environ["EMAIL_AI_ALLOW_FAKE"] = "1"
os.environ["EMAIL_AI_SYNC_ENABLED"] = "0"       # 不跑后台AI线程
os.environ["EMAIL_FOLLOWUP_SYNC_ENABLED"] = "0" # 半自动跟进回归只手工触发

from fastapi.testclient import TestClient          # noqa: E402
import app as APP                                  # noqa: E402
import email_mcp_client as EMC                     # noqa: E402
import email_ai_provider as AIP                    # noqa: E402

OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"{'✓' if cond else '✗'} {name}" + (f"  — {detail}" if detail and not cond else ""))


def j(r):
    try:
        return r.json()
    except Exception:
        return {}


with TestClient(APP.app) as c:
    # ---------------------------------------------------------- 只读
    r = c.get("/api/taxonomy")
    t = j(r)
    check("GET /api/taxonomy", r.status_code == 200 and t.get("statuses"),
          f"{r.status_code} {str(t)[:120]}")
    check("taxonomy 状态数=11", len(t.get("statuses") or []) == 11,
          str(len(t.get("statuses") or [])))

    r = c.get("/api/board", params={"limit_per_col": 3})
    b = j(r)
    check("GET /api/board", r.status_code == 200 and len(b.get("columns") or []) == 11,
          f"{r.status_code} cols={len(b.get('columns') or [])}")
    check("board 每列带 stage", all(x.get("stage") for x in b.get("columns") or []))

    r = c.get("/api/workbench")
    w = j(r)
    check("GET /api/workbench", r.status_code == 200 and "counts" in w, str(r.status_code))
    check("workbench counts 七桶", set(w.get("counts") or {}) >=
          {"overdue", "due_today", "soon", "undated", "info", "waiting", "followup", "stale"},
          str(w.get("counts")))
    check("workbench 需处理按客户去重",
          (w.get("counts") or {}).get("actionable_customers") == len(
              {x["customer_id"] for x in (w.get("overdue") or []) + (w.get("due_today") or [])}
              | {x["id"] for x in (w.get("followup") or [])}
          ), str(w.get("counts")))

    # ---- 现在可发 WhatsApp（UP-22）----
    r = c.get("/api/workbench", params={"wa_in_hours": 1, "wa_window": 1})
    w2 = j(r)
    wa = w2.get("wa") or {}
    check("workbench 带 wa 块", r.status_code == 200 and "items" in wa and "counts" in wa,
          str(r.status_code))
    check("wa 块含 window / no_tz / now_bj",
          {"days", "hours", "wa"} <= set(wa.get("window") or {})
          and "no_tz" in wa and bool(wa.get("now_bj")), str(wa.get("window")))
    in_hours = wa.get("items") or []
    check("wa 计数与列表长度一致",
          (wa.get("counts") or {}).get("now") == len(in_hours),
          f"{wa.get('counts')} len={len(in_hours)}")
    check("wa_in_hours=1 全部落在客户当地工作时间且已过 WA 时刻",
          all(x["local"]["in_hours"] and x["local"]["wa_open"] for x in in_hours),
          str([(x["id"], x["local"]["local_hm"]) for x in in_hours[:3]]))
    check("wa_in_hours=1 全部为当地今天未触达", all(x.get("touched_today") is False for x in in_hours))
    check("wa 每条带当地时间与建议发送", all(x.get("local") and x.get("send") for x in in_hours))

    r = c.get("/api/workbench", params={"wa_in_hours": 0})
    wa0 = j(r).get("wa") or {}
    check("wa_in_hours=0 不再限制窗口（outside=0）",
          (wa0.get("counts") or {}).get("outside") == 0, str(wa0.get("counts")))
    check("wa_in_hours=0 结果不少于 =1",
          (wa0.get("counts") or {}).get("now", 0) >= (wa.get("counts") or {}).get("now", 0),
          f"{wa0.get('counts')} vs {wa.get('counts')}")

    # local_state 边界（用固定 ref，不依赖跑测试的时刻；naive ref 一律按北京时间解释）
    import services as SV
    _bj = lambda *a: datetime.datetime(*a)
    st = SV.local_state("Asia/Seoul", ref=_bj(2026, 9, 14, 11, 0))      # BJ 11:00 → Seoul 12:00 周一
    check("local_state 换算：BJ 11:00 → Seoul 12:00",
          st and st["local_hm"] == "12:00" and st["in_hours"], str(st))
    st = SV.local_state("Asia/Seoul", ref=_bj(2026, 9, 13, 11, 0))      # BJ 周日 11:00 → Seoul 周日 12:00
    check("local_state 周末不算工作时间", st and st["in_hours"] is False, str(st))
    st = SV.local_state("Asia/Kolkata", ref=_bj(2026, 9, 14, 1, 0))     # BJ 周一 01:00 → IST 周日 22:30
    check("local_state 深夜不算工作时间", st and st["in_hours"] is False, str(st))
    st = SV.local_state("Asia/Kolkata", ref=_bj(2026, 9, 14, 12, 45))   # BJ 12:45 → IST 10:15
    check("local_state 未到 WA 时刻 wa_open=False", st and st["in_hours"] and not st["wa_open"], str(st))
    st = SV.local_state("Asia/Kolkata", ref=_bj(2026, 9, 14, 13, 0))    # BJ 13:00 → IST 10:30
    check("local_state 到点后 wa_open=True", st and st["wa_open"], str(st))
    st = SV.local_state("Europe/Rome", ref=_bj(2026, 9, 14, 20, 0))     # BJ 20:00 → Rome 14:00 周一（夏令时）
    check("local_state 夏令时换算（Rome）", st and st["in_hours"], str(st))
    st = SV.local_state("Europe/Rome", ref=_bj(2026, 9, 14, 3, 0))      # BJ 03:00 → Rome 21:00 前一日
    check("local_state 欧洲凌晨不在工作时间", st and st["in_hours"] is False, str(st))
    check("local_state 无时区返回 None", SV.local_state(None) is None)

    r = c.get("/api/digest")
    d = j(r)
    check("GET /api/digest", r.status_code == 200 and d.get("markdown", "").startswith("#"),
          str(r.status_code))

    r = c.get("/api/duplicates", params={"min_score": 0.95})
    dup = j(r)
    check("GET /api/duplicates", r.status_code == 200 and "total" in dup, str(r.status_code))

    r = c.get("/api/gaps")
    check("GET /api/gaps", r.status_code == 200 and len(j(r).get("fields") or []) == 8,
          str(r.status_code))
    r = c.get("/api/gaps", params={"field": "tz"})
    check("GET /api/gaps?field=tz 带明细", "items" in j(r))

    r = c.get("/api/products")
    check("GET /api/products", r.status_code == 200, str(r.status_code))
    r = c.get("/api/products/check", params={"codes": "AO-1010,UV-326,CEPPA"})
    chk = j(r)
    check("GET /api/products/check", r.status_code == 200 and "unknown" in chk, str(r.status_code))
    check("清单外牌号被拦（CEPPA/TBC/Sb2O3）",
          {u["input"] for u in chk["unknown"]} == {"CEPPA"}
          and c.get("/api/products/check", params={"codes": "TBC,Sb2O3"}).json()["ok"] is False,
          str(chk["unknown"]))
    alias = c.get("/api/products/check", params={"codes": "UV-531,PS800"}).json()
    check("别名也能命中（UV-531 / PS800）", alias["ok"] is True,
          str(alias["unknown"]))
    r = c.get("/api/products/check", params={"codes": "CEPPA,TBC"})
    check("清单外给出提示语", all(u.get("hint") for u in j(r)["unknown"]), str(j(r)))

    r = c.get("/api/imports")
    check("GET /api/imports", r.status_code == 200 and "items" in j(r))
    r = c.get("/api/dossier")
    check("GET /api/dossier", r.status_code == 200 and "items" in j(r))
    r = c.get("/api/quotes")
    check("GET /api/quotes", r.status_code == 200 and "by_product" in j(r))
    r = c.get("/api/backups")
    check("GET /api/backups", r.status_code == 200 and "dir" in j(r))
    r = c.get("/api/access")
    acc = j(r)
    check("GET /api/access（手机访问地址）",
          r.status_code == 200 and isinstance(acc.get("urls"), list) and acc.get("port"),
          str(acc)[:160])
    check("access 只列非回环地址",
          all(not u.split("//")[1].startswith(("127.", "169.254.")) for u in acc["urls"]),
          str(acc.get("urls")))
    check("access 带无鉴权告警", "鉴权" in (acc.get("note") or ""), str(acc.get("note"))[:80])

    # ---------------------------------------------------------- 取一个真实客户
    cust = c.get("/api/customers", params={"limit": 1}).json()["items"][0]
    CID = cust["id"]
    card = c.get(f"/api/customers/{CID}").json()
    check("GET /api/customers/{id} 富化", "cadence" in card["customer"]
          or card["customer"]["status"] not in ("已发邮件", "已发WhatsApp", "已双渠道发送"),
          str(list(card["customer"].keys())[:8]))

    r = c.get(f"/api/customers/{CID}/sendplan")
    sp = j(r)
    check("GET sendplan 双时区", r.status_code == 200 and ("email_bj" in sp),
          f"{r.status_code} {str(sp)[:140]}")

    r = c.get(f"/api/customers/{CID}/changes")
    check("GET changes", r.status_code == 200 and "items" in j(r))

    # ---------------------------------------------------------- UP-05 核验
    newc = c.post(f"/api/customers/{CID}/contacts",
                  json={"name": "回归测试联系人", "email": "zzz-no-such-domain-xyz@invalid-tld-zzz.test",
                        "reason": "api_check"}).json()
    KC = newc["id"]
    r = c.post(f"/api/contacts/{KC}/verify", json={"check_mx": True})
    check("POST verify 非法域→无MX", r.status_code == 200
          and j(r)["result"]["verify_result"] == "无MX", str(j(r))[:160])
    cts = c.get(f"/api/customers/{CID}").json()["contacts"]
    me = [x for x in cts if x["id"] == KC][0]
    check("无MX 自动置禁止发送", me["is_do_not_send"] == 1, str(me))

    r = c.post(f"/api/contacts/{KC}/verify", json={"check_mx": False})
    check("POST verify 跳过MX→待核验", j(r)["result"]["verify_result"] == "待核验",
          str(j(r))[:120])

    r = c.get(f"/api/customers/{CID}/changes")
    ch = j(r)["items"]
    check("核验写入 change_log（含联系人变更）",
          any(x["field"] == "verify_result" for x in ch), str(len(ch)))

    # ---------------------------------------------------------- UP-06 主/回退
    r = c.patch(f"/api/contacts/{KC}", json={"is_primary": 1, "is_do_not_send": 0,
                                             "reason": "回归测试"})
    check("PATCH 联系人设主收件人", r.status_code == 200, str(j(r))[:120])
    cts = c.get(f"/api/customers/{CID}").json()["contacts"]
    n_pri = sum(1 for x in cts if x["is_primary"])
    check("主收件人全局唯一", n_pri == 1, f"n_primary={n_pri}")

    r = c.patch(f"/api/contacts/{KC}", json={"is_primary": 1, "is_do_not_send": 1})
    check("主收件人不能同时禁发→400", r.status_code == 400, str(r.status_code))

    # ---------------------------------------------------------- UP-09 报价
    r = c.post(f"/api/customers/{CID}/quotes",
               json={"product_code": "AO-1010", "price": 3.85, "currency": "USD",
                     "unit": "kg", "incoterm": "CIF", "qty": "1MT", "moq": "500kg",
                     "reason": "api_check"})
    qid = j(r).get("id")
    check("POST 创建报价", r.status_code == 200 and qid, str(j(r))[:120])
    qs = c.get("/api/quotes", params={"product": "AO-1010"}).json()
    check("报价出现在报价台账", any(x["id"] == qid for x in qs["items"]), str(qs["total"]))
    check("按牌号聚合比价", any(x["product_code"] == "AO-1010" for x in qs["by_product"]))
    r = c.patch(f"/api/quotes/{qid}", json={"price": 3.60, "reason": "议价"})
    check("PATCH 报价改价", r.status_code == 200 and j(r).get("changed") == 1, str(j(r))[:120])
    r = c.get(f"/api/customers/{CID}/changes")
    check("报价改价留审计", any(x["entity"] == "quotes" for x in j(r)["items"]))
    r = c.delete(f"/api/quotes/{qid}")
    check("DELETE 报价", r.status_code == 200)

    # ---------------------------------------------------------- UP-10 附件台账
    ev = c.get(f"/api/customers/{CID}/timeline").json()["events"][-1]
    EID = ev["id"]
    r = c.patch(f"/api/events/{EID}/attachments",
                json={"files": ["regression-test-quote.pdf"], "mode": "add",
                      "reason": "api_check"})
    check("PATCH 附件 add", r.status_code == 200
          and "regression-test-quote.pdf" in j(r)["attachments"], str(j(r))[:120])
    r = c.patch(f"/api/events/{EID}/attachments",
                json={"files": ["regression-test-quote.pdf"], "mode": "remove"})
    check("PATCH 附件 remove", "regression-test-quote.pdf" not in j(r)["attachments"])

    # ---------------------------------------------------------- UP-13 检索
    marker = "回归测试专用标记烯丙基"
    r = c.post(f"/api/customers/{CID}/events",
               json={"channel": "email", "direction": "out", "event_type": "跟进",
                     "subject": "regression " + marker,
                     "body": "这是一条用于检索回归的记录，" + marker + " 应当能被搜到。"})
    NEW_EID = j(r).get("event_id")
    check("POST 手工事件", r.status_code == 200 and NEW_EID, str(j(r))[:140])
    r = c.get("/api/search", params={"q": marker})
    hits = j(r)["items"]
    check("中文检索命中新事件", any(h["event_id"] == NEW_EID for h in hits),
          f"total={len(hits)}")
    check("检索片段已去掉切字空格", all(" 「" not in (h.get("snip") or "")[:3] for h in hits))
    r = c.get("/api/search", params={"q": marker})
    check("检索重复调幂等", len(j(r)["items"]) == len(hits))
    r = c.get("/api/dossier", params={"file_type": "pdf"})
    check("GET dossier 按类型过滤", r.status_code == 200)

    # ---------------------------------------------------------- UP-14 合并
    conn = APP.get_conn()
    from db import IdGen
    gen = IdGen(conn, "customers", "CUS")      # 同一个生成器连续取号，不会撞
    A = gen.next()
    conn.execute("INSERT INTO customers (id,name,norm_name,country,excluded,created_at)"
                 " VALUES (?,?,?,?,0,datetime('now'))", (A, "Regression Keep Co Ltd", "regressionkeep", "意大利"))
    B = gen.next()
    conn.execute("INSERT INTO customers (id,name,norm_name,country,excluded,created_at)"
                 " VALUES (?,?,?,?,0,datetime('now'))", (B, "Regression Keep", "regressionkeep", "意大利"))
    conn.execute("INSERT INTO contacts (id,customer_id,name,email,is_do_not_send)"
                 " VALUES (?,?,?,?,0)", ("CON-RG1", B, "Dup Person", "dup@regression.test"))
    conn.execute("INSERT INTO events (id,customer_id,channel,direction,event_type,body,source_hash)"
                 " VALUES (?,?,?,?,?,?,?)",
                 ("EVT-RG1", B, "email", "out", "跟进", "dup 事件", "hash-regression-1"))
    conn.commit()
    conn.close()
    check("IdGen 同实例连取不撞号", A != B, f"{A} vs {B}")
    r = c.post("/api/duplicates/merge", json={"keep": A, "drop": B, "reason": "api_check"})
    mv = j(r)
    check("POST 合并主体", r.status_code == 200 and mv.get("moved", {}).get("events") == 1,
          str(r.status_code) + str(mv)[:160])
    conn = APP.get_conn()
    src = conn.execute("SELECT merged_into,excluded FROM customers WHERE id=?", (B,)).fetchone()
    check("被合并方标记 merged_into 并排除",
          src["merged_into"] == A and src["excluded"] == 1, str(dict(src)))
    n_ev = conn.execute("SELECT COUNT(*) FROM events WHERE customer_id=?", (A,)).fetchone()[0]
    check("事件确实转移到保留方", n_ev == 1, f"n={n_ev}")
    lst = c.get("/api/customers", params={"q": "Regression Keep"}).json()["items"]
    check("已合并客户不再出现在列表", all(x["id"] != B for x in lst), str([x["id"] for x in lst]))
    conn.close()
    r = c.get("/api/duplicates/dismissed")
    check("GET 已忽略重复对", r.status_code == 200)

    # ---------------------------------------------------------- UP-15 批量字段
    r = c.post("/api/customers/bulk-fields",
               json={"ids": [A], "fields": {"region": "欧洲", "tz": "Europe/Rome"},
                     "reason": "api_check"})
    check("POST 批量字段", r.status_code == 200 and j(r).get("customers_touched") == 1,
          str(j(r))[:140])
    conn = APP.get_conn()
    row = conn.execute("SELECT region,tz FROM customers WHERE id=?", (A,)).fetchone()
    check("批量字段落库", dict(row) == {"region": "欧洲", "tz": "Europe/Rome"}, str(dict(row)))
    conn.close()
    r = c.patch(f"/api/customers/{A}/fields", json={"fields": {"priority": "A"}})
    check("PATCH 单客户字段", r.status_code == 200, str(j(r))[:120])
    r = c.patch(f"/api/customers/{A}/fields", json={"fields": {"hacker": 1}})
    check("字段白名单拦截", r.status_code == 400, str(r.status_code))

    # ---------------------------------------------------------- UP-08 产品库
    r = c.post("/api/products", json={"code": "RG-TEST-1", "name": "回归测试品",
                                      "cas": "0000-00-0", "category": "测试"})
    check("POST 产品", r.status_code == 200 and j(r).get("created") is True, str(j(r))[:120])
    r = c.post("/api/products", json={"code": "RG-TEST-1", "name": "回归测试品2",
                                      "category": "测试"})
    check("产品 upsert 幂等", j(r).get("created") is False)
    r = c.post("/api/products/bulk", json=[{"code": "RG-TEST-2", "name": "批"},
                                           {"code": "RG-TEST-3", "name": "批"}])
    check("POST 产品批量", j(r).get("upserted") == 2, str(j(r))[:120])

    # ---------------------------------------------------------- UP-19 备份 / 索引
    r = c.post("/api/backups", params={"keep": 2})
    check("POST 备份 VACUUM INTO", r.status_code == 200 and j(r).get("size_kb", 0) > 0,
          str(j(r))[:140])
    r2 = c.post("/api/backups", params={"keep": 2})
    check("同秒重复备份不报错（自动改名）",
          r2.status_code == 200 and j(r2)["file"] != j(r)["file"],
          f"{j(r).get('file')} vs {j(r2).get('file')}")
    r = c.post("/api/reindex")
    check("POST 重建索引", r.status_code == 200 and j(r).get("indexed", 0) > 0, str(j(r))[:120])

    # ---------------------------------------------------------- UP-21 Agent 说明书
    r = c.get("/api/guide")
    gmd = r.text
    check("GET /api/guide 返回 markdown", r.status_code == 200
          and "text/markdown" in (r.headers.get("content-type") or ""),
          f"{r.status_code} {r.headers.get('content-type')}")
    check("guide 含硬约束（牌号/俄伊/退信）",
          all(k in gmd for k in ("不得对外承诺供应", "俄罗斯与伊朗", "不得继续向该地址发送")),
          "缺关键约束")
    gj = c.get("/api/guide", params={"fmt": "json"}).json()
    check("GET /api/guide?fmt=json 结构化",
          gj.get("route_count", 0) >= 55 and any(
              x["method"] == "POST" and x["path"] == "/api/customers" for x in gj["routes"]),
          f"route_count={gj.get('route_count')}")

    # 「文档不许漂移」：手写接口表里的每条 (方法,路径) 都必须真实注册。
    # 这条测试的价值在于 —— 以后谁删了/改了路由却忘了改文档，回归立刻红。
    from router_views import collect_routes
    norm = lambda p: re.sub(r"\{[^}]+\}", "{}", p)          # {cid} 与 {id} 视为同一参数位
    registered = {(m, norm(p)) for m, p in collect_routes()}
    body = gmd.split("## 附：")[0]                            # 只看手写部分，附录是自动生成的
    claimed = set()
    for line in body.splitlines():
        if not line.startswith("|"):
            continue
        cells = [x.strip() for x in line.split("|")]
        if len(cells) < 4 or not re.fullmatch(r"(GET|POST|PUT|PATCH|DELETE)", cells[1]):
            continue
        for m in re.finditer(r"`(/api/[^`]+)`", cells[2]):
            claimed.add((cells[1], norm(m.group(1).split("?")[0])))
    stale = sorted(claimed - registered)
    check("guide 手写接口表无失效路由", not stale, f"文档里有但服务没有：{stale}")
    check("guide 手写接口表覆盖 ≥25 条", len(claimed) >= 25, f"n={len(claimed)}")

    # ---------------------------------------------------------- UP-21 Agent 写入口
    GR = "RG-Agent-" + uuid.uuid4().hex[:6].upper() + " Polymers"
    r = c.post("/api/customers", json={
        "name": GR, "country": "India", "priority": "B",
        "customer_type": "母粒生产商", "status": "背调完成，待发送确认",
        "notes": "回归写入", "profile_md": "# 回归\n\n## 主体\n- 测试用\n",
        "contact": {"name": "R. Test", "role": "Purchase Manager",
                    "email": "rg-agent@rg-agent.test", "level": "A-", "is_primary": 1},
        "event": {"channel": "email", "direction": "out", "event_type": "首轮开发",
                  "occurred_at_bj": "2026-09-01 09:00", "subject": "RG hello",
                  "related_products": ["MCA", "MPP"], "outcome": "等回复"},
    })
    cr = j(r)
    NEWC = cr.get("id")
    check("POST /api/customers 建客户+联系人+事件",
          r.status_code == 200 and cr.get("created") is True and NEWC
          and cr.get("contact_id") and cr.get("event_id"), str(cr)[:180])
    check("新建客户 country 归一（India→印度）",
          c.get(f"/api/customers/{NEWC}").json()["customer"]["country"] == "印度",
          str(c.get(f"/api/customers/{NEWC}").json()["customer"].get("country")))

    r2 = c.post("/api/customers", json={"name": GR})
    check("重复创建被去重（幂等）",
          j(r2).get("created") is False and j(r2).get("id") == NEWC, str(j(r2))[:160])
    r3 = c.post("/api/customers", json={"name": GR, "on_conflict": "error"})
    check("on_conflict=error → 409", r3.status_code == 409, str(r3.status_code))
    r4 = c.post("/api/customers", json={"name": GR, "on_conflict": "update",
                                        "region": "南亚", "reason": "api_check"})
    check("on_conflict=update 覆盖非空字段",
          j(r4).get("created") is False and j(r4).get("updated", 0) >= 1, str(j(r4))[:160])
    r5 = c.post("/api/customers", json={"name": GR, "status": "根本不存在的状态"})
    check("非法 status → 400", r5.status_code == 400, str(r5.status_code))

    # 一次拿全
    fu = j(c.get(f"/api/customers/{NEWC}/full"))
    check("GET /full 八件套齐全",
          all(k in fu for k in ("customer", "profile_markdown", "contacts", "events",
                                "tasks", "quotes", "changes", "taxonomy")), str(list(fu))[:180])
    check("/full 带出背调资料与事件",
          "回归" in fu["profile_markdown"] and len(fu["events"]) >= 1,
          f"md={len(fu['profile_markdown'])} ev={len(fu['events'])}")

    # ---------------------------------------------------------- CRM Email Outbox（步骤 1-2：草稿 + 审批/hash）
    DRAFT_TID = j(c.post(f"/api/customers/{NEWC}/tasks",
                         json={"action": "邮件草稿关联待办（api_check）"})).get("task_id")
    DRAFT_CONTACT = fu["contacts"][0]["id"]
    DRAFT_EMAIL = fu["contacts"][0].get("email")
    r = c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT,
        "task_id": DRAFT_TID,
        "subject": "Draft AO-1010 / UV-531",
        "body_text": "Dear buyer, this is a CRM draft only.",
        "attachments": ["TDS/AO-1010.pdf", "TDS/AO-1010.pdf", "quote.pdf"],
        "send_at_beijing": "2026-09-22 09:00",
        "reason": "api_check",
    })
    dr = j(r)
    EML = dr.get("id")
    item = dr.get("item") or {}
    check("POST 创建邮件草稿", r.status_code == 200 and bool(EML), str(dr)[:180])
    check("草稿自动继承联系人邮箱并进入待批准",
          item.get("to_addr") == DRAFT_EMAIL and item.get("status") == "awaiting_approval"
          and item.get("approval_status") == "awaiting_approval", str(item)[:220])
    INITIAL_HASH = item.get("content_hash") or ""
    check("创建时生成 64 位 content_hash",
          bool(re.fullmatch(r"[0-9a-f]{64}", INITIAL_HASH)), INITIAL_HASH)
    check("未批准时 approval_valid=false", item.get("approval_valid") is False, str(item)[:220])
    check("邮件草稿附件去重并结构化返回",
          item.get("attachments") == ["TDS/AO-1010.pdf", "quote.pdf"], str(item.get("attachments")))

    lst = j(c.get(f"/api/customers/{NEWC}/email-outbox"))
    check("GET 客户邮件草稿列表", lst.get("total", 0) >= 1
          and any(x.get("id") == EML for x in lst.get("items") or []), str(lst)[:160])
    one = j(c.get(f"/api/email-outbox/{EML}"))
    check("GET 单封邮件草稿带联系人/待办", one.get("contact_id") == DRAFT_CONTACT
          and one.get("task_id") == DRAFT_TID and bool(one.get("task_action")), str(one)[:180])

    r = c.patch(f"/api/email-outbox/{EML}", json={
        "subject": "Draft updated",
        "body_text": "Updated body",
        "attachments": ["updated.pdf"],
        "reason": "api_check 修改草稿",
    })
    upd = j(r)
    check("PATCH 邮件草稿", r.status_code == 200 and upd.get("changed", 0) >= 2
          and (upd.get("item") or {}).get("subject") == "Draft updated", str(upd)[:180])
    upd_item = upd.get("item") or {}
    UPDATED_HASH = upd_item.get("content_hash") or ""
    check("修改发送关键内容会重算 content_hash",
          bool(re.fullmatch(r"[0-9a-f]{64}", UPDATED_HASH)) and UPDATED_HASH != INITIAL_HASH,
          f"{INITIAL_HASH[:12]} -> {UPDATED_HASH[:12]}")

    # stale 页面不能批准已经变化的版本（TOCTOU 防护）
    stale = c.post(f"/api/email-outbox/{EML}/approve", json={
        "expected_content_hash": INITIAL_HASH, "approved_by": "api_check"
    })
    check("批准必须绑定当前 hash，陈旧 hash → 409", stale.status_code == 409, str(j(stale))[:160])

    approve = j(c.post(f"/api/email-outbox/{EML}/approve", json={
        "expected_content_hash": UPDATED_HASH, "approved_by": "api_check", "reason": "审批回归"
    }))
    approved_item = approve.get("item") or {}
    check("批准后 status / approval_status = approved",
          approved_item.get("status") == "approved" and approved_item.get("approval_status") == "approved",
          str(approved_item)[:220])
    check("批准 hash 精确绑定当前版本",
          approved_item.get("approval_valid") is True
          and approved_item.get("approved_content_hash") == UPDATED_HASH
          and approved_item.get("content_hash") == UPDATED_HASH,
          str({k: approved_item.get(k) for k in ("content_hash", "approved_content_hash", "approval_valid")}))
    check("批准元数据落库", bool(approved_item.get("approved_at"))
          and approved_item.get("approved_by") == "api_check", str(approved_item)[:220])

    # CRM 关联字段不是发送内容：只换 task_id 不应让批准失效。
    TID_LINK_ONLY = j(c.post(f"/api/customers/{NEWC}/tasks",
                            json={"action": "仅换关联待办（api_check）"})).get("task_id")
    link_patch = j(c.patch(f"/api/email-outbox/{EML}", json={"task_id": TID_LINK_ONLY}))
    link_item = link_patch.get("item") or {}
    check("只改 CRM 关联字段不影响批准",
          link_item.get("approval_valid") is True and link_item.get("content_hash") == UPDATED_HASH,
          str(link_item)[:220])

    # 任何发送关键字段变化必须自动让批准失效，并保留上次批准 hash 便于审计。
    inv = j(c.patch(f"/api/email-outbox/{EML}", json={"subject": "Draft changed after approval"}))
    inv_item = inv.get("item") or {}
    INVALIDATED_HASH = inv_item.get("content_hash") or ""
    check("批准后改 Subject 自动失效",
          inv.get("approval_invalidated") is True
          and inv_item.get("status") == "awaiting_approval"
          and inv_item.get("approval_status") == "awaiting_approval"
          and inv_item.get("approval_valid") is False,
          str(inv)[:260])
    check("失效后保留旧 approved_content_hash 且 current hash 已变化",
          inv_item.get("approved_content_hash") == UPDATED_HASH
          and INVALIDATED_HASH != UPDATED_HASH,
          f"approved={UPDATED_HASH[:12]} current={INVALIDATED_HASH[:12]}")

    reapprove = j(c.post(f"/api/email-outbox/{EML}/approve", json={
        "expected_content_hash": INVALIDATED_HASH, "approved_by": "api_check"
    }))
    check("修改后可重新批准新版本",
          (reapprove.get("item") or {}).get("approval_valid") is True
          and (reapprove.get("item") or {}).get("approved_content_hash") == INVALIDATED_HASH,
          str(reapprove)[:220])

    revoked = j(c.post(f"/api/email-outbox/{EML}/revoke-approval", json={"reason": "撤销回归"}))
    revoked_item = revoked.get("item") or {}
    check("人工撤销批准回到 awaiting_approval",
          revoked_item.get("status") == "awaiting_approval"
          and revoked_item.get("approval_status") == "awaiting_approval"
          and revoked_item.get("approval_valid") is False
          and revoked_item.get("approved_content_hash") is None,
          str(revoked)[:220])
    chg = j(c.get(f"/api/customers/{NEWC}/changes"))
    check("邮件草稿修改进入客户变更历史",
          any(x.get("entity") == "email_outbox" and x.get("entity_id") == EML
              for x in chg.get("items") or []), str(chg)[:160])
    fu_mail = j(c.get(f"/api/customers/{NEWC}/full"))
    full_mail_row = next((x for x in fu_mail.get("email_outbox", []) if x.get("id") == EML), None)
    check("/full 带 email_outbox + approval_valid",
          bool(full_mail_row) and "approval_valid" in full_mail_row,
          str(full_mail_row)[:220])
    check("草稿拒绝跨客户/不存在联系人",
          c.patch(f"/api/email-outbox/{EML}", json={"contact_id": "CON-NOPE"}).status_code == 404)

    # ---------------------------------------------------------- CRM → Email MCP（步骤 3，fake adapter）
    mh = j(c.get("/api/email-mcp/health"))
    check("Email MCP fake health", mh.get("ok") is True and mh.get("service") == "luoke-email-fake", str(mh))

    # 定时发送：未批准不能交给 MCP；批准后保存 msgid/status；可取消。
    sched_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT,
        "task_id": DRAFT_TID,
        "to_addr": DRAFT_EMAIL,
        "subject": "Phase 3 scheduled fake",
        "body_text": "Schedule through fake Email MCP only.",
        "attachments": ["customer-crm/README.md"],
        "send_at_beijing": "2030-01-02 09:00",
    }))
    SCHED_EML = sched_draft.get("id")
    SCHED_HASH = (sched_draft.get("item") or {}).get("content_hash") or ""
    check("未批准邮件不能定时交给 MCP",
          c.post(f"/api/email-outbox/{SCHED_EML}/schedule",
                 json={"expected_content_hash": SCHED_HASH}).status_code == 409)
    sched_approved = j(c.post(f"/api/email-outbox/{SCHED_EML}/approve", json={
        "expected_content_hash": SCHED_HASH, "approved_by": "api_check"
    }))
    check("定时前审批有效", (sched_approved.get("item") or {}).get("approval_valid") is True)
    sched_resp = c.post(f"/api/email-outbox/{SCHED_EML}/schedule", json={
        "expected_content_hash": SCHED_HASH, "reason": "phase3 api_check"
    })
    sched_body = j(sched_resp)
    sched_item = sched_body.get("item") or {}
    check("CRM → Email MCP 定时调用成功",
          sched_resp.status_code == 200 and (sched_body.get("mcp_result") or {}).get("status") == "scheduled",
          str(sched_body)[:260])
    check("定时成功保存 email_mcp_msgid + scheduled 状态",
          sched_item.get("status") == "scheduled"
          and str(sched_item.get("email_mcp_msgid") or "").startswith("fake-")
          and bool(sched_item.get("scheduled_at")), str(sched_item)[:260])
    check("定时任务 external_id=CRM email_outbox.id",
          (sched_body.get("mcp_result") or {}).get("external_id") == SCHED_EML
          and sched_item.get("external_id") == SCHED_EML,
          str(sched_body)[:260])
    check("scheduled 邮件不能重复排程",
          c.post(f"/api/email-outbox/{SCHED_EML}/schedule",
                 json={"expected_content_hash": SCHED_HASH}).status_code == 409)
    cancel_resp = j(c.post(f"/api/email-outbox/{SCHED_EML}/cancel-schedule", json={"reason": "phase3 cancel"}))
    check("取消 Email MCP 定时任务后保留审批",
          (cancel_resp.get("item") or {}).get("status") == "approved"
          and (cancel_resp.get("item") or {}).get("approval_status") == "approved"
          and (cancel_resp.get("item") or {}).get("send_at_beijing") == "2030-01-02 09:00"
          and not (cancel_resp.get("item") or {}).get("email_mcp_msgid")
          and (cancel_resp.get("mcp_result") or {}).get("status") == "cancelled",
          str(cancel_resp)[:240])

    # ---------------------------------------------------------- 发送结果 → CRM（步骤 4，fake adapter）
    # 立即发送：MCP 返回 sent 后同一请求内落终态、Message-ID、事件与客户触达时间。
    send_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT,
        "to_addr": DRAFT_EMAIL,
        "subject": "Phase 4 send-now fake",
        "body_text": "Immediate send through fake Email MCP only.",
    }))
    SEND_EML = send_draft.get("id")
    SEND_HASH = (send_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{SEND_EML}/approve", json={
        "expected_content_hash": SEND_HASH, "approved_by": "api_check"
    }))
    ev_before = len(j(c.get(f"/api/customers/{NEWC}/full")).get("events") or [])
    EMC.set_fake_send_result_for_test({
        "ok": True, "status": "sent", "smtp_message_id": "<fake-immediate@luokechem.test>",
        "sent_at": "2026-09-16 10:00:00", "smtp_status": "sent", "archive_status": "archived"
    })
    send_resp = c.post(f"/api/email-outbox/{SEND_EML}/send-now", json={
        "expected_content_hash": SEND_HASH, "reason": "phase4 api_check"
    })
    EMC.set_fake_send_result_for_test(None)
    send_body = j(send_resp)
    send_item = send_body.get("item") or {}
    check("CRM → Email MCP 立即发送调用成功（fake）",
          send_resp.status_code == 200 and (send_body.get("mcp_result") or {}).get("status") == "sent",
          str(send_body)[:260])
    check("sent 结果自动回写 Outbox 终态",
          send_item.get("status") == "sent"
          and send_item.get("smtp_status") == "sent"
          and send_item.get("archive_status") == "archived"
          and bool(send_item.get("sent_at"))
          and send_item.get("smtp_message_id") == "<fake-immediate@luokechem.test>"
          and send_item.get("needs_attention") == 0,
          str(send_item)[:320])
    check("external_id=CRM email_outbox.id 跨到 Email MCP",
          send_item.get("external_id") == SEND_EML
          and (send_body.get("mcp_result") or {}).get("external_id") == SEND_EML
          and bool(send_item.get("email_mcp_msgid")), str(send_body)[:320])
    check("sent 自动创建 CRM outbound event",
          bool(send_item.get("crm_event_id")), str(send_item)[:260])
    check("sent 自动推进客户状态",
          j(c.get(f"/api/customers/{NEWC}")).get("customer", {}).get("status") == "已发邮件",
          str(j(c.get(f"/api/customers/{NEWC}")).get("customer", {}).get("status")))
    ev_after = len(j(c.get(f"/api/customers/{NEWC}/full")).get("events") or [])
    check("sent 后事件数 +1", ev_after == ev_before + 1, f"events {ev_before}->{ev_after}")
    sent_event = next((x for x in j(c.get(f"/api/customers/{NEWC}/full")).get("events") or []
                       if x.get("id") == send_item.get("crm_event_id")), {})
    check("outbound event 保存 SMTP Message-ID",
          sent_event.get("message_id") == send_item.get("smtp_message_id"), str(sent_event)[:240])
    check("终态 sent 邮件不能二次发送",
          c.post(f"/api/email-outbox/{SEND_EML}/send-now",
                 json={"expected_content_hash": SEND_HASH}).status_code == 409)

    # Phase 5：模拟 Email MCP 已持久化并发送成功，但 CRM 首次 HTTP 调用超时。
    # catch 后必须按 external_id 查询并恢复终态，不能自动再发一次 SMTP。
    timeout_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT, "to_addr": DRAFT_EMAIL,
        "subject": "Phase 5 timeout reconcile fake", "body_text": "Accepted before timeout."
    }))
    TIMEOUT_EML = timeout_draft.get("id")
    TIMEOUT_HASH = (timeout_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{TIMEOUT_EML}/approve", json={
        "expected_content_hash": TIMEOUT_HASH, "approved_by": "api_check"
    }))
    EMC.set_fake_timeout_after_store_for_test(TIMEOUT_EML, {
        "ok": True, "status": "sent", "smtp_message_id": "<timeout-recovered@luokechem.test>",
        "sent_at": "2026-09-16 10:30:00", "smtp_status": "sent", "archive_status": "archived",
        "error": None,
    })
    timeout_resp = c.post(f"/api/email-outbox/{TIMEOUT_EML}/send-now", json={
        "expected_content_hash": TIMEOUT_HASH, "reason": "phase5 timeout recovery"
    })
    timeout_body = j(timeout_resp)
    timeout_item = timeout_body.get("item") or {}
    check("HTTP timeout 后按 external_id 自动核对并恢复 sent",
          timeout_resp.status_code == 200 and timeout_item.get("status") == "sent"
          and timeout_item.get("external_id") == TIMEOUT_EML
          and timeout_item.get("smtp_message_id") == "<timeout-recovered@luokechem.test>"
          and bool(timeout_item.get("email_mcp_msgid"))
          and timeout_item.get("needs_attention") == 0,
          str(timeout_body)[:360])
    replay = EMC.send_now({
        "external_id": TIMEOUT_EML, "to": DRAFT_EMAIL, "cc": "",
        "request_hash": TIMEOUT_HASH,
        "subject": "Phase 5 timeout reconcile fake", "body": "Accepted before timeout.",
        "html": "", "attachments": [], "approved": True,
    })
    check("同 external_id 重提只返回原结果，不产生第二发送",
          replay.get("idempotent_replay") is True
          and replay.get("smtp_message_id") == "<timeout-recovered@luokechem.test>", str(replay)[:260])

    # 若同一个 external_id 在 Email MCP 已绑定到另一版本，请求必须明确 409，且后台查询也不能把旧结果套到新版本。
    conflict_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT, "to_addr": DRAFT_EMAIL,
        "subject": "Phase 5 CRM current version", "body_text": "current CRM body"
    }))
    CONFLICT_EML = conflict_draft.get("id")
    CONFLICT_HASH = (conflict_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{CONFLICT_EML}/approve", json={
        "expected_content_hash": CONFLICT_HASH, "approved_by": "api_check"
    }))
    EMC.send_now({
        "external_id": CONFLICT_EML, "request_hash": "different-approved-version",
        "to": DRAFT_EMAIL, "cc": "", "subject": "different service version",
        "body": "different body", "html": "", "attachments": [], "approved": True,
    })
    conflict_resp = c.post(f"/api/email-outbox/{CONFLICT_EML}/send-now", json={
        "expected_content_hash": CONFLICT_HASH, "reason": "phase5 conflict check"
    })
    conflict_item = j(c.get(f"/api/email-outbox/{CONFLICT_EML}"))
    check("external_id 已绑定不同版本 → 409 且不套用旧发送结果",
          conflict_resp.status_code == 409 and conflict_item.get("status") == "sending"
          and conflict_item.get("needs_attention") == 1 and not conflict_item.get("crm_event_id"),
          str({"resp": j(conflict_resp), "item": conflict_item})[:360])

    # 明确 SMTP failed：必须回写 failed/attention，但不能造已发送事件，也不能完成关联 task。
    FAIL_TID = j(c.post(f"/api/customers/{NEWC}/tasks", json={"action": "phase4 failed send task"})).get("task_id")
    fail_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT, "task_id": FAIL_TID, "to_addr": DRAFT_EMAIL,
        "subject": "Phase 4 failed fake", "body_text": "Must become failed, not sent."
    }))
    FAIL_EML = fail_draft.get("id")
    FAIL_HASH = (fail_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{FAIL_EML}/approve", json={
        "expected_content_hash": FAIL_HASH, "approved_by": "api_check"
    }))
    EMC.set_fake_send_result_for_test({
        "ok": False, "status": "failed", "error": "fake smtp rejected",
        "smtp_status": "failed", "archive_status": "not_attempted"
    })
    fail_resp = c.post(f"/api/email-outbox/{FAIL_EML}/send-now", json={"expected_content_hash": FAIL_HASH})
    EMC.set_fake_send_result_for_test(None)
    fail_item = j(c.get(f"/api/email-outbox/{FAIL_EML}"))
    fail_task = next((x for x in j(c.get(f"/api/customers/{NEWC}/full")).get("tasks") or [] if x.get("id") == FAIL_TID), {})
    check("明确 SMTP failed → HTTP 502 + CRM failed",
          fail_resp.status_code == 502 and fail_item.get("status") == "failed"
          and fail_item.get("needs_attention") == 1 and "fake smtp rejected" in (fail_item.get("error") or ""),
          str(fail_item)[:260])
    check("failed 不创建 sent event / 不完成 task",
          not fail_item.get("crm_event_id") and fail_task.get("status") == "open", str(fail_task)[:180])

    # SMTP 已发但 Sent 归档失败：业务上仍算已发送，创建事件并完成 task；只标归档失败/待处理。
    ARCHIVE_TID = j(c.post(f"/api/customers/{NEWC}/tasks", json={"action": "phase4 archive-fail task", "is_send": 1})).get("task_id")
    archive_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT, "task_id": ARCHIVE_TID, "to_addr": DRAFT_EMAIL,
        "subject": "Phase 4 archive failure fake", "body_text": "SMTP delivered but archive failed."
    }))
    ARCHIVE_EML = archive_draft.get("id")
    ARCHIVE_HASH = (archive_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{ARCHIVE_EML}/approve", json={
        "expected_content_hash": ARCHIVE_HASH, "approved_by": "api_check"
    }))
    EMC.set_fake_send_result_for_test({
        "ok": True, "status": "sent_archive_failed", "error": "fake archive down",
        "smtp_message_id": "<archive-fake@luokechem.test>", "sent_at": "2026-09-16 11:00:00",
        "smtp_status": "sent", "archive_status": "failed"
    })
    archive_resp = c.post(f"/api/email-outbox/{ARCHIVE_EML}/send-now", json={"expected_content_hash": ARCHIVE_HASH})
    EMC.set_fake_send_result_for_test(None)
    archive_item = (j(archive_resp).get("item") or {})
    archive_task = next((x for x in j(c.get(f"/api/customers/{NEWC}/full")).get("tasks") or [] if x.get("id") == ARCHIVE_TID), {})
    check("sent_archive_failed 仍作为真实已发送回写",
          archive_resp.status_code == 200 and archive_item.get("status") == "sent_archive_failed"
          and archive_item.get("smtp_status") == "sent" and archive_item.get("archive_status") == "failed"
          and archive_item.get("needs_attention") == 1 and bool(archive_item.get("crm_event_id")),
          str(archive_item)[:320])
    check("sent_archive_failed 完成关联 task 且禁止重发语义保留",
          archive_task.get("status") == "done" and bool(archive_task.get("sent_event_id")),
          str(archive_task)[:220])

    # 定时任务：Email MCP durable job 到点后由 sync-result 拉取终态并闭环 CRM。
    SYNC_TID = j(c.post(f"/api/customers/{NEWC}/tasks", json={"action": "phase4 scheduled result task", "is_send": 1})).get("task_id")
    sync_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT, "task_id": SYNC_TID, "to_addr": DRAFT_EMAIL,
        "subject": "Phase 4 scheduled sync fake", "body_text": "Scheduled result sync.",
        "send_at_beijing": "2026-09-16 12:00"
    }))
    SYNC_EML = sync_draft.get("id")
    SYNC_HASH = (sync_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{SYNC_EML}/approve", json={
        "expected_content_hash": SYNC_HASH, "approved_by": "api_check"
    }))
    sync_scheduled = j(c.post(f"/api/email-outbox/{SYNC_EML}/schedule", json={"expected_content_hash": SYNC_HASH}))
    SYNC_MSGID = (sync_scheduled.get("item") or {}).get("email_mcp_msgid")
    EMC.set_fake_job_result_for_test(SYNC_MSGID, {
        "ok": True, "status": "sent", "smtp_message_id": "<scheduled-fake@luokechem.test>",
        "sent_at": "2026-09-16 12:00:03", "smtp_status": "sent", "archive_status": "archived",
        "error": None,
    })
    bulk_sync_resp = c.post("/api/email-outbox/sync-results")
    bulk_sync = j(bulk_sync_resp)
    sync_item = j(c.get(f"/api/email-outbox/{SYNC_EML}"))
    sync_task = next((x for x in j(c.get(f"/api/customers/{NEWC}/full")).get("tasks") or [] if x.get("id") == SYNC_TID), {})
    check("后台同款批量轮询：scheduled → sent 自动同步回 CRM",
          bulk_sync_resp.status_code == 200 and bulk_sync.get("changed", 0) >= 1
          and sync_item.get("status") == "sent"
          and sync_item.get("smtp_message_id") == "<scheduled-fake@luokechem.test>"
          and bool(sync_item.get("crm_event_id")), str(bulk_sync)[:320])
    conflict_after_sync = j(c.get(f"/api/email-outbox/{CONFLICT_EML}"))
    check("后台 external_id 核对也拒绝不同 request_hash，不把旧结果套到当前版本",
          conflict_after_sync.get("status") == "sending"
          and conflict_after_sync.get("needs_attention") == 1
          and not conflict_after_sync.get("crm_event_id")
          and "request_hash" in (conflict_after_sync.get("error") or ""),
          str(conflict_after_sync)[:320])
    check("scheduled sent 自动完成关联 task", sync_task.get("status") == "done", str(sync_task)[:180])
    event_count_once = len(j(c.get(f"/api/customers/{NEWC}/full")).get("events") or [])
    sync_again = j(c.post(f"/api/email-outbox/{SYNC_EML}/sync-result"))
    event_count_twice = len(j(c.get(f"/api/customers/{NEWC}/full")).get("events") or [])
    check("重复同步同一终态不重复事件", event_count_once == event_count_twice
          and sync_again.get("already_applied") is True,
          f"events {event_count_once}->{event_count_twice} {str(sync_again)[:140]}")

    # 关联待办在批准后被关闭，发送前最后一道 guard 必须拦截。
    guard_tid = j(c.post(f"/api/customers/{NEWC}/tasks", json={"action": "phase3 guard task"})).get("task_id")
    guard_draft = j(c.post(f"/api/customers/{NEWC}/email-outbox", json={
        "contact_id": DRAFT_CONTACT, "task_id": guard_tid, "to_addr": DRAFT_EMAIL,
        "subject": "Phase 3 guard", "body_text": "Must not dispatch after task closes."
    }))
    GUARD_EML = guard_draft.get("id")
    GUARD_HASH = (guard_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{GUARD_EML}/approve", json={
        "expected_content_hash": GUARD_HASH, "approved_by": "api_check"
    }))
    c.patch(f"/api/tasks/{guard_tid}", json={"status": "done"})
    guard_send = c.post(f"/api/email-outbox/{GUARD_EML}/send-now",
                        json={"expected_content_hash": GUARD_HASH})
    check("发送前关联待办已失效 → 409", guard_send.status_code == 409, str(j(guard_send))[:180])


    # ---------------------------------------------------------- Phase 6 自动退信同步
    # 测试必须与当前生产邮箱游标隔离；api_check 操作的是临时 DB 副本。
    with sqlite3.connect(DB) as dbc:
        dbc.execute("DELETE FROM email_sync_state WHERE scope='bounces:INBOX'")
        dbc.execute("DELETE FROM crm_notifications WHERE dedupe_key='email-bounce-sync-error:INBOX'")

    # 独立测试客户：To 退信、CC/备用地址正常，验证“逐地址退信”不会误伤同封其他收件人。
    BOUNCE_NAME = "RG-Bounce-" + uuid.uuid4().hex[:6].upper()
    bounce_customer = j(c.post("/api/customers", json={
        "name": BOUNCE_NAME, "country": "India", "priority": "B",
        "status": "背调完成，待发送确认",
        "contact": {
            "name": "Bounce Primary", "role": "Purchase Manager",
            "email": "bounce-primary@example.test", "is_primary": 1,
        },
    }))
    BOUNCE_CID = bounce_customer.get("id")
    BOUNCE_CONTACT = bounce_customer.get("contact_id")
    fallback = j(c.post(f"/api/customers/{BOUNCE_CID}/contacts", json={
        "name": "Bounce Fallback", "role": "R&D Manager",
        "email": "bounce-fallback@example.test", "is_fallback": 1,
        "reason": "phase6 api_check",
    }))
    FALLBACK_CONTACT = fallback.get("id")

    bounce_draft = j(c.post(f"/api/customers/{BOUNCE_CID}/email-outbox", json={
        "contact_id": BOUNCE_CONTACT,
        "to_addr": "bounce-primary@example.test",
        "cc": "bounce-fallback@example.test",
        "subject": "Phase 6 permanent DSN",
        "body_text": "Test-only fake outbound for bounce linkage.",
    }))
    BOUNCE_EML = bounce_draft.get("id")
    BOUNCE_HASH = (bounce_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{BOUNCE_EML}/approve", json={
        "expected_content_hash": BOUNCE_HASH, "approved_by": "api_check",
    }))
    bounce_send = j(c.post(f"/api/email-outbox/{BOUNCE_EML}/send-now", json={
        "expected_content_hash": BOUNCE_HASH, "reason": "phase6 fake send",
    }))
    bounce_sent_item = bounce_send.get("item") or {}
    BOUNCE_MID = bounce_sent_item.get("smtp_message_id")

    EMC.set_fake_bounce_records_for_test([
        {"uid": "9100", "kind": "ignored"},
        {
            "uid": "9101", "kind": "bounce",
            "bounces": [{
                "folder": "INBOX", "uid": "9101",
                "recipient": "bounce-primary@example.test",
                "action": "failed", "status_code": "5.1.1",
                "diagnostic": "smtp; 550 user unknown",
                "dsn_message_id": "<dsn-9101@example.test>",
                "original_message_id": BOUNCE_MID,
                "original_subject": "Phase 6 permanent DSN",
                "bounced_at": "2026-09-20 16:00:00",
                "original_recipient_confirmed": True,
            }],
        },
    ])
    bounce_sync_resp = c.post("/api/email-bounces/sync")
    bounce_sync = j(bounce_sync_resp)
    bounce_item = j(c.get(f"/api/email-outbox/{BOUNCE_EML}"))
    bounce_full = j(c.get(f"/api/customers/{BOUNCE_CID}/full"))
    bounce_contacts = {x["id"]: x for x in bounce_full.get("contacts") or []}
    bounce_events = [
        x for x in bounce_full.get("events") or []
        if x.get("event_type") == "退信" and x.get("bounce_addr") == "bounce-primary@example.test"
    ]
    bounce_status = j(c.get("/api/email-bounces/status"))
    recent_bounce = next(
        (x for x in bounce_status.get("recent") or [] if x.get("outbox_id") == BOUNCE_EML),
        {},
    )

    notices = j(c.get("/api/notifications", params={"limit": 100}))
    bounce_notice = next(
        (x for x in notices.get("items") or [] if x.get("bounce_id") == recent_bounce.get("id")),
        {},
    )

    check("自动退信同步读取 fake IMAP 并推进 durable UID cursor",
          bounce_sync_resp.status_code == 200
          and bounce_sync.get("checked") == 2
          and bounce_sync.get("ignored") == 1
          and bounce_sync.get("applied") == 1
          and bounce_sync.get("last_uid") == 9101,
          str(bounce_sync)[:360])
    check("永久 DSN 按 Message-ID + recipient 关联正确 Outbox",
          recent_bounce.get("outbox_id") == BOUNCE_EML
          and recent_bounce.get("match_status") == "applied"
          and recent_bounce.get("original_message_id") == BOUNCE_MID,
          str(recent_bounce)[:360])
    check("退信只禁发失败地址并保留同封 CC/备用地址",
          bounce_contacts[BOUNCE_CONTACT].get("is_do_not_send") == 1
          and bounce_contacts[BOUNCE_CONTACT].get("verify_result") == "退信"
          and bounce_contacts[BOUNCE_CONTACT].get("email_status") == "bounce"
          and bounce_contacts[BOUNCE_CONTACT].get("is_primary") == 0
          and bounce_contacts[FALLBACK_CONTACT].get("is_do_not_send") == 0
          and recent_bounce.get("fallback_contact_id") == FALLBACK_CONTACT,
          str(bounce_contacts)[:420])
    check("单个地址退信 → partial_bounce，不误判整封全部失败",
          bounce_item.get("delivery_status") == "partial_bounce"
          and bounce_item.get("bounced_recipients") == ["bounce-primary@example.test"]
          and bounce_item.get("needs_attention") == 1,
          str(bounce_item)[:360])
    check("永久退信自动创建一条带 bounce_addr/reason 的 CRM 事件",
          len(bounce_events) == 1
          and "550 user unknown" in (bounce_events[0].get("bounce_reason") or "")
          and bounce_events[0].get("message_id") == BOUNCE_MID,
          str(bounce_events)[:360])
    check("永久退信同步生成 CRM 站内信",
          bool(bounce_notice)
          and bounce_notice.get("kind") == "email_bounce"
          and bounce_notice.get("is_read") == 0
          and bounce_notice.get("customer_id") == BOUNCE_CID
          and bounce_notice.get("outbox_id") == BOUNCE_EML
          and "bounce-primary@example.test" in (bounce_notice.get("title") or ""),
          str(bounce_notice)[:420])
    unread_stats = j(c.get("/api/stats"))
    check("顶部统计包含未读系统消息",
          int(unread_stats.get("notifications_unread") or 0) >= 1,
          str(unread_stats.get("notifications_unread")))
    notice_read = c.post(f"/api/notifications/{bounce_notice.get('id')}/read")
    notice_after_read = next(
        (x for x in j(c.get("/api/notifications")).get("items") or []
         if x.get("id") == bounce_notice.get("id")),
        {},
    )
    check("站内信可以标为已读",
          notice_read.status_code == 200 and notice_after_read.get("is_read") == 1,
          str(notice_after_read)[:220])

    event_count_before_resync = len(bounce_full.get("events") or [])
    bounce_sync_again = j(c.post("/api/email-bounces/sync"))
    event_count_after_resync = len(j(c.get(f"/api/customers/{BOUNCE_CID}/full")).get("events") or [])
    check("同一 IMAP UID 再同步不重复退信事件",
          bounce_sync_again.get("checked") == 0
          and event_count_before_resync == event_count_after_resync,
          f"{event_count_before_resync}->{event_count_after_resync} {str(bounce_sync_again)[:180]}")
    bounce_notice_rows = [
        x for x in j(c.get("/api/notifications")).get("items") or []
        if x.get("bounce_id") == recent_bounce.get("id")
    ]
    check("同一退信重复扫描不重复站内信",
          len(bounce_notice_rows) == 1 and bounce_notice_rows[0].get("occurrence_count") == 1,
          str(bounce_notice_rows)[:260])


    # UID 只有在同一 UIDVALIDITY 内稳定。模拟邮箱重建后 generation 变化：
    # worker 必须从 bounded bootstrap window 重新定位，但现有退信证据/事件仍保持幂等。
    with sqlite3.connect(DB) as dbc:
        dbc.execute(
            "UPDATE email_sync_state SET uidvalidity='old-generation', last_uid=9999 WHERE scope='bounces:INBOX'"
        )
    event_count_before_uid_reset = len(j(c.get(f"/api/customers/{BOUNCE_CID}/full")).get("events") or [])
    uid_reset_sync = j(c.post("/api/email-bounces/sync"))
    event_count_after_uid_reset = len(j(c.get(f"/api/customers/{BOUNCE_CID}/full")).get("events") or [])
    check("UIDVALIDITY 变化会重置 UID 游标且不重复退信事件",
          uid_reset_sync.get("after_uid") == 9099
          and uid_reset_sync.get("last_uid") == 9101
          and uid_reset_sync.get("duplicates") == 1
          and event_count_before_uid_reset == event_count_after_uid_reset,
          str(uid_reset_sync)[:320])

    # 退信处理失败必须落持久站内信；成功恢复后自动标记“已恢复”，不能静默漏掉。
    EMC.set_fake_bounce_records_for_test([
        {"uid": "9102", "kind": "error", "error": "simulated IMAP bounce read error"},
    ])
    bounce_fail_resp = c.post("/api/email-bounces/sync")
    fail_notices = j(c.get("/api/notifications")).get("items") or []
    fail_notice = next(
        (x for x in fail_notices if x.get("kind") == "email_bounce_sync_error"),
        {},
    )
    check("退信扫描失败返回 503 且生成站内告警",
          bounce_fail_resp.status_code == 503
          and fail_notice.get("is_read") == 0
          and fail_notice.get("is_resolved") == 0
          and "simulated IMAP bounce read error" in (fail_notice.get("body") or ""),
          str(fail_notice)[:420])

    EMC.set_fake_bounce_records_for_test([])
    bounce_recover_resp = c.post("/api/email-bounces/sync")
    recovered_notice = next(
        (x for x in j(c.get("/api/notifications")).get("items") or []
         if x.get("id") == fail_notice.get("id")),
        {},
    )
    check("退信扫描恢复后保留告警审计并标记已恢复",
          bounce_recover_resp.status_code == 200
          and recovered_notice.get("is_resolved") == 1,
          str(recovered_notice)[:320])

    blocked_draft = j(c.post(f"/api/customers/{BOUNCE_CID}/email-outbox", json={
        "contact_id": BOUNCE_CONTACT,
        "to_addr": "bounce-primary@example.test",
        "subject": "Must be blocked after bounce",
        "body_text": "Never dispatch this.",
    }))
    BLOCKED_EML = blocked_draft.get("id")
    BLOCKED_HASH = (blocked_draft.get("item") or {}).get("content_hash") or ""
    blocked_approve = c.post(f"/api/email-outbox/{BLOCKED_EML}/approve", json={
        "expected_content_hash": BLOCKED_HASH, "approved_by": "api_check",
    })
    check("退信地址后续邮件批准即被 do-not-send 拦截",
          blocked_approve.status_code == 409, str(j(blocked_approve))[:220])


    # ---------------------------------------------------------- Phase 7 普通客户回复同步
    REPLY_NAME = "RG-Reply-" + uuid.uuid4().hex[:6].upper()
    reply_customer = j(c.post("/api/customers", json={
        "name": REPLY_NAME, "country": "South Korea", "priority": "B",
        "status": "背调完成，待发送确认",
        "contact": {
            "name": "Reply Buyer", "role": "Purchase Manager",
            "email": "reply-buyer@example.test", "is_primary": 1,
        },
    }))
    REPLY_CID = reply_customer.get("id")
    REPLY_CONTACT = reply_customer.get("contact_id")
    reply_draft = j(c.post(f"/api/customers/{REPLY_CID}/email-outbox", json={
        "contact_id": REPLY_CONTACT,
        "to_addr": "reply-buyer@example.test",
        "subject": "Phase 7 AO-1010 offer",
        "body_text": "Test-only outbound used for reply linkage.",
    }))
    REPLY_EML = reply_draft.get("id")
    REPLY_HASH = (reply_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{REPLY_EML}/approve", json={
        "expected_content_hash": REPLY_HASH, "approved_by": "api_check",
    }))
    reply_send = j(c.post(f"/api/email-outbox/{REPLY_EML}/send-now", json={
        "expected_content_hash": REPLY_HASH, "reason": "phase7 fake send",
    }))
    REPLY_MID = (reply_send.get("item") or {}).get("smtp_message_id")
    reply_outbox_count_before = len(j(c.get(f"/api/customers/{REPLY_CID}/full")).get("email_outbox") or [])

    EMC.set_fake_reply_records_for_test([
        {
            "uid": "9200", "kind": "reply", "folder": "INBOX",
            "message_id": "<customer-reply-9200@example.test>",
            "in_reply_to": REPLY_MID,
            "references": ["<older-thread@example.test>", REPLY_MID],
            "from_name": "Reply Buyer", "from_addr": "reply-buyer@example.test",
            "to": ["alexli@luokechem.com"], "cc": [],
            "subject": "Re: Phase 7 AO-1010 offer",
            "body_text": "Thanks Alex. Please quote 5 MT CIF Busan and send TDS.",
            "body_truncated": False,
            "attachments": [{
                "filename": "spec.pdf", "content_type": "application/pdf",
                "size": 12345, "content_id": None,
            }],
            "received_at_bj": "2026-09-20 18:30:00",
            "auto_submitted": None,
        },
        {
            "uid": "9201", "kind": "reply", "folder": "INBOX",
            "message_id": "<customer-reply-9201@example.test>",
            "in_reply_to": None,
            "references": [REPLY_MID],
            "from_name": "Reply Buyer", "from_addr": "reply-buyer@example.test",
            "to": ["alexli@luokechem.com"], "cc": [],
            "subject": "Re: Phase 7 AO-1010 offer",
            "body_text": "One more note: pallet packing is preferred.",
            "body_truncated": False, "attachments": [],
            "received_at_bj": "2026-09-20 18:35:00",
            "auto_submitted": None,
        },
        {"uid": "9202", "kind": "bounce"},
        {
            "uid": "9203", "kind": "reply", "folder": "INBOX",
            "message_id": "<unknown-9203@example.test>",
            "in_reply_to": None, "references": [],
            "from_name": "Unknown", "from_addr": "unknown-sender@example.test",
            "to": ["alexli@luokechem.com"], "cc": [],
            "subject": "Unrelated inbound", "body_text": "Do not attach me to a customer.",
            "body_truncated": False, "attachments": [],
            "received_at_bj": "2026-09-20 18:40:00",
        },
    ])
    reply_sync_resp = c.post("/api/email-replies/sync")
    reply_sync = j(reply_sync_resp)
    reply_full = j(c.get(f"/api/customers/{REPLY_CID}/full"))
    reply_events = [
        x for x in reply_full.get("events") or []
        if x.get("event_type") == "客户回复"
        and x.get("message_id") in {
            "<customer-reply-9200@example.test>",
            "<customer-reply-9201@example.test>",
        }
    ]
    reply_status = j(c.get("/api/email-replies/status"))
    recent_9200 = next(
        (x for x in reply_status.get("recent") or [] if x.get("message_id") == "<customer-reply-9200@example.test>"),
        {},
    )
    recent_9201 = next(
        (x for x in reply_status.get("recent") or [] if x.get("message_id") == "<customer-reply-9201@example.test>"),
        {},
    )
    recent_unknown = next(
        (x for x in reply_status.get("recent") or [] if x.get("message_id") == "<unknown-9203@example.test>"),
        {},
    )

    check("普通回复同步使用 fake IMAP，DSN 跳过且未知来件不乱归客户",
          reply_sync_resp.status_code == 200
          and reply_sync.get("checked") == 4
          and reply_sync.get("applied") == 2
          and reply_sync.get("bounces_skipped") == 1
          and reply_sync.get("unmatched") == 1
          and reply_sync.get("last_uid") == 9203
          and not recent_unknown.get("customer_id"),
          str(reply_sync)[:420])
    check("In-Reply-To 精确关联原 Outbox/客户并写 inbound event",
          recent_9200.get("match_status") == "applied"
          and recent_9200.get("match_method") == "in_reply_to"
          and recent_9200.get("customer_id") == REPLY_CID
          and recent_9200.get("outbox_id") == REPLY_EML
          and len(reply_events) == 2,
          str(recent_9200)[:420])
    check("References 回退能关联同一线程且保留正文/附件元数据",
          recent_9201.get("match_method") == "references"
          and "pallet packing" in (recent_9201.get("body_text") or "")
          and (recent_9200.get("attachments") or [{}])[0].get("filename") == "spec.pdf",
          str(recent_9201)[:360])
    check("真实客户回复推进客户状态到已回复，但不自动生成回复草稿",
          reply_full.get("customer", {}).get("status") == "已回复"
          and len(reply_full.get("email_outbox") or []) == reply_outbox_count_before,
          str(reply_full.get("customer"))[:260])
    check("回复同步只入库，不做 AI 意图判断",
          all(not x.get("intent") for x in reply_events),
          str(reply_events)[:420])

    reply_event_count_before = len(reply_full.get("events") or [])
    reply_sync_again = j(c.post("/api/email-replies/sync"))
    reply_event_count_after = len(j(c.get(f"/api/customers/{REPLY_CID}/full")).get("events") or [])
    check("同一 IMAP 回复重复同步不会重复事件",
          reply_sync_again.get("checked") == 0
          and reply_event_count_before == reply_event_count_after,
          f"{reply_event_count_before}->{reply_event_count_after} {str(reply_sync_again)[:220]}")

    # 自动回复必须入库留痕，但不能把客户误判为有效“已回复”。
    AUTO_NAME = "RG-AutoReply-" + uuid.uuid4().hex[:6].upper()
    auto_customer = j(c.post("/api/customers", json={
        "name": AUTO_NAME, "country": "Germany", "priority": "B",
        "status": "背调完成，待发送确认",
        "contact": {
            "name": "Auto Buyer", "role": "Purchase Manager",
            "email": "auto-buyer@example.test", "is_primary": 1,
        },
    }))
    AUTO_CID = auto_customer.get("id")
    AUTO_CONTACT = auto_customer.get("contact_id")
    auto_draft = j(c.post(f"/api/customers/{AUTO_CID}/email-outbox", json={
        "contact_id": AUTO_CONTACT, "to_addr": "auto-buyer@example.test",
        "subject": "Phase 7 auto reply guard", "body_text": "Test-only outbound.",
    }))
    AUTO_EML = auto_draft.get("id")
    AUTO_HASH = (auto_draft.get("item") or {}).get("content_hash") or ""
    j(c.post(f"/api/email-outbox/{AUTO_EML}/approve", json={
        "expected_content_hash": AUTO_HASH, "approved_by": "api_check",
    }))
    auto_send = j(c.post(f"/api/email-outbox/{AUTO_EML}/send-now", json={
        "expected_content_hash": AUTO_HASH, "reason": "phase7 auto reply fake send",
    }))
    AUTO_MID = (auto_send.get("item") or {}).get("smtp_message_id")
    auto_status_before = j(c.get(f"/api/customers/{AUTO_CID}/full")).get("customer", {}).get("status")

    EMC.set_fake_reply_records_for_test([
        {
            "uid": "9204", "kind": "auto_reply", "folder": "INBOX",
            "message_id": "<auto-9204@example.test>", "in_reply_to": AUTO_MID,
            "references": [AUTO_MID],
            "from_name": "Auto Buyer", "from_addr": "auto-buyer@example.test",
            "to": ["alexli@luokechem.com"], "cc": [],
            "subject": "Automatic reply: out of office",
            "body_text": "I am away until next week.",
            "body_truncated": False, "attachments": [],
            "received_at_bj": "2026-09-20 18:45:00",
            "auto_submitted": "auto-replied",
        },
    ])
    auto_sync = j(c.post("/api/email-replies/sync"))
    auto_full = j(c.get(f"/api/customers/{AUTO_CID}/full"))
    auto_events = [
        x for x in auto_full.get("events") or []
        if x.get("message_id") == "<auto-9204@example.test>"
    ]
    check("自动回复入库为非有效回复，不推进客户状态",
          auto_sync.get("auto_replies") == 1
          and len(auto_events) == 1
          and auto_events[0].get("event_type") == "自动回复"
          and auto_events[0].get("intent") == "自动回复"
          and auto_full.get("customer", {}).get("status") == auto_status_before,
          str(auto_events)[:380])


    # 同一 RFC Message-ID 即使因为邮箱复制/移动获得新的 UID，也只能入库一次。
    reply_events_before_mid_dup = len(j(c.get(f"/api/customers/{REPLY_CID}/full")).get("events") or [])
    EMC.set_fake_reply_records_for_test([{
        "uid": "9205", "kind": "reply", "folder": "INBOX",
        "message_id": "<customer-reply-9200@example.test>",
        "in_reply_to": REPLY_MID, "references": [REPLY_MID],
        "from_name": "Reply Buyer", "from_addr": "reply-buyer@example.test",
        "to": ["alexli@luokechem.com"], "cc": [],
        "subject": "Re: Phase 7 AO-1010 offer",
        "body_text": "Duplicate transport copy.", "body_truncated": False,
        "attachments": [], "received_at_bj": "2026-09-20 18:50:00",
    }])
    mid_dup_sync = j(c.post("/api/email-replies/sync"))
    reply_events_after_mid_dup = len(j(c.get(f"/api/customers/{REPLY_CID}/full")).get("events") or [])
    check("不同 IMAP UID 但同 RFC Message-ID 仍保持入库幂等",
          mid_dup_sync.get("duplicates") == 1
          and mid_dup_sync.get("last_uid") == 9205
          and reply_events_before_mid_dup == reply_events_after_mid_dup,
          str(mid_dup_sync)[:280])


    # ---------------------------------------------------------- Phase 8 AI 回复分析
    ai_status_before = j(c.get("/api/email-ai/status"))
    check("AI Provider fake 仅在测试显式开启，后台自动分析默认关闭",
          ai_status_before.get("provider", {}).get("mode") == "fake"
          and ai_status_before.get("provider", {}).get("configured") is True
          and ai_status_before.get("enabled") is False,
          str(ai_status_before)[:320])

    AI_INBOUND = recent_9200.get("id")
    ai_resp = c.post(f"/api/email-inbound/{AI_INBOUND}/analyze", json={"create_draft": True})
    ai_body = j(ai_resp)
    ai = ai_body.get("analysis") or {}
    AI_DRAFT = ai.get("reply_outbox_id")
    ai_draft = j(c.get(f"/api/email-outbox/{AI_DRAFT}")) if AI_DRAFT else {}
    reply_event_after_ai = next(
        (x for x in j(c.get(f"/api/customers/{REPLY_CID}/full")).get("events") or []
         if x.get("message_id") == "<customer-reply-9200@example.test>"),
        {},
    )
    check("AI 分析识别询价/TDS并只使用CRM允许产品",
          ai_resp.status_code == 200
          and ai.get("status") == "analyzed"
          and ai.get("suggested_intent") == "询价"
          and "quote" in (ai.get("requested_actions") or [])
          and "tds" in (ai.get("requested_actions") or [])
          and "AO-1010" in (ai.get("requested_products") or [])
          and not (ai.get("unsupported_products") or []),
          str(ai)[:520])
    check("AI 建议回复进入 awaiting_approval，不自动批准/发送",
          bool(AI_DRAFT)
          and ai_draft.get("status") == "awaiting_approval"
          and ai_draft.get("approval_status") == "awaiting_approval"
          and ai_draft.get("approval_valid") is False
          and ai_draft.get("to_addr") == "reply-buyer@example.test"
          and not ai_draft.get("send_at_beijing")
          and not ai_draft.get("smtp_message_id"),
          str(ai_draft)[:520])
    check("AI 草稿保留固定签名且不凭空生成价格",
          "Alex Li | Qingdao Luoke Chemical Co., Ltd." in (ai_draft.get("body_text") or "")
          and "USD 2.80" not in (ai_draft.get("body_text") or "")
          and "$2.80" not in (ai_draft.get("body_text") or ""),
          (ai_draft.get("body_text") or "")[:420])
    check("AI 建议意图与CRM事实分层：不直接覆盖 inbound event.intent",
          not reply_event_after_ai.get("intent"), str(reply_event_after_ai)[:320])

    ai_again = j(c.post(f"/api/email-inbound/{AI_INBOUND}/analyze", json={"create_draft": True}))
    check("重复AI分析复用同一 analysis/outbox，不重复建草稿",
          (ai_again.get("analysis") or {}).get("reused") is True
          and (ai_again.get("analysis") or {}).get("reply_outbox_id") == AI_DRAFT,
          str(ai_again)[:360])

    # 模拟模型输出越界：清单外产品 + 未经报价源核验的明确价格。
    # 必须停在 needs_review，不能自动形成待批准草稿。
    AIP.set_fake_result_for_test({
        "summary": "客户询问一个未在洛可产品库确认的牌号。",
        "intent": "询价",
        "requested_products": ["CEPPA"],
        "requested_actions": ["quote"],
        "questions": [],
        "suggested_next_step": "人工核验产品和报价来源。",
        "suggested_reply_subject": "Re: Phase 7 AO-1010 offer",
        "suggested_reply_body": "Dear Buyer,\n\nWe can offer CEPPA at USD 2.80/kg.",
        "confidence": 0.9,
        "risk_flags": [],
    })
    risky_resp = c.post(f"/api/email-inbound/{recent_9201.get('id')}/analyze",
                        json={"create_draft": True})
    risky = j(risky_resp).get("analysis") or {}
    AIP.set_fake_result_for_test(None)
    check("AI 清单外产品/价格输出被风控为 needs_review 且不建草稿",
          risky_resp.status_code == 200
          and risky.get("status") == "needs_review"
          and "CEPPA" in (risky.get("unsupported_products") or [])
          and any("unknown_product:CEPPA" == x for x in (risky.get("risk_flags") or []))
          and "price_claim_in_suggested_reply" in (risky.get("risk_flags") or [])
          and not risky.get("reply_outbox_id"),
          str(risky)[:520])

    auto_inbound = next(
        (x for x in j(c.get("/api/email-replies/status")).get("recent") or []
         if x.get("message_id") == "<auto-9204@example.test>"),
        {},
    )
    ai_auto = c.post(f"/api/email-inbound/{auto_inbound.get('id')}/analyze",
                     json={"create_draft": True})
    with sqlite3.connect(DB) as dbc:
        unmatched_row = dbc.execute(
            "SELECT id FROM email_inbound WHERE message_id='<unknown-9203@example.test>'"
        ).fetchone()
    UNMATCHED_INBOUND = unmatched_row[0] if unmatched_row else None
    ai_unmatched = c.post(f"/api/email-inbound/{UNMATCHED_INBOUND}/analyze",
                          json={"create_draft": True}) if UNMATCHED_INBOUND else None
    check("自动回复和未匹配来件禁止进入AI自动分析",
          ai_auto.status_code == 409
          and UNMATCHED_INBOUND is not None
          and ai_unmatched is not None and ai_unmatched.status_code == 409,
          f"auto={ai_auto.status_code} unmatched_id={UNMATCHED_INBOUND} status={getattr(ai_unmatched, 'status_code', None)}")

    # 新增一个唯一匹配真实回复，验证批量分析入口也只生成 awaiting_approval 草稿。
    EMC.set_fake_reply_records_for_test([{
        "uid": "9206", "kind": "reply", "folder": "INBOX",
        "message_id": "<customer-reply-9206@example.test>",
        "in_reply_to": REPLY_MID, "references": [REPLY_MID],
        "from_name": "Reply Buyer", "from_addr": "reply-buyer@example.test",
        "to": ["alexli@luokechem.com"], "cc": [],
        "subject": "Re: Phase 7 AO-1010 offer",
        "body_text": "Could you also send the SDS for AO-1010?",
        "body_truncated": False, "attachments": [],
        "received_at_bj": "2026-09-20 18:55:00",
    }])
    j(c.post("/api/email-replies/sync"))
    ai_batch = j(c.post("/api/email-ai/analyze-pending"))
    ai_status_after = j(c.get("/api/email-ai/status"))
    batch_row = next(
        (x for x in ai_status_after.get("recent") or []
         if x.get("inbound_subject") == "Re: Phase 7 AO-1010 offer"
         and "sds" in (x.get("requested_actions") or [])),
        {},
    )
    batch_draft = j(c.get(f"/api/email-outbox/{batch_row.get('reply_outbox_id')}")) if batch_row.get("reply_outbox_id") else {}
    check("批量AI分析只消费已匹配真实回复并生成未批准草稿",
          ai_batch.get("analyzed", 0) >= 1
          and batch_row.get("status") == "analyzed"
          and batch_draft.get("status") == "awaiting_approval"
          and batch_draft.get("approval_valid") is False,
          f"{str(ai_batch)[:280]} row={str(batch_row)[:280]}")

    check("DELETE 邮件草稿", c.delete(f"/api/email-outbox/{EML}").status_code == 200)
    check("删除后单封草稿 404", c.get(f"/api/email-outbox/{EML}").status_code == 404)

    # 留一封草稿给最后的客户级联删除断言。
    CASCADE_EML = j(c.post(f"/api/customers/{NEWC}/email-outbox",
                          json={"subject": "cascade draft", "body_text": "delete with customer"})).get("id")
    check("级联删除前置草稿创建", bool(CASCADE_EML), str(CASCADE_EML))

    # 背调资料
    r = c.put(f"/api/customers/{NEWC}/profile",
              json={"mode": "append", "heading": "2026-09-13 复核",
                    "markdown": "- 追加一行", "reason": "api_check"})
    ap1 = j(r)
    check("PUT profile append 不覆盖原文",
          r.status_code == 200 and "追加一行" in c.get(f"/api/customers/{NEWC}/profile").json()["markdown"]
          and ap1["after_len"] > ap1["before_len"], str(ap1))
    r = c.put(f"/api/customers/{NEWC}/profile", json={"mode": "replace", "markdown": "只有这一行"})
    check("PUT profile replace 整篇覆盖",
          c.get(f"/api/customers/{NEWC}/profile").json()["markdown"] == "只有这一行", str(j(r)))
    check("非法 mode → 400",
          c.put(f"/api/customers/{NEWC}/profile",
                json={"mode": "wipe", "markdown": "x"}).status_code == 400)

    # 批量录入
    batch = [{"channel": "email", "direction": "out", "event_type": "跟进",
              "occurred_at_bj": "2026-09-08 09:00", "subject": "RG follow-1", "batch": "回归批"},
             {"channel": "email", "direction": "in", "event_type": "客户回复",
              "occurred_at_bj": "2026-09-09 15:20", "intent": "询价",
              "body": "Please quote CIF Nhava Sheva for 5MT."}]
    b1 = j(c.post(f"/api/customers/{NEWC}/events/bulk", json={"events": batch}))
    check("POST events/bulk 写入 2 条",
          b1.get("written") == 2 and b1.get("failed") == 0, str(b1)[:180])
    b2 = j(c.post(f"/api/customers/{NEWC}/events/bulk", json={"events": batch}))
    check("bulk 重复提交全去重", b2.get("written") == 0 and b2.get("duplicated") == 2, str(b2)[:180])
    b3 = j(c.post(f"/api/customers/{NEWC}/events/bulk",
                  json={"events": [{"channel": "email", "direction": "sideways"}]}))
    check("bulk 非法 direction 计 failed 不炸",
          b3.get("failed") == 1 and b3.get("written") == 0, str(b3)[:180])
    check("bulk 空数组 → 400",
          c.post(f"/api/customers/{NEWC}/events/bulk", json={"events": []}).status_code == 400)
    r = c.get("/api/search", params={"q": "Nhava Sheva"})
    check("bulk 写入的事件可被检索", any(h["customer_id"] == NEWC for h in j(r)["items"]),
          f"total={j(r)['total']}")

    # ---------------------------------------------------------- 预约发送闭环
    # 建一条「预约发送」待办 → 完成时确认实际发送时间 → 自动登记 outbound 事件，
    # 让时间线/节奏闭环（is_send 走独立列，不动 kind，见 server/schema.sql）。
    r = c.post(f"/api/customers/{NEWC}/events",
               json={"channel": "email", "direction": "out", "event_type": "跟进",
                     "occurred_at_bj": "2026-09-10 10:00",
                     "create_task": True, "task_action": "预约发送：跟进（api_check）",
                     "task_due": "2026-09-18 00:00", "task_is_send": True})
    evt = j(r)
    check("记录互动可同时建「预约发送」待办",
          r.status_code == 200 and evt.get("task_id"), str(evt)[:160])
    t_ev = next((x for x in j(c.get(f"/api/customers/{NEWC}/full"))["tasks"]
                 if x["id"] == evt.get("task_id")), None)
    check("顺带创建的待办带 is_send=1", bool(t_ev) and t_ev.get("is_send") == 1,
          str((t_ev or {}).get("is_send")))

    r = c.post(f"/api/customers/{NEWC}/tasks",
               json={"action": "预约发送：回复 Pushkar（api_check）",
                     "due_date": "2026-09-17", "is_send": 1})
    tk = j(r)
    SEND_TID = tk.get("task_id")
    check("POST 待办支持 is_send", r.status_code == 200 and tk.get("is_send") == 1, str(tk)[:160])

    fu = j(c.get(f"/api/customers/{NEWC}/full"))
    t_row = next((x for x in fu["tasks"] if x["id"] == SEND_TID), None)
    check("/full 待办带出 is_send=1", bool(t_row) and t_row.get("is_send") == 1,
          str(t_row)[:160] if t_row else "未找到")
    n_ev_before = len(fu["events"])

    SENT_AT = "2026-09-17 11:30:00"
    r = c.post(f"/api/tasks/{SEND_TID}/complete",
               json={"create_event": True, "sent_at": SENT_AT, "channel": "email",
                     "event_type": "跟进",
                     "subject": "回复：AO-1010 / AO-168 / OB-1（api_check）"})
    cp = j(r)
    check("完成预约发送 → 生成事件", r.status_code == 200 and cp.get("event_id"), str(cp)[:160])

    fu = j(c.get(f"/api/customers/{NEWC}/full"))
    t_row = next((x for x in fu["tasks"] if x["id"] == SEND_TID), None)
    check("完成后待办 status=done 且记 sent_event_id",
          bool(t_row) and t_row.get("status") == "done"
          and t_row.get("sent_event_id") == cp.get("event_id"),
          str({k: (t_row or {}).get(k) for k in ("status", "sent_event_id")}))
    ev = next((e for e in fu["events"] if e["id"] == cp.get("event_id")), None)
    check("自动事件为 outbound 且时间=实际发送时间",
          bool(ev) and ev.get("direction") == "out" and ev.get("occurred_at_bj") == SENT_AT,
          str({k: (ev or {}).get(k) for k in ("direction", "occurred_at_bj")}))
    check("自动事件来源可追溯", bool(ev) and "预约发送" in (ev.get("source") or ""),
          (ev or {}).get("source"))
    check("完成预约发送后 last_touch_at 前移",
          fu["customer"].get("last_touch_at") == SENT_AT, fu["customer"].get("last_touch_at"))
    check("完成后事件数 +1", len(fu["events"]) == n_ev_before + 1,
          f"{n_ev_before} → {len(fu['events'])}")

    # 幂等：重开/再次完成不重复登记（复用 sent_event_id）
    r = c.post(f"/api/tasks/{SEND_TID}/complete",
               json={"create_event": True, "sent_at": SENT_AT, "channel": "email"})
    check("再次完成复用同一条事件（幂等）",
          j(r).get("event_id") == cp.get("event_id"), str(j(r))[:160])
    n_ev2 = len(j(c.get(f"/api/customers/{NEWC}/full"))["events"])
    check("幂等后事件数不变", n_ev2 == n_ev_before + 1, str(n_ev2))

    # create_event=false：只完成、不记事件
    TID2 = j(c.post(f"/api/customers/{NEWC}/tasks",
                    json={"action": "仅标记完成（api_check）", "is_send": 1})).get("task_id")
    r = c.post(f"/api/tasks/{TID2}/complete", json={"create_event": False})
    check("create_event=false 只完成不记事件", j(r).get("event_id") is None, str(j(r))[:120])
    t2 = next((x for x in j(c.get(f"/api/customers/{NEWC}/full"))["tasks"] if x["id"] == TID2), None)
    check("create_event=false 待办仍完成",
          bool(t2) and t2.get("status") == "done" and not t2.get("sent_event_id"),
          str((t2 or {}).get("status")))

    # 边界：非法 channel / 不存在待办
    TID3 = j(c.post(f"/api/customers/{NEWC}/tasks",
                    json={"action": "非法渠道（api_check）", "is_send": 1})).get("task_id")
    check("完成时非法 channel → 400",
          c.post(f"/api/tasks/{TID3}/complete",
                 json={"create_event": True, "channel": "carrier-pigeon"}).status_code == 400)
    check("完成不存在的待办 → 404",
          c.post("/api/tasks/TSK-NOPE/complete",
                 json={"create_event": True}).status_code == 404)

    # 标记/取消预约发送（PATCH）
    r = c.patch(f"/api/tasks/{TID3}", json={"is_send": 0})
    t3 = next((x for x in j(c.get(f"/api/customers/{NEWC}/full"))["tasks"] if x["id"] == TID3), None)
    check("PATCH is_send=0 可取消预约发送",
          r.status_code == 200 and (t3 or {}).get("is_send") == 0,
          str((t3 or {}).get("is_send")))

    # 可选：完成时同步客户状态（对应弹框里「同步更新客户状态」）
    TID4 = j(c.post(f"/api/customers/{NEWC}/tasks",
                    json={"action": "同步状态自测（api_check）", "is_send": 1})).get("task_id")
    c.post(f"/api/tasks/{TID4}/complete",
           json={"create_event": True, "sent_at": "2026-09-19 10:00",
                 "channel": "whatsapp", "update_status": "已发WhatsApp"})
    _st = j(c.get(f"/api/customers/{NEWC}"))["customer"]["status"]
    check("完成时可同步客户状态", _st == "已发WhatsApp", str(_st))

    # 悬空指针自愈：删掉自动生成的事件后再「完成」，必须重新补记（不是复用已删 id）
    TID5 = j(c.post(f"/api/customers/{NEWC}/tasks",
                    json={"action": "删事件后重记自测（api_check）", "is_send": 1})).get("task_id")
    cp1 = j(c.post(f"/api/tasks/{TID5}/complete",
                   json={"create_event": True, "sent_at": "2026-09-21 09:00", "channel": "email"}))
    EV1 = cp1.get("event_id")
    check("（自愈前置）完成生成事件", bool(EV1), str(cp1)[:120])
    d = j(c.delete(f"/api/events/{EV1}"))
    check("删事件时清空待办指针", d.get("tasks_unlinked", 0) >= 1, str(d)[:120])
    t5 = next((x for x in j(c.get(f"/api/customers/{NEWC}/full"))["tasks"] if x["id"] == TID5), None)
    check("删事件后 sent_event_id 归空", bool(t5) and not t5.get("sent_event_id"),
          str((t5 or {}).get("sent_event_id")))
    cp2 = j(c.post(f"/api/tasks/{TID5}/complete",
                   json={"create_event": True, "sent_at": "2026-09-21 09:05", "channel": "email"}))
    EV2 = cp2.get("event_id")
    fu5 = j(c.get(f"/api/customers/{NEWC}/full"))
    t5b = next((x for x in fu5["tasks"] if x["id"] == TID5), None)
    ev2 = next((e for e in fu5["events"] if e["id"] == EV2), None)
    # 注：删掉最大 id 后 IdGen(MAX+1) 会复用同一 id，所以不比 id 是否不同，
    # 而是验「指针指回一个真实存在、且时间是本次 sent_at 的新事件」。
    check("删事件后再完成会重新补记并指回有效事件",
          bool(EV2) and bool(t5b) and t5b.get("sent_event_id") == EV2
          and bool(ev2) and ev2.get("occurred_at_bj") == "2026-09-21 09:05",
          f"{EV1} → {EV2} @ {(ev2 or {}).get('occurred_at_bj')}")

    # ------------------------------------ 完成预约发送 → 自动生成「下一步待办」
    # 规则（2026-09-20 修）：锚点 = sent_at ?: due_date ?: 点击时刻；
    # 只认【无回复后续分支】段里「晚于锚点」的绝对北京时间，相对表述（3–5 工作日后）不认。
    AUTO_GR = "自动跟进自测（api_check）"
    AUTO = j(c.post("/api/customers", json={"name": AUTO_GR, "country": "Italy"})).get("id")
    check("（自动跟进前置）建测试客户", bool(AUTO), AUTO_GR)

    # ① 回归：分支段只有「本次发送自己的时间」→ 不得被当成下一节点
    NB_NOTE = ("【触发条件】仅当客户未回信时发送。\n"
               "【时间】北京时间 2026-09-21 15:00 = 客户当地 09:00\n"
               "【无回复后续分支】\n"
               "下一节点：2026-09-21 15:00 北京时间 = 客户当地 09:00\n"
               "动作：本轮就是本次发送本身，没有真正的下一节点\n")
    NB_T = j(c.post(f"/api/customers/{AUTO}/tasks",
                    json={"action": "无下一节点自测（api_check）", "due_date": "2026-09-21 15:00",
                          "is_send": 1, "note": NB_NOTE})).get("task_id")
    cp = j(c.post(f"/api/tasks/{NB_T}/complete", json={"create_event": True, "channel": "email"}))
    check("锚点=due_date：本次发送自己的时间不生成下一步待办",
          cp.get("next_task_id") is None, str(cp)[:180])

    # ② 结构化【无回复后续分支】→ 生成下一步，时间/继承字段/动作均正确
    AUTO_NOTE = ("【触发条件】仅当客户未回信时发送。\n"
                 "【时间】北京时间 2026-09-21 15:00 = 意大利 09:00\n"
                 "【无回复后续分支】\n"
                 "下一节点：2026-09-28 15:30 北京时间 = 意大利 10:30 | 渠道 WhatsApp | 对象 Michele\n"
                 "动作：轻推一次，只问一句是否有需要先看的文件\n"
                 "下一节点：2026-10-05 16:00 北京时间 = 意大利 10:00 | 渠道 Email\n"
                 "动作：发价值资料（COA / 文件齐全性）\n")
    A_T = j(c.post(f"/api/customers/{AUTO}/tasks",
                   json={"action": "自动跟进自测（api_check）", "due_date": "2026-09-21 15:00",
                         "is_send": 1, "note": AUTO_NOTE})).get("task_id")
    c.patch(f"/api/tasks/{A_T}", json={"priority": "A"})
    cp = j(c.post(f"/api/tasks/{A_T}/complete", json={"create_event": True, "channel": "email"}))
    NT1 = cp.get("next_task_id")
    check("完成预约发送 → 自动生成下一步待办", bool(NT1), str(cp)[:200])
    n1 = next((x for x in j(c.get(f"/api/customers/{AUTO}/full"))["tasks"] if x["id"] == NT1), None)
    check("自动待办 due = 分支里第一个晚于锚点的绝对时间",
          bool(n1) and n1.get("due_date") == "2026-09-28 15:30", str((n1 or {}).get("due_date")))
    check("自动待办继承 is_send / priority",
          bool(n1) and n1.get("is_send") == 1 and n1.get("priority") == "A",
          str({k: (n1 or {}).get(k) for k in ("is_send", "priority")}))
    _a1 = (n1 or {}).get("action") or ""
    check("自动待办 action 取该节点自己的「动作」行且已清洗",
          "轻推一次" in _a1 and "触发条件】" not in _a1 and _a1.count("轻推一次") == 1
          and "若无回复，2026-09-28 15:30 后续跟进：轻推一次" in _a1, _a1)

    # ③ 链式：完成自动待办 → 推下一个节点，动作与新节点配对（不照抄上一步）
    cp2 = j(c.post(f"/api/tasks/{NT1}/complete",
                   json={"create_event": True, "sent_at": "2026-09-28 15:30", "channel": "whatsapp"}))
    NT2 = cp2.get("next_task_id")
    n2 = next((x for x in j(c.get(f"/api/customers/{AUTO}/full"))["tasks"] if x["id"] == NT2), None)
    check("链式生成下一个节点",
          bool(n2) and n2.get("due_date") == "2026-10-05 16:00", str((n2 or {}).get("due_date")))
    check("链式生成的动作与节点配对（不照抄上一步）",
          bool(n2) and "价值资料" in (n2.get("action") or "")
          and "轻推一次" not in (n2.get("action") or ""), (n2 or {}).get("action"))

    # ④ 守卫：已有 open 待办时不再生成，保持「每家一个下一动作」
    G_T = j(c.post(f"/api/customers/{AUTO}/tasks",
                   json={"action": "守卫自测（api_check）", "due_date": "2026-09-22 15:00",
                         "is_send": 1, "note": AUTO_NOTE})).get("task_id")
    cp3 = j(c.post(f"/api/tasks/{G_T}/complete", json={"create_event": True, "channel": "email"}))
    check("已有 open 待办时不重复生成", cp3.get("next_task_id") is None, str(cp3)[:160])

    check("DELETE 自动跟进测试客户",
          c.delete(f"/api/customers/{AUTO}", params={"confirm": AUTO_GR}).status_code == 200)


    # ---------------------------------------------------------- Phase 9 半自动跟进
    phase9_now = datetime.datetime.now().replace(microsecond=0)
    phase9_anchor = (phase9_now - datetime.timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    phase9_due = (phase9_now - datetime.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
    phase9_reply_after = (phase9_now + datetime.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")

    FUP_SUFFIX = uuid.uuid4().hex[:8]
    FUP_NAME = "Phase9 Followup " + FUP_SUFFIX
    FUP_DOMAIN = f"phase9fup{FUP_SUFFIX}.com"
    FUP_EMAIL = f"buyer@{FUP_DOMAIN}"
    fup_created = j(c.post("/api/customers", json={
        "name": FUP_NAME, "domain": FUP_DOMAIN, "country": "Germany", "status": "已发邮件",
        "contact": {
            "name": "Phase9 Buyer", "role": "Purchasing Manager",
            "email": FUP_EMAIL, "is_primary": 1,
        },
        "event": {
            "channel": "email", "direction": "out", "event_type": "跟进",
            "occurred_at_bj": phase9_anchor, "subject": "AO-1010 supply from China",
            "body": "Previous AO-1010 introduction.", "related_products": ["AO-1010"],
        },
    }))
    FUP_CID = fup_created.get("id")
    FUP_EVT = fup_created.get("event_id")
    FUP_TID = j(c.post(f"/api/customers/{FUP_CID}/tasks", json={
        "action": "Email follow-up on AO-1010",
        "due_date": phase9_due, "event_id": FUP_EVT, "is_send": 1,
        "note": "渠道 Email。仅在客户仍未回复时跟进 AO-1010。",
    })).get("task_id")
    check("Phase9 前置：创建到期 Email 跟进待办",
          bool(FUP_CID and FUP_EVT and FUP_TID),
          f"{FUP_CID}/{FUP_EVT}/{FUP_TID}")

    fup_status0 = j(c.get("/api/email-followups/status"))
    check("半自动跟进后台默认关闭且 fake provider 仅测试启用",
          fup_status0.get("enabled") is False
          and fup_status0.get("provider", {}).get("mode") == "fake"
          and fup_status0.get("provider", {}).get("configured") is True,
          str(fup_status0)[:360])
    check("到期 open Email 待办进入半自动跟进候选",
          any(x.get("task_id") == FUP_TID for x in fup_status0.get("candidates") or []),
          str((fup_status0.get("candidates") or [])[:4]))

    fup_resp = c.post(f"/api/tasks/{FUP_TID}/generate-followup", json={"create_draft": True})
    fup_gen = j(fup_resp).get("generation") or {}
    FUP_DRAFT = fup_gen.get("outbox_id")
    fup_draft = j(c.get(f"/api/email-outbox/{FUP_DRAFT}")) if FUP_DRAFT else {}
    check("半自动跟进读取上下文并生成清单内产品邮件建议",
          fup_resp.status_code == 200
          and fup_gen.get("status") == "generated"
          and "AO-1010" in (fup_gen.get("focus_products") or [])
          and not (fup_gen.get("unsupported_products") or []),
          str(fup_gen)[:520])
    check("Phase9 只创建 awaiting_approval 草稿且绑定来源 task",
          bool(FUP_DRAFT)
          and fup_draft.get("status") == "awaiting_approval"
          and fup_draft.get("approval_status") == "awaiting_approval"
          and fup_draft.get("approval_valid") is False
          and fup_draft.get("task_id") == FUP_TID
          and fup_draft.get("to_addr") == FUP_EMAIL
          and not fup_draft.get("send_at_beijing")
          and not fup_draft.get("smtp_message_id"),
          str(fup_draft)[:520])
    check("Phase9 草稿包含 China + 固定签名且不编价格",
          "China" in (fup_draft.get("body_text") or "")
          and "Alex Li | Qingdao Luoke Chemical Co., Ltd." in (fup_draft.get("body_text") or "")
          and not re.search(r"(?:USD|EUR|CNY|RMB|GBP)\s*\d|[$€¥£]\s*\d", fup_draft.get("body_text") or "", re.I),
          (fup_draft.get("body_text") or "")[:420])

    fup_again = j(c.post(f"/api/tasks/{FUP_TID}/generate-followup", json={"create_draft": True})).get("generation") or {}
    check("Phase9 同一 task 重跑幂等，不重复生成草稿",
          fup_again.get("reused") is True and fup_again.get("outbox_id") == FUP_DRAFT,
          str(fup_again)[:360])

    # 批准后若客户在 task anchor 之后回复，发送前必须再次拦截。
    approve_fup = c.post(f"/api/email-outbox/{FUP_DRAFT}/approve", json={
        "expected_content_hash": fup_draft.get("content_hash"),
        "approved_by": "api_check", "reason": "phase9 pre-send reply guard",
    })
    check("Phase9 草稿仍必须人工批准", approve_fup.status_code == 200, str(j(approve_fup))[:220])
    inbound_after = c.post(f"/api/customers/{FUP_CID}/events", json={
        "channel": "email", "direction": "in", "event_type": "客户回复",
        "occurred_at_bj": phase9_reply_after, "subject": "Re: AO-1010 supply from China",
        "body": "Thanks, we are reviewing it.",
    })
    check("Phase9 前置：写入 task anchor 后真实客户回复",
          inbound_after.status_code == 200, str(j(inbound_after))[:180])
    blocked_send = c.post(f"/api/email-outbox/{FUP_DRAFT}/send-now", json={
        "expected_content_hash": fup_draft.get("content_hash"),
        "reason": "phase9 must stop after reply",
    })
    check("客户在 anchor 后回复 → 已批准的半自动跟进仍在发送前被阻止",
          blocked_send.status_code == 409
          and "customer_replied_after_anchor" in str(j(blocked_send)),
          str(j(blocked_send))[:420])
    fup_after_reply = j(c.post(f"/api/tasks/{FUP_TID}/generate-followup",
                               json={"create_draft": True})).get("generation") or {}
    check("客户回复后重新生成会落 blocked 审计，不新建草稿",
          fup_after_reply.get("status") == "blocked"
          and fup_after_reply.get("block_reason") == "customer_replied_after_anchor"
          and fup_after_reply.get("outbox_id") == FUP_DRAFT,
          str(fup_after_reply)[:420])

    # 模型输出清单外产品 + 明确价格：needs_review，不能创建草稿。
    RISK_SUFFIX = uuid.uuid4().hex[:8]
    RISK_NAME = "Phase9 Risk " + RISK_SUFFIX
    RISK_DOMAIN = f"phase9risk{RISK_SUFFIX}.com"
    risk_created = j(c.post("/api/customers", json={
        "name": RISK_NAME, "domain": RISK_DOMAIN, "country": "Thailand", "status": "已发邮件",
        "contact": {
            "name": "Risk Buyer", "role": "Procurement",
            "email": f"buyer@{RISK_DOMAIN}", "is_primary": 1,
        },
        "event": {
            "channel": "email", "direction": "out", "event_type": "跟进",
            "occurred_at_bj": phase9_anchor, "subject": "Polymer additives from China",
            "body": "Previous introduction.",
        },
    }))
    RISK_CID, RISK_EVT = risk_created.get("id"), risk_created.get("event_id")
    RISK_TID = j(c.post(f"/api/customers/{RISK_CID}/tasks", json={
        "action": "Email follow-up on requested additives", "due_date": phase9_due,
        "event_id": RISK_EVT, "is_send": 1, "note": "渠道 Email。",
    })).get("task_id")
    AIP.set_fake_result_for_test({
        "summary": "unsafe model output",
        "focus_products": ["CEPPA"],
        "suggested_subject": "Re: Polymer additives from China",
        "suggested_body": "Dear Buyer,\n\nWe can offer CEPPA at USD 2.80/kg from China.",
        "confidence": 0.9, "risk_flags": [],
    })
    risk_gen_resp = c.post(f"/api/tasks/{RISK_TID}/generate-followup", json={"create_draft": True})
    risk_gen = j(risk_gen_resp).get("generation") or {}
    AIP.set_fake_result_for_test(None)
    check("Phase9 清单外产品/模型价格被风控为 needs_review 且不建草稿",
          risk_gen_resp.status_code == 200
          and risk_gen.get("status") == "needs_review"
          and "CEPPA" in (risk_gen.get("unsupported_products") or [])
          and "price_claim_in_followup" in (risk_gen.get("risk_flags") or [])
          and not risk_gen.get("outbox_id"),
          str(risk_gen)[:520])

    # 非 Email / 过期任务不调用模型，直接 blocked。
    WA_TID = j(c.post(f"/api/customers/{RISK_CID}/tasks", json={
        "action": "WhatsApp follow-up", "due_date": phase9_due, "is_send": 1,
        "note": "渠道 WhatsApp。",
    })).get("task_id")
    wa_gen = j(c.post(f"/api/tasks/{WA_TID}/generate-followup",
                      json={"create_draft": True})).get("generation") or {}
    check("WhatsApp 待办不会被 Phase9 自动生成邮件",
          wa_gen.get("status") == "blocked"
          and wa_gen.get("block_reason") == "non_email_channel"
          and not wa_gen.get("outbox_id"),
          str(wa_gen)[:320])

    STALE_SUFFIX = uuid.uuid4().hex[:8]
    STALE_NAME = "Phase9 Stale " + STALE_SUFFIX
    STALE_DOMAIN = f"phase9stale{STALE_SUFFIX}.com"
    stale_created = j(c.post("/api/customers", json={
        "name": STALE_NAME, "domain": STALE_DOMAIN, "country": "Spain", "status": "已发邮件",
        "contact": {
            "name": "Stale Buyer", "role": "Purchasing",
            "email": f"buyer@{STALE_DOMAIN}", "is_primary": 1,
        },
    }))
    STALE_CID = stale_created.get("id")
    stale_due = (phase9_now - datetime.timedelta(days=60)).strftime("%Y-%m-%d %H:%M")
    STALE_TID = j(c.post(f"/api/customers/{STALE_CID}/tasks", json={
        "action": "Email follow-up", "due_date": stale_due, "is_send": 1,
        "note": "渠道 Email。",
    })).get("task_id")
    stale_gen = j(c.post(f"/api/tasks/{STALE_TID}/generate-followup",
                         json={"create_draft": True})).get("generation") or {}
    check("严重逾期 stale task 被阻止，不自动生成旧跟进",
          stale_gen.get("status") == "blocked"
          and stale_gen.get("block_reason") == "stale_overdue_task",
          str(stale_gen)[:320])

    # 批量入口：新增一个干净候选，批量只生成 awaiting_approval。
    BATCH_SUFFIX = uuid.uuid4().hex[:8]
    BATCH_NAME = "Phase9 Batch " + BATCH_SUFFIX
    BATCH_DOMAIN = f"phase9batch{BATCH_SUFFIX}.com"
    batch_created = j(c.post("/api/customers", json={
        "name": BATCH_NAME, "domain": BATCH_DOMAIN, "country": "South Korea", "status": "已发邮件",
        "contact": {
            "name": "Batch Buyer", "role": "Purchasing",
            "email": f"buyer@{BATCH_DOMAIN}", "is_primary": 1,
        },
        "event": {
            "channel": "email", "direction": "out", "event_type": "跟进",
            "occurred_at_bj": phase9_anchor, "subject": "UV-531 from China",
            "body": "Previous UV-531 introduction.", "related_products": ["UV-531"],
        },
    }))
    BATCH_CID, BATCH_EVT = batch_created.get("id"), batch_created.get("event_id")
    BATCH_TID = j(c.post(f"/api/customers/{BATCH_CID}/tasks", json={
        "action": "Email follow-up on UV-531", "due_date": phase9_due,
        "event_id": BATCH_EVT, "is_send": 1, "note": "渠道 Email。跟进 UV-531。",
    })).get("task_id")
    batch_run = j(c.post("/api/email-followups/generate-due"))
    fup_status1 = j(c.get("/api/email-followups/status"))
    batch_row = next((x for x in fup_status1.get("recent") or [] if x.get("task_id") == BATCH_TID), {})
    batch_draft = j(c.get(f"/api/email-outbox/{batch_row.get('outbox_id')}")) if batch_row.get("outbox_id") else {}
    check("Phase9 批量到期入口生成安全草稿且不自动批准/发送",
          batch_run.get("drafts_created", 0) >= 1
          and batch_row.get("status") == "generated"
          and batch_draft.get("status") == "awaiting_approval"
          and batch_draft.get("approval_valid") is False
          and not batch_draft.get("smtp_message_id"),
          f"{str(batch_run)[:260]} row={str(batch_row)[:260]}")


    approval_queue_phase9 = j(c.get("/api/email-approvals"))
    approval_batch = next(
        (x for x in approval_queue_phase9.get("items") or [] if x.get("id") == batch_row.get("outbox_id")),
        {},
    )
    check("集中待审批接口识别半自动跟进来源与关联待办",
          approval_batch.get("source_kind") == "semi_auto_followup"
          and approval_batch.get("followup_generation_id")
          and approval_batch.get("task_id") == BATCH_TID
          and approval_batch.get("customer_id") == BATCH_CID,
          str(approval_batch)[:420])

    # 同客户已有待处理邮件时，新的跟进任务必须 blocked，防止并行重复触达。
    SECOND_TID = j(c.post(f"/api/customers/{BATCH_CID}/tasks", json={
        "action": "Email second follow-up", "due_date": phase9_due, "is_send": 1,
        "note": "渠道 Email。",
    })).get("task_id")
    second_gen = j(c.post(f"/api/tasks/{SECOND_TID}/generate-followup",
                          json={"create_draft": True})).get("generation") or {}
    check("已有 pending/scheduled/sending 邮件时阻止重复生成",
          second_gen.get("status") == "blocked"
          and str(second_gen.get("block_reason") or "").startswith("active_email_outbox:")
          and not second_gen.get("outbox_id"),
          str(second_gen)[:420])

    for cid, name in (
        (FUP_CID, FUP_NAME), (RISK_CID, RISK_NAME),
        (STALE_CID, STALE_NAME), (BATCH_CID, BATCH_NAME),
    ):
        check(f"DELETE Phase9 测试客户 {name}",
              c.delete(f"/api/customers/{cid}", params={"confirm": name}).status_code == 200)

    # ---------------------------------------------------------- 集中待审批邮件
    AQ_SUFFIX = uuid.uuid4().hex[:8]
    AQ_NAME = "Approval Queue " + AQ_SUFFIX
    AQ_DOMAIN = f"approval{AQ_SUFFIX}.com"
    aq_customer = j(c.post("/api/customers", json={
        "name": AQ_NAME, "domain": AQ_DOMAIN, "country": "Malaysia",
        "status": "背调完成，待发送确认",
        "contact": {
            "name": "Approval Buyer", "role": "Purchasing Manager",
            "email": f"buyer@{AQ_DOMAIN}", "is_primary": 1,
        },
    }))
    AQ_CID, AQ_CONTACT = aq_customer.get("id"), aq_customer.get("contact_id")
    aq_draft_resp = c.post(f"/api/customers/{AQ_CID}/email-outbox", json={
        "contact_id": AQ_CONTACT,
        "to_addr": f"buyer@{AQ_DOMAIN}",
        "subject": "Approval queue regression",
        "body_text": "This draft must remain pending until a human approves it.",
        "attachments": ["TDS/AO-1010.pdf"],
    })
    aq_draft = j(aq_draft_resp).get("item") or {}
    AQ_EML = aq_draft.get("id")
    approval_queue = j(c.get("/api/email-approvals"))
    aq_item = next((x for x in approval_queue.get("items") or [] if x.get("id") == AQ_EML), {})
    check("集中待审批 API 汇总 awaiting_approval 并带客户/联系人上下文",
          aq_draft_resp.status_code == 200
          and approval_queue.get("counts", {}).get("awaiting_approval", 0) >= 1
          and aq_item.get("customer_name") == AQ_NAME
          and aq_item.get("contact_name") == "Approval Buyer"
          and aq_item.get("source_kind") == "manual"
          and aq_item.get("approval_valid") is False,
          str(aq_item)[:460])

    aq_approve = c.post(f"/api/email-outbox/{AQ_EML}/approve", json={
        "expected_content_hash": aq_draft.get("content_hash"),
        "approved_by": "api_check",
        "reason": "central approval queue regression",
    })
    approval_after = j(c.get("/api/email-approvals"))
    aq_approved = next((x for x in approval_after.get("items") or [] if x.get("id") == AQ_EML), {})
    check("集中页沿用原审批 API：批准后仍在队列的“已批准待发送”区",
          aq_approve.status_code == 200
          and aq_approved.get("status") == "approved"
          and aq_approved.get("approval_valid") is True
          and approval_after.get("counts", {}).get("approved", 0) >= 1,
          str(aq_approved)[:420])

    aq_patch = c.patch(f"/api/email-outbox/{AQ_EML}", json={
        "subject": "Approval queue regression changed",
        "reason": "central approval edit invalidates approval",
    })
    aq_after_patch = next(
        (x for x in j(c.get("/api/email-approvals")).get("items") or [] if x.get("id") == AQ_EML),
        {},
    )
    check("集中页编辑仍复用 content_hash 机制并自动使批准失效",
          aq_patch.status_code == 200
          and aq_after_patch.get("status") == "awaiting_approval"
          and aq_after_patch.get("approval_valid") is False
          and aq_after_patch.get("content_hash") != aq_draft.get("content_hash"),
          str(aq_after_patch)[:420])

    aq_delete = c.delete(f"/api/email-outbox/{AQ_EML}")
    approval_deleted = j(c.get("/api/email-approvals"))
    check("集中页删除复用原草稿删除接口且队列即时移除",
          aq_delete.status_code == 200
          and not any(x.get("id") == AQ_EML for x in approval_deleted.get("items") or []),
          str(j(aq_delete))[:220])
    check("DELETE 集中待审批测试客户",
          c.delete(f"/api/customers/{AQ_CID}", params={"confirm": AQ_NAME}).status_code == 200)

    # 删除必须显式确认
    check("DELETE 缺 confirm → 400",
          c.delete(f"/api/customers/{NEWC}").status_code == 400)
    check("DELETE confirm 写错 → 400",
          c.delete(f"/api/customers/{NEWC}", params={"confirm": "别家"}).status_code == 400)
    del_customer = c.delete(f"/api/customers/{NEWC}", params={"confirm": GR})
    check("DELETE 正确 confirm → 通过", del_customer.status_code == 200)
    check("客户删除会级联 email_outbox",
          j(del_customer).get("cascaded", {}).get("email_outbox", 0) >= 1,
          str(j(del_customer).get("cascaded")))
    check("删除后 /full 404",
          c.get(f"/api/customers/{NEWC}/full").status_code == 404)
    conn = APP.get_conn()
    n_log = conn.execute("SELECT COUNT(*) FROM change_log WHERE entity='customers'"
                         " AND entity_id=?", (NEWC,)).fetchone()[0]
    conn.close()
    check("客户删除后审计仍保留", n_log > 0, f"n={n_log}")

    # ---------------------------------------------------------- 旧前端兼容
    r = c.get("/api/customers")
    check("兼容 GET /api/customers", r.status_code == 200 and "items" in j(r))
    r = c.get("/api/today")
    check("兼容 GET /api/today", r.status_code == 200 and "overdue" in j(r))
    r = c.get("/api/health")
    check("兼容 GET /api/health", r.status_code == 200)

print()
print(f"通过 {len(OK)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  -", f)
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
