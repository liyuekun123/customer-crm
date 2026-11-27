"""Correct stale Luoke personal-history claims in unapproved Lanjing drafts.

Only pristine AI-generated Lanjing personal-continuity templates are eligible.
Never changes approved/scheduled/sent mail, recipient, attachments or Luoke data.
"""
from __future__ import annotations

import json
import re
from typing import Any

import lanjing_personal_continuity as CONTINUITY
import lanjing_initial_outreach_service as FIRST
import luoke_business_context as LBC
import email_outbox_service as EOS
from db import now_str

_WORKFLOWS={"lanjing-development-activation-v1","selected_legacy_first_touch_v1"}


def _original_template_matches(old: dict, metadata: dict, contact: dict,
                               codes: list[str]) -> bool:
    """Never overwrite any human-edited email, even if it resembles a template."""
    old_stage=str(metadata.get("continuity_stage") or "")
    if old_stage not in {"replied","quoted","sample_discussed","sample_shipped"}:
        return False
    for was_direct in (True,False):
        expected=CONTINUITY.copy_for_customer(
            {"stage":old_stage,"has_personal_relationship":True,
             "recipient_replied":was_direct},contact.get("name"),codes
        )
        text=LBC.ensure_email_signature(expected["body"])
        if (old["subject"]==expected["subject"]
            and old["body_text"]==text
            and old["body_html"]==LBC.ensure_email_html_signature(text)):
            return True
    return False


def scan(conn) -> dict[str,Any]:
    FIRST._scope(conn)
    if LBC.PUBLIC_BRAND!="lanjing":
        raise RuntimeError("仅澜晶客户池可以执行历史关系草稿复核")
    signature=conn.execute(
        "SELECT signature_text,signature_html FROM email_signature_settings WHERE company_id='LANJING'"
    ).fetchone()
    if not signature:
        raise RuntimeError("澜晶签名配置缺失")
    LBC.EMAIL_SIGNATURE_TEXT=signature["signature_text"]
    LBC.EMAIL_SIGNATURE_HTML=signature["signature_html"]
    eligible=[]
    skipped=[]
    rows=[dict(x) for x in conn.execute(
        "SELECT * FROM email_outbox WHERE status='awaiting_approval' "
        "AND approval_status='awaiting_approval' AND approved_content_hash IS NULL ORDER BY id"
    )]
    for old in rows:
        try:
            metadata=json.loads(old.get("ai_metadata_json") or "{}")
            if not isinstance(metadata,dict):
                continue
        except (TypeError,ValueError):
            skipped.append({"id":old["id"],"reason":"metadata_invalid"})
            continue
        if metadata.get("workflow") not in _WORKFLOWS or metadata.get("personal_continuity")!="alex_li":
            continue
        try:
            customer,history=FIRST._facts(conn,old["customer_id"],old["to_addr"])
            if FIRST._restriction_errors(customer,history,old["to_addr"]):
                skipped.append({"id":old["id"],"reason":"customer_suppressed"})
                continue
            profile=CONTINUITY.classify(history,recipient_email=old["to_addr"])
            if profile["has_personal_relationship"]:
                continue
            contact_row=conn.execute(
                "SELECT * FROM contacts WHERE id=? AND customer_id=?",
                (old["contact_id"],old["customer_id"])
            ).fetchone()
            contact=dict(contact_row) if contact_row else {}
            if FIRST._contact_errors(contact):
                skipped.append({"id":old["id"],"reason":"contact_not_verified"})
                continue
            _,products=FIRST._products(conn,history)
            allowed={str(x["code"]).upper():str(x["code"]) for x in products if x.get("code")}
            # Extract all known product codes, including standalone BDP, by
            # their canonical catalog names (product_mentions misses BDP).
            body=str(old.get("body_text") or "")
            old_codes=[code for upper,code in allowed.items()
                       if re.search(r"(?<![A-Za-z0-9-])"+re.escape(code)+r"(?![A-Za-z0-9-])",
                                    body,re.I)]
            old_codes=old_codes[:3]
            if not old_codes or not _original_template_matches(old,metadata,contact,old_codes):
                skipped.append({"id":old["id"],"reason":"human_edit_or_template_mismatch"})
                continue
            new_copy=CONTINUITY.copy_for_customer(profile,contact.get("name"),old_codes)
            new=dict(old)
            new["subject"]=new_copy["subject"]
            new["body_text"]=LBC.ensure_email_signature(new_copy["body"])
            new["body_html"]=LBC.ensure_email_html_signature(new["body_text"])
            if str(old.get("send_at_beijing") or "")[:16]<=now_str()[:16]:
                from agent_work_service import _safe_send_time
                plan=_safe_send_time(customer,"email")
                if not plan.get("send_at_beijing"):
                    skipped.append({"id":old["id"],"reason":"no_verified_client_timezone"})
                    continue
                new["send_at_beijing"]=plan["send_at_beijing"]
                new["send_at_utc"]=None
            metadata.update({
                "personal_continuity":None,"continuity_stage":"first_touch",
                "prior_relationship_unsupported":True,
                "relationship_policy":"strict_verified_personal_exchanges",
                "relationship_repair_source_hash":old["content_hash"],
            })
            new["ai_metadata_json"]=json.dumps(metadata,ensure_ascii=False)
            new["content_hash"]=EOS.compute_content_hash(new)
            blockers=FIRST.approval_errors(conn,new)+EOS.outbound_closing_errors(new,conn=conn)
            if not EOS.signature_payload_consistent(new,conn=conn):
                blockers.append("signature_mismatch")
            if blockers:
                skipped.append({"id":old["id"],"reason":"guard:"+",".join(blockers[:2])})
                continue
            eligible.append((old,new))
        except (ValueError,LookupError,TypeError,KeyError) as exc:
            skipped.append({"id":old["id"],"reason":type(exc).__name__+":"+str(exc)[:100]})
    return {"pairs":eligible,"skipped":skipped}


def repair(conn, *, apply:bool=False) -> dict[str,Any]:
    result=scan(conn)
    pairs=result["pairs"]
    if apply and pairs:
        import services as SV
        conn.execute("BEGIN IMMEDIATE")
        try:
            for old,new in pairs:
                changed=conn.execute(
                    """UPDATE email_outbox SET subject=?,body_text=?,body_html=?,
                       send_at_beijing=?,send_at_utc=?,ai_metadata_json=?,
                       content_hash=?,updated_at=?,
                       approval_status='awaiting_approval',approved_content_hash=NULL,
                       approved_by=NULL,approved_at=NULL
                       WHERE id=? AND status='awaiting_approval'
                       AND approval_status='awaiting_approval'
                       AND approved_content_hash IS NULL
                       AND content_hash=?""",
                    (new["subject"],new["body_text"],new["body_html"],
                     new["send_at_beijing"],new.get("send_at_utc"),
                     new["ai_metadata_json"],new["content_hash"],now_str(),
                     old["id"],old["content_hash"])
                ).rowcount
                if changed!=1:
                    raise RuntimeError("审批草稿已变化，停止操作并回滚")
                SV.log_change(
                    conn,"email_outbox",old["id"],"body_text",
                    "stale_warm_relationship_template","normal_lanjing_first_touch",
                    reason="按最新客户关系强度规则改回澜晶首次开发；原文本无人工编辑；待审批未发送",
                    actor="lanjing_weak_relationship_repair",
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok":True,"eligible":len(pairs),
            "updated":len(pairs) if apply else 0,
            "drafts":[{"id":a["id"],"to":a["to_addr"],"subject":b["subject"],
                       "send_at_beijing":b["send_at_beijing"]}
                      for a,b in pairs],
            "skipped":result["skipped"],
            "sent":False,"approved":False}
