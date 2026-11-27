"""AQ-02D: constrained evidence repair for six reviewed Lanjing prospects.

Dry-run by default. Production requires --apply and exact cohort state fences.
No external calls, no promotion, no send, no tasks, no Luoke archive access.
"""
from __future__ import annotations
import argparse
import datetime
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
from db import now_str
import services as SV
from importers.common import norm_name

LIVE = (ROOT / "server/data/lanjing_crm.db").resolve()
ARCHIVE = (ROOT / "server/data/luoke_crm.db").resolve()
EXPECTED = {
    "PRO-0008": ("TH MasterPlast Company Limited", "Thailand"),
    "PRO-0011": ("Support News About Contact Home Duromer Products", "Vietnam"),
    "PRO-0002": ("AIQ Masterbatches y Aditivos", "Argentina"),
    "PRO-0034": ("PolyCompounder", "Turkey"),
    "PRO-0017": ("Vietnam Polymer", "Vietnam"),
    "PRO-0036": ("Turkey Volfac Petro", "Turkey"),
}
PILOTS = ("PRO-0008", "PRO-0020", "PRO-0026")
AUDITS = (
    ("PRO-0008","https://thmasterplast.com/company-profile/",
     "官网地址行同时列出 sales@thmasterplast.com 与网站设计模板邮箱 admin@wedesignthemes.com；后者不是公司邮箱，须拒绝作为业务联系人。",
     "official_self_report","模板服务商邮箱不应被误导入澜晶客户联系人"),
    ("PRO-0011","https://www.duromer.com/change-of-ownership-for-duromer-products/",
     "2025-12-17 集团公告：新成立 Duromer Products Vietnam Limited 承接越南热塑性配混资产；不能据此证明越南独立注册文件和采购授权。",
     "official_group_announcement","更正网页导航标题；新主体法律登记及当地联系人仍待核验"),
    ("PRO-0002","https://aiq.com.ar/",
     "AIQ 官方首页公开 adv@aiq.com.ar，且列明 Ampacet 经销和自营薄膜/成型制造；仅属官网公开转介入口，不等于采购专员。",
     "official_website_contact","标注官网联系路径，继续等待人工接受，不触发自动外联"),
    ("PRO-0034","https://polycompounder.com/about-us/",
     "官网自述中国宁波与伊斯坦布尔办公室及聚合物供应商业务；仍未获得独立土耳其登记主体/真实客户采购证据。",
     "official_company_claim_unverified","从目标买家降为混合角色待核，防止供应商被直接当作买家"),
    ("PRO-0017","https://www.vietnampolymer.com/p/contact.html",
     "网站同时写 Gold Polymer Vietnam Co., Ltd. 与 GOLD GARMENT JOINT STOCK COMPANY，联系信息和地址有重合；法人实体关系未经独立验证。",
     "official_website_conflicting_names","降为国家/主体待核，保留已有联系线索但不授权触达"),
    ("PRO-0036","https://www.volfacpetro.com/",
     "官方产品目录为 PE、PP、PVC、PS、PET 等通用树脂及分销服务，现无目标助剂采购或经销的直接证据。",
     "official_supplier_portfolio","当前不符合澜晶目标助剂采购 ICP，拒绝当前候选；新证据可重新研究"),
)

def rowdict(conn, sql, args):
    row = conn.execute(sql, args).fetchone()
    if row is None:
        raise ValueError("Missing fenced candidate/contact record")
    return dict(row)

def modify(conn, table, pk, updates, reason, *, actor):
    key = "id"
    before = rowdict(conn, f"SELECT * FROM {table} WHERE {key}=?", (pk,))
    edits = dict(updates)
    edits["updated_at"] = now_str()
    conn.execute(
        f"UPDATE {table} SET " + ",".join(f"{column}=?" for column in edits) + f" WHERE {key}=?",
        tuple(edits.values()) + (pk,),
    )
    after = rowdict(conn, f"SELECT * FROM {table} WHERE {key}=?", (pk,))
    SV.log_changes(conn, table, pk, before, after, reason=reason, actor=actor,
                   evidence={"stage":"AQ-02D","manual_send_authorized":False})
    return before, after

def summarize(conn):
    return {t:conn.execute("SELECT count(*) FROM "+t).fetchone()[0]
            for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                      "prospect_candidates","prospect_contacts","prospect_product_matches",
                      "prospect_category_fit_shadow")}
def pilots(conn):
    return {
      p:tuple(conn.execute(
        "SELECT company_name,country,domain,discovery_status,crm_customer_id "
        "FROM prospect_candidates WHERE id=?", (p,)).fetchone())
      for p in PILOTS
    }

def apply_changes(conn):
    actor = "aq02d_evidence_repair"
    c = "prospect_candidates"
    ct = "prospect_contacts"
    _, bad = modify(conn,ct,"PCO-15a6e8529805",{
        "verification_status":"rejected", "is_gateway":0,"is_primary":0,
        "verification_reason":"AQ-02D: admin@wedesignthemes.com 是官网模板设计商邮箱，不属于 TH MasterPlast；不得作为客户联系人。"
    },"AQ-02D 排除官网模板供应商邮箱",actor=actor)
    assert bad["verification_status"] == "rejected"
    modify(conn,c,"PRO-0011",{
        "company_name":"Duromer Products Vietnam Limited",
        "normalized_name":norm_name("Duromer Products Vietnam Limited"),
        "country_validation_status":"likely",
        "country_validation_reason":"AQ-02D: 2025-12-17 Duromer 集团公告明确新越南主体，但缺越南独立工商登记及当地采购联系人证明。",
    },"AQ-02D 更正 Duromer 越南主体网页标题，保留工商核验缺口",actor=actor)
    modify(conn,ct,"PCO-7f3343513eb3",{
        "verification_status":"likely","is_gateway":0,"is_primary":0,
        "verification_reason":"AQ-02D: Brendan Jones 官网标注负责澳大利亚 NSW/QLD 技术销售，尚不能认为是越南主体可直接转介联系人。",
    },"AQ-02D 跨国家业务联系人降为区域待核",actor=actor)
    modify(conn,ct,"PCO-27681d93399a",{
        "role_type":"sales_referral","is_gateway":1,
        "verification_reason":"AQ-02D: adv@aiq.com.ar 在 AIQ 官方首页 Contact 公开；仅官网通用转介，尚未人工接受或验证为采购专员。",
        "source_text":"官网 Contact 栏明确显示 adv@aiq.com.ar",
    },"AQ-02D 确认公开联系路径但保留 likely 及人工接受",actor=actor)
    modify(conn,c,"PRO-0034",{
        "buyer_fit":"mixed_peer_buyer",
        "buyer_fit_reason":"AQ-02D：PolyCompounder 官网自述中国/土耳其聚合物及添加剂供应端角色；独立土耳其采购实体、真实采购活动尚未证实。",
        "country_validation_status":"likely",
        "country_validation_reason":"官网声明土耳其办公室但未核实土耳其注册法律主体与进口资格。",
    },"AQ-02D 供应端与买家类型纠偏",actor=actor)
    modify(conn,c,"PRO-0017",{
        "country_validation_status":"likely",
        "country_validation_reason":"AQ-02D：网站联系人页同时列出 Gold Polymer Vietnam Co., Ltd 和 GOLD GARMENT JSC，法律关系未经独立核验。",
    },"AQ-02D 冲突主体名称待核，保留 Vietnam Polymer 别名",actor=actor)
    modify(conn,c,"PRO-0036",{
        "discovery_status":"rejected",
        "contact_research_outcome":"aq02d_non_target_commodity_resin_supplier",
        "next_contact_review_at":None,
        "hold_reason":"AQ-02D 当前非目标助剂买家：官网主营通用树脂分销，未见 AO/UV/HALS/FR 采购或代理证据。新证据可人工恢复。",
        "buyer_fit_reason":"AQ-02D：仅有 PE/PP/PVC/PS/PET 通用树脂销售和物流服务证据，当前不属于目标助剂采购 ICP。",
    },"AQ-02D 严格非目标客户过滤，停止低质量自动回流",actor=actor)
    for id,url,claim,relation,limitation in AUDITS:
        eid="PEV-AQ02D-"+id
        existing=conn.execute("SELECT 1 FROM prospect_evidence WHERE id=?",(eid,)).fetchone()
        if existing: raise ValueError("AQ-02D evidence already inserted; refuse duplicate run")
        meta=json.dumps({
          "audit_stage":"AQ-02D","type":"public_company_fact",
          "source_kind":relation,"interpretation_limit":limitation,
          "does_not_prove":"raw_additive_purchase_or_target_sku",
          "no_outbound_authorization":True,
        },ensure_ascii=False)
        stamp=now_str()
        conn.execute("""INSERT INTO prospect_evidence
             (id,candidate_id,product_code,evidence_type,source_url,source_title,
              raw_text,confidence,metadata_json,provenance,observed_at,created_at)
             VALUES(?,?,NULL,'aq02d_identity_audit',?,?,?,?,?,?,?,?)""",
             (eid,id,url,"AQ-02D 人工证据核查",claim,0.85,meta,
              "aq02d:official_fact_with_limits",stamp,stamp))
    return {"changed_candidates":["PRO-0011","PRO-0034","PRO-0017","PRO-0036"],
            "changed_contacts":["PCO-15a6e8529805","PCO-7f3343513eb3","PCO-27681d93399a"],
            "appended_audits":len(AUDITS)}

def run(path, apply=False):
    candidate_path=Path(path).resolve()
    backup_allowed=(candidate_path.name=="lanjing_test.db"
                    and candidate_path.parent.name.startswith("aq02d_")
                    and candidate_path.parent.parent == (ROOT/"backups").resolve())
    if candidate_path == ARCHIVE or not (candidate_path == LIVE or backup_allowed):
        raise ValueError("Only Lanjing operational DB or exact AQ-02D test copy is allowed")
    conn=sqlite3.connect(str(candidate_path),timeout=15)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        if conn.execute("SELECT count(*) FROM discovery_runs WHERE status='running'").fetchone()[0]:
            raise ValueError("Discovery is running; do not modify evidence")
        if conn.execute("SELECT count(*) FROM email_outbox WHERE status IN ('sending','awaiting_confirmation')").fetchone()[0]:
            raise ValueError("Email sending is running; do not modify evidence")
        for pid,(name,country) in EXPECTED.items():
            p=rowdict(conn,"SELECT company_name,country,discovery_status FROM prospect_candidates WHERE id=?",(pid,))
            if p["company_name"]!=name or p["country"]!=country or p["discovery_status"]=="promoted_to_crm":
                raise ValueError(f"Concurrent / unexpected candidate drift {pid}")
        assert rowdict(conn,"SELECT email,verification_status FROM prospect_contacts WHERE id=?",
                       ("PCO-15a6e8529805",)) == {"email":"admin@wedesignthemes.com","verification_status":"accepted"}
        assert rowdict(conn,"SELECT email,verification_status FROM prospect_contacts WHERE id=?",
                       ("PCO-27681d93399a",)) == {"email":"adv@aiq.com.ar","verification_status":"likely"}
        before=summarize(conn)
        oldpilot=pilots(conn)
        outcome=apply_changes(conn)
        after=summarize(conn)
        assert before==after,("No commercial/lead table counts should change",before,after)
        assert oldpilot==pilots(conn), "AQ-02C pilot data altered"
        assert conn.execute("SELECT count(*) FROM prospect_evidence WHERE provenance='aq02d:official_fact_with_limits'").fetchone()[0]==6
        assert conn.execute("SELECT verification_status FROM prospect_contacts WHERE id='PCO-27681d93399a'").fetchone()[0]=="likely"
        assert conn.execute("SELECT discovery_status FROM prospect_candidates WHERE id='PRO-0036'").fetchone()[0]=="rejected"
        result={"mode":"applied" if apply else "dry_run","counts_before":before,
                "counts_after":after,"commercial_and_pilot_unchanged":True,**outcome}
        if apply:conn.commit()
        else:conn.rollback()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--database",default=str(LIVE))
    parser.add_argument("--apply",action="store_true")
    options=parser.parse_args()
    print(json.dumps(run(options.database,apply=options.apply),ensure_ascii=False,indent=2))
