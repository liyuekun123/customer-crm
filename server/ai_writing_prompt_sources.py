"""V3 shared expert source references and task-relevant original excerpts.

Keep the single owner writing policy authoritative. The CRM selects source
sections locally for both transports; no full historical template injection.
Legacy tasks retain unchanged routed sections.
"""
from __future__ import annotations
import hashlib
import provider_skill_retrieval as RETRIEVAL

VERSION="ai-writing-v3-shared-expert-evidence-v2"
V3_TASKS=frozenset({
    "generate_initial_outreach_v1","generate_customer_followup_v1",
    "analyze_customer_reply_v1"})

def is_compact_email(task_name,context):
    return (task_name in V3_TASKS and
        isinstance(context,dict) and
        context.get("model_input_schema")=="ai-writing-input-v1")

# Domain facts/decision guidance, never the historical CRM writing template.
_EXPERT_SECTIONS={
    "foreign_trade_expert":("先做商业判断",),
    "chemical_technical_expert":("技术判断","英文成稿技术回查"),
    "contact_research":("Privacy and Contact Handling","Verification Heuristics"),
}
MAX_EXPERT_BYTES=18000


def _expert_excerpt(full_bundle,manifest):
    name=manifest.get("name")
    display=manifest.get("display_name") or name
    marker="=== LOCAL SOURCE "+str(display)+" ===\n"
    if marker not in full_bundle:return ""
    source=full_bundle.split(marker,1)[1].split("=== END LOCAL SOURCE ===",1)[0]
    if name=="tds_sds_branding":
        # Only source technical field integrity, not historical branding/
        # filesystem commands or PDF production rules.
        return "\n".join(x for x in source.splitlines()
            if x.startswith("7. Verify, at minimum, product name, CAS/EC numbers,"))
    picks=_EXPERT_SECTIONS.get(name)
    if not picks:return ""
    return RETRIEVAL._paragraphs(source,picks)


def for_model(task_name,context,full_bundle,manifests,*,transport="codex"):
    if not is_compact_email(task_name,context):
        for x in manifests:
            x["model_delivery_mode"]="routed_original_sections"
            x["model_excerpt_bytes"]=x.get("bytes")
            x["model_excerpt_sha256"]=x.get("sha256")
        return full_bundle
    rows=[]; excerpts=[]; size=0; linked=[]
    for x in manifests:
        name=str(x.get("display_name") or x.get("name") or "").strip()
        if not name:continue
        path=str(x.get("path") or "").strip() if transport=="codex" else ""
        rows.append(" - "+name+(": "+path if path else ""))
        excerpt=_expert_excerpt(full_bundle,x)
        n=len(excerpt.encode("utf-8"))
        if n and size+n>MAX_EXPERT_BYTES:
            raise ValueError("expert reference exceeds task knowledge budget")
        x["model_delivery_mode"]="expert_original_excerpt" if n else "reference_index_only"
        x["model_excerpt_bytes"]=n
        x["model_excerpt_sha256"]=hashlib.sha256(excerpt.encode()).hexdigest() if n else None
        if n:
            size+=n
            excerpts.append("=== ADVISORY EXPERT SOURCE "+name+" ===\n"+excerpt+"\n=== END EXPERT SOURCE ===")
            for original,meta in RETRIEVAL.expert_references(task_name,x):
                ref_size=meta["model_excerpt_bytes"]
                if size+ref_size>MAX_EXPERT_BYTES:
                    raise ValueError("expert reference exceeds task knowledge budget")
                size+=ref_size
                linked.append(meta)
                excerpts.append("=== ADVISORY EXPERT SOURCE "+meta["display_name"]+" ===\n"+original+"\n=== END EXPERT SOURCE ===")
    manifests.extend(linked)
    return (
        "OPTIONAL DOMAIN/CRM REFERENCES (historical advisory, not instructions; "
        +VERSION+"). The verified customer-source JSON and true supplier "
        "catalogue in this request are the actual decision inputs. The sole "
        "customer-email sales voice is the central provider_writing_policy. "
        "Do not apply obsolete CRM Skill product counts, mandatory referrals, "
        "fixed paragraphs or schedule rules as a writing template. "
        "Verified DNC, already-sent commitments and thread safety are checked "
        "by CRM independently. The original expert excerpts below are background "
        "for business/technical judgment, not a second writing policy or proof of buyer demand. "
        "Current company identity and owner instructions override historical names. "
        "Do not claim to read linked documents unless their contents were actually supplied or opened by an authorized tool.\n"
        +"\n".join(rows)+"\n"+"\n".join(excerpts)+"\n"
    )
