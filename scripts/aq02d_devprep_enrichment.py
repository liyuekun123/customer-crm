"""AQ-02D follow-up: source-backed development preparation, no outreach or promotion.

Adds official Vietnam Duromer contacts as *likely*, never accepted.
Adds bounded category/application/vendor observations as non-purchase evidence.
Safe to repeat if original inserted rows are identical. No Luoke access.
"""
from __future__ import annotations
import argparse
import json
import sqlite3
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
from db import now_str

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
LUOKE=(ROOT/"server/data/luoke_crm.db").resolve()
TARGETS={
 "PRO-0011":("Duromer Products Vietnam Limited","duromer.com","Vietnam"),
 "PRO-0020":("Polymer Asia","polymerasia.com","Vietnam"),
 "PRO-0026":("Monchy","monchy.com","Netherlands"),
 "PRO-0008":("TH MasterPlast Company Limited","thmasterplast.com","Thailand"),
 "PRO-0002":("AIQ Masterbatches y Aditivos","aiq.com.ar","Argentina"),
}
CONTACTS=[
 {"id":"PCO-AQ02D-DUROMER-LUCY","candidate_id":"PRO-0011",
  "name":"Dang Thi Ngoc Xuan (Ms Lucy)","job_title":"General Director, Vietnam",
  "role_type":"management","email":"ngoc.xuan@duromer.com","phone":"+84918063262",
  "source_type":"company_contact_page","source_url":"https://www.duromer.com/vietnam/",
  "source_text":"Official Vietnam office: General Director, Dang Thi Ngoc Xuan (Ms Lucy)",
  "confidence":0.85,"verification_status":"likely","is_gateway":0,
  "verification_reason":"AQ-02D: 官网越南管理层公开信息，尚未证实其负责采购或人工接受此联系人。"},
 {"id":"PCO-AQ02D-DUROMER-TRANG","candidate_id":"PRO-0011",
  "name":"Nguyễn Thi Trang (Ms Trang)","job_title":"Vietnam Sales",
  "role_type":"sales_referral","email":"trang.nguyen@duromer.com","phone":"+84919814062",
  "source_type":"company_contact_page","source_url":"https://www.duromer.com/vietnam/",
  "source_text":"Official Vietnam office: Vietnam Sales, Nguyễn Thi Trang (Ms Trang)",
  "confidence":0.85,"verification_status":"likely","is_gateway":1,
  "gateway_reason":"越南销售渠道，采购引荐需人工确认",
  "verification_reason":"AQ-02D: 官网明确列为越南销售，仅作为可能转介入口，非采购决策人。"},
]
FACTS=[
 ("PEV-AQ02D-PREP-DUROMER","PRO-0011","https://www.duromer.com/vietnam/",
  "官网越南分支披露所在地同奈省 Long Thanh 工业区，生产 PA、PP、ABS、PBT、PC 配混料；添加功能包括 Flame Retardant、Heat & UV stabilisers；公开越南 General Director 与 Sales。","official_manufacturing_and_local_contact",
  "有真实本地加工和公开联系渠道；不代表特定助剂牌号采购"),
 ("PEV-AQ02D-PREP-POLYMER-AO","PRO-0020","https://polymerasia.com/our-products/",
  "官网 Functional Additive Masterbatch 分类明确列 Antioxidant Masterbatch、Processing Aid 等。","official_antioxidant_masterbatch",
  "母粒产能和类别明确，不推定 AO-1010/AO-168 具体外购牌号"),
 ("PEV-AQ02D-PREP-POLYMER-LSZH","PRO-0020","https://polymerasia.com/our-products/lszh-compound/",
  "官网 LSZH/HFFR Compound 面向安全线缆，聚烯烃配方含 ATH、MDH 无机水合阻燃填料；不证明采购 BDP/DBDPE。","official_cable_fr_compound",
  "已公开ATH/MDH路线，与澜晶具体阻燃剂需另行技术匹配"),
 ("PEV-AQ02D-PREP-MONCHY-APP","PRO-0026","https://monchy.com/products/app-flame-retardants/",
  "De Monchy 官网披露与 Presafer 合作提供 APP、MPP、MCA 等阻燃方案，面向工程塑料/线缆/涂料。","official_distributor_incumbent_presafer",
  "现有阻燃产品组合和供应商存在，不能默认需要替代品"),
 ("PEV-AQ02D-PREP-MONCHY-GABRIEL","PRO-0026","https://monchy.com/products/flame-retardant-additives-plastics/",
  "De Monchy 官网披露 Gabriel-Chemie 阻燃母粒合作，主要覆盖 PP、PA、HDPE、PE、PS 等市场。","official_distributor_incumbent_gabriel",
  "渠道已有合作伙伴，须先讨论互补或未覆盖区域/规格"),
 ("PEV-AQ02D-PREP-TH","PRO-0008","https://thmasterplast.com/product/",
  "官网列 THMP-AOX 抗氧化、THMP-UV 紫外稳定、THMP-FR 阻燃母粒；这些是母粒成品型号，不是其已确认外购的原料牌号。","official_additive_masterbatch_families",
  "优先询问配方/采购负责人与原料指标，不虚构采购量"),
 ("PEV-AQ02D-PREP-AIQ","PRO-0002","https://aiq.com.ar/",
  "AIQ 官网公开 adv@aiq.com.ar 联系入口，并自述为 Ampacet 母粒代理及自有薄膜/热成型加工商。","official_contact_existing_supply",
  "官网公开邮箱仍应保留likely，Ampacet渠道与原料自行采购权限未知"),
]

def run(database,apply=False):
    path=Path(database).resolve()
    test=(path.name=="lanjing_qa.db" and path.parent.name.startswith("aq02d_devprep_") and
          path.parent.parent==(ROOT/"backups").resolve())
    if path==LUOKE or not (path==LIVE or test):
        raise ValueError("Refuse non-Lanjing database")
    db=sqlite3.connect(str(path),timeout=12)
    db.row_factory=sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        if db.execute("SELECT count(*) FROM discovery_runs WHERE status='running'").fetchone()[0]:
            raise ValueError("Discovery run active: defer modification")
        if db.execute("SELECT count(*) FROM email_outbox WHERE status IN ('sending','awaiting_confirmation')").fetchone()[0]:
            raise ValueError("Email sending active: defer modification")
        for cid,(name,domain,country) in TARGETS.items():
            row=db.execute("SELECT company_name,domain,country,crm_customer_id FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
            if not row or (row["company_name"],row["domain"],row["country"])!=(name,domain,country) or row["crm_customer_id"]:
                raise ValueError("Unexpected candidate state: "+cid)
        before={t:db.execute("SELECT count(*) FROM "+t).fetchone()[0] for t in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox","prospect_candidates","prospect_product_matches")}
        now=now_str()
        inserted_contacts=0; inserted_evidence=0
        for contact in CONTACTS:
            row=db.execute("SELECT email,verification_status FROM prospect_contacts WHERE id=?",(contact["id"],)).fetchone()
            matches=db.execute("SELECT count(*) FROM prospect_contacts WHERE candidate_id=? AND lower(email)=?",(contact["candidate_id"],contact["email"].lower())).fetchone()[0]
            if row:
                if row["email"]!=contact["email"] or row["verification_status"]!="likely":
                    raise ValueError("Contact record drift: "+contact["id"])
                continue
            if matches:
                raise ValueError("Contact email already represented by another ID: "+contact["email"])
            db.execute("""INSERT INTO prospect_contacts
                (id,candidate_id,name,job_title,role_type,email,phone,is_gateway,gateway_reason,
                 source_type,source_url,source_text,confidence,verification_status,verification_reason,
                 created_at,updated_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (contact["id"],contact["candidate_id"],contact["name"],contact["job_title"],contact["role_type"],
                  contact["email"],contact["phone"],contact.get("is_gateway",0),contact.get("gateway_reason"),
                  contact["source_type"],contact["source_url"],contact["source_text"],
                  contact["confidence"],contact["verification_status"],contact["verification_reason"],now,now))
            inserted_contacts+=1
        for eid,cid,url,statement,typ,limit in FACTS:
            existing=db.execute("SELECT source_url,raw_text FROM prospect_evidence WHERE id=?",(eid,)).fetchone()
            if existing:
                if existing["source_url"]!=url or existing["raw_text"]!=statement:
                    raise ValueError("Evidence immutable record mismatch: "+eid)
                continue
            metadata=json.dumps({"stage":"AQ-02D-development-preparation","kind":typ,
                 "does_not_prove":"supplier_or_raw_additive_purchase_or_exact_SKU",
                 "interpretation_limit":limit,"no_automatic_outbound":True},ensure_ascii=False)
            db.execute("""INSERT INTO prospect_evidence
                (id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,confidence,
                 metadata_json,provenance,observed_at,created_at)
                VALUES(?,?,NULL,'aq02d_development_preparation',?,?,?,?,?,?,?,?)""",
                (eid,cid,url,"AQ-02D 官网研究事实",statement,0.85,metadata,
                 "aq02d:official_public_profile_nonpurchase",now,now))
            inserted_evidence+=1
        after={t:db.execute("SELECT count(*) FROM "+t).fetchone()[0] for t in before}
        if before!=after: raise ValueError("Commercial or original prospect table changed")
        new_contacts=db.execute("""SELECT count(*) FROM prospect_contacts
            WHERE id LIKE 'PCO-AQ02D-DUROMER-%' AND verification_status='likely'""").fetchone()[0]
        if new_contacts!=len(CONTACTS): raise ValueError("Contact acceptability invariant failed")
        outcome={"mode":"applied" if apply else "dry_run","inserted_contacts":inserted_contacts,
                 "inserted_evidence":inserted_evidence,"total_enriched_contacts":new_contacts,
                 "no_commercial_side_effects":True,"sku_purchase_proven":False,"outbound_created":False}
        if apply:db.commit()
        else:db.rollback()
        return outcome
    except Exception:
        db.rollback()
        raise
    finally:db.close()

if __name__=="__main__":
    a=argparse.ArgumentParser()
    a.add_argument("--database",default=str(LIVE))
    a.add_argument("--apply",action="store_true")
    x=a.parse_args()
    print(json.dumps(run(x.database,apply=x.apply),ensure_ascii=False,indent=2))
