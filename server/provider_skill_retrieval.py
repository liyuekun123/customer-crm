"""Task-scoped, source-backed retrieval for the isolated semantic Provider.

Do not give the model a general-purpose shell, live CRM DB or filesystem
tool. Read only allowlisted local instruction files in the trusted Python
caller, then transmit the *relevant original paragraphs*, with provenance.
No scripts, dynamic imports, network research or customer mutations.
"""
from __future__ import annotations

import functools
import hashlib
from pathlib import Path

VERSION="source-backed-skill-sections-v1"

# Exact h2/h3 titles identify SOURCE sections, not invented paraphrases.
_MAIN_COMMON=(
    "2.2 分清事实、计划与推断",
    "3.2 排除与暂停",
    "4. 联系人与渠道判断",
    "5.1 产品边界",
    "6.1 禁止无效跟进",
)
_MAIN_EMAIL=(
    "6.2 按业务阶段选择动作",
    "7.1 邮件",
)
_MAIN_CLASSIFY=("3.1 项目级去重",
    "3.2.1 第三方商家页与目标客户身份门禁",
    "3.3 背调完成条件")
_FOREIGN_TRADE=(
    "最高优先原则：所有客户可见文案先过外贸专家门禁",
    "先做商业判断",
    "写作方法",
)
_CONTACT=(
    "Pre-Outreach Contact Recheck",
    "Privacy and Contact Handling",
    "Verification Heuristics",
    "Outreach Guidance",
)
_CHEMICAL=("技术判断","英文成稿技术回查")
_BRANDING=("Mandatory integrity checks",)
_LEGACY_FIRST_TOUCH=(
    "3. “澜晶初次开发”策略（覆盖原技能“换联系人不等于首次开发”的公司全局口径）",
    "5. Company-aware 发送与历史保护",
)


@functools.lru_cache(maxsize=48)
def _read(pathname:str,mtime_ns:int,size:int):
    src=Path(pathname).read_text(encoding="utf-8")
    data=src.encode("utf-8")
    return src,hashlib.sha256(data).hexdigest(),len(data)


def _source(path:Path):
    from postgres_writer_source_versions import pinned_source
    pinned,raw=pinned_source(path)
    if pinned:
        if raw is None:raise FileNotFoundError("Required local routed skill unavailable: "+str(path))
        src=raw.decode("utf-8").replace("\r\n","\n").replace("\r","\n")
        data=src.encode("utf-8")
        return src,hashlib.sha256(data).hexdigest(),len(data)
    if not path.is_file():
        raise FileNotFoundError("Required local routed skill unavailable: "+str(path))
    st=path.stat()
    return _read(str(path.resolve()),st.st_mtime_ns,st.st_size)


def _paragraphs(markdown:str,headings:tuple[str,...]):
    """Collect original heading+body until next peer/parent heading.

    This is a small Markdown structural parser, not semantic guessing.
    """
    lines=markdown.splitlines(keepends=True)
    wanted=set(headings)
    found=set()
    taken=[]
    active_level=None
    for line in lines:
        striped=line.lstrip()
        if striped.startswith("#"):
            marks=len(striped)-len(striped.lstrip("#"))
            if len(striped)>marks and striped[marks]==" ":
                title=striped[marks+1:].strip()
                if active_level is not None and marks<=active_level:
                    active_level=None
                if title in wanted:
                    active_level=marks
                    found.add(title)
        if active_level is not None:
            taken.append(line)
    missing=wanted-found
    if missing:
        raise ValueError("Required skill section missing: "+", ".join(sorted(missing)))
    return "".join(taken).strip()


def _selectors(task_name:str,skill:str):
    if skill=="luoke_crm_maintain":
        if task_name=="classify_prospect_relevance_v1":
            return ("2.2 分清事实、计划与推断",
                    "3.2 排除与暂停")+_MAIN_CLASSIFY
        if task_name=="classify_inbound_inquiry_v1":
            return ("2.2 分清事实、计划与推断",
                    "3.2 排除与暂停")
        if task_name.startswith("generate_") or task_name.startswith(
                "classify_inbound_"):
            selected=tuple(x for x in _MAIN_COMMON
                           if x!="5.1 产品边界"
                           or "technical" not in task_name)
            return selected+_MAIN_EMAIL
        return _MAIN_COMMON
    if skill=="foreign_trade_expert":
        extra=("询价与自动报价的专门规则",) if (
            "inbound" in task_name or "customer_followup" in task_name) else ()
        return _FOREIGN_TRADE+extra
    if skill=="contact_research":
        if task_name=="classify_prospect_relevance_v1":
            return ("Privacy and Contact Handling",
                    "Verification Heuristics")
        return _CONTACT
    if skill=="chemical_technical_expert":return _CHEMICAL
    if skill=="tds_sds_branding":return _BRANDING
    raise ValueError("Unknown routed skill: "+skill)


def assemble(route:dict,paths:dict,*,mandatory_core:str,display:dict):
    task_name=str(route.get("task_name") or "")
    sections=[mandatory_core]
    manifest=[]
    for name in route.get("skills") or ():
        path=Path(str(paths.get(name) or ""))
        raw,sha,source_bytes=_source(path)
        picks=_selectors(task_name,name)
        excerpt=_paragraphs(raw,picks)
        sections.append(
            f"=== LOCAL SOURCE {display.get(name,name)} ===\n"
            f"Source file: {path.name}; selected sections: "
            f"{', '.join(picks)}\n"
            f"{excerpt}\n=== END LOCAL SOURCE ===")
        manifest.append({
            "name":name,"display_name":display.get(name,name),
            "path":str(path),"source_bytes":source_bytes,
            "source_sha256":sha,"selected_sections":list(picks),
            "bytes":len(excerpt.encode("utf-8")),
            "sha256":hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
            "source_backed_sections":True,
        })
        if name=="luoke_crm_maintain" and task_name in (
            "generate_initial_outreach_v1",
            "generate_linkedin_outreach_v1",
            "generate_bounce_recovery_whatsapp_v1"):
            ref=path.parent/"references/lanjing-legacy-knowledge-and-first-touch.md"
            raw_ref,ref_sha,ref_size=_source(ref)
            # Original, authoritative transition rules, not a hand-authored
            # 800-byte summary. CRM current customer history remains in JSON.
            selection=_paragraphs(raw_ref,_LEGACY_FIRST_TOUCH)
            sections.append(
                "=== LOCAL SOURCE lanjing-first-touch-reference ===\n"+
                selection+"\n=== END LOCAL SOURCE ===")
            manifest.append({
                "name":"luoke_crm_maintain_lanjing_transition",
                "display_name":"Lanjing legacy-history and first-touch",
                "path":str(ref),"source_bytes":ref_size,
                "source_sha256":ref_sha,
                "selected_sections":list(_LEGACY_FIRST_TOUCH),
                "bytes":len(selection.encode("utf-8")),
                "sha256":hashlib.sha256(selection.encode()).hexdigest(),
                "source_backed_sections":True,
            })
    return "\n\n".join(sections),manifest


# Explicit original reference allowlist; never discover arbitrary filesystem
# paths from an external model or from customer content.
EXPERT_REFERENCE_SECTIONS={
    "foreign_trade_expert":{
        "follow_up_playbook.md":("先确定谁需要行动","有理由的再次发送"),
        "pricing_and_terms.md":("谈判判断",)},
    "chemical_technical_expert":{
        "application-methods.md":("替代与牌号比较","添加量与验证方案"),
        "evidence-standard.md":("数值与承诺边界",)},
}


def expert_references(task_name,manifest):
    name=manifest.get("name")
    specs=EXPERT_REFERENCE_SECTIONS.get(name,{})
    if name=="foreign_trade_expert" and task_name not in (
            "generate_customer_followup_v1","analyze_customer_reply_v1"):
        return []
    out=[]
    for filename,picks in specs.items():
        path=Path(manifest["path"]).parent/"references"/filename
        raw,sha,source_bytes=_source(path)
        excerpt=_paragraphs(raw,picks)
        digest=hashlib.sha256(excerpt.encode()).hexdigest()
        out.append((excerpt,{"name":name+":"+filename,"display_name":filename,
            "path":str(path),"source_bytes":source_bytes,"source_sha256":sha,
            "selected_sections":list(picks),"bytes":len(excerpt.encode()),"sha256":digest,
            "source_backed_sections":True,"model_delivery_mode":"expert_original_excerpt",
            "model_excerpt_bytes":len(excerpt.encode()),"model_excerpt_sha256":digest}))
    return out


def source_paths(paths:dict):
    """Exact file allowlist used by source_revision and routed assembly."""
    for name,raw in paths.items():
        path=Path(str(raw))
        yield path
        for filename in EXPERT_REFERENCE_SECTIONS.get(name,{}):
            yield path.parent/"references"/filename
        if name=="luoke_crm_maintain":
            yield path.parent/"references/lanjing-legacy-knowledge-and-first-touch.md"


def source_revision(paths:dict)->str:
    """Stable policy fingerprint, including linked original reference files."""
    parts=[VERSION]
    for name in sorted(paths):
        path=Path(str(paths[name]))
        try:
            _,sha,size=_source(path)
            parts.append(name+":"+sha+":"+str(size))
        except FileNotFoundError:
            # An unrelated optional expert disappearing must not suppress
            # *all* useful customer work. assemble() still refuses a task
            # whose *selected* required skill is missing.
            parts.append(name+":missing")
        for filename in EXPERT_REFERENCE_SECTIONS.get(name,{}):
            reference=path.parent/"references"/filename
            try:
                _,ref_sha,ref_size=_source(reference)
                parts.append(name+":"+filename+":"+ref_sha+":"+str(ref_size))
            except FileNotFoundError:parts.append(name+":"+filename+":missing")
        if name=="luoke_crm_maintain":
            ref=path.parent/"references/lanjing-legacy-knowledge-and-first-touch.md"
            try:
                _,ref_sha,ref_size=_source(ref)
                parts.append("lanjing_reference:"+ref_sha+":"+str(ref_size))
            except FileNotFoundError:
                parts.append("lanjing_reference:missing")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()
