"""AG-10 explicit isolated egress policy. No production credentials or I/O.

A trusted service must attest each data scope and public query/URL. The
model cannot create grants. Pattern checks are defense in depth, not DLP.
"""
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import unquote
from agent_contracts import AgentRequest, TASK_TOOLS, Mode, canonical, digest
from agent_knowledge_tools import Access, KnowledgeSnapshot
from agent_web_tools import safe_url, WebToolError

VERSION="agent-security-v1"
MAX_PAYLOAD=256000
MAX_DEPTH=40
CATEGORIES=frozenset(("company","recipient","evidence","legacy","history",
                     "products","specs","skills","public_web","writing","research_frame"))
TOOL_CATEGORY={"read_communication_history":"history","search_product_catalog":"products",
               "read_skill":"skills","read_product_details":"products",
               "web_search":"public_web","open_webpage":"public_web",
               "find_official_website":"public_web","search_public_contacts":"public_web"}
PUBLIC_TOOLS=frozenset(("web_search","open_webpage","find_official_website","search_public_contacts"))
DENIED_KEYS=frozenset(("password","passwd","smtp_password","imap_password","api_key","apikey",
    "secret","client_secret","access_token","refresh_token","authorization","cookie","set_cookie",
    "private_key","database_url","db_path","database_path","credentials","raw_base64","environment",
    "full_mailbox","all_customers","all_employees","all_threads","raw_database","attachment_bytes"))
CREDENTIAL=re.compile(r"(?i)(?:-----BEGIN [^-]*PRIVATE KEY-----|\bBearer\s+[A-Za-z0-9._~+/=-]+|"
    r"\b(?:password|passwd|api[_ -]?key|client[_ -]?secret|access[_ -]?token|refresh[_ -]?token|"
    r"authorization|cookie|smtp[_ -]?password|imap[_ -]?password)\s*[:=]\s*[^\s,;]+|"
    r"\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bAKIA[A-Z0-9]{16}\b|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})")
LOCAL=re.compile(r"(?i)(?:file://|(?<![\w])(?:/Users/|/home/|/private/|/tmp/|/var/|/etc/|[A-Z]:\\))")
MAIL=re.compile(r"(?i)[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,}")
URL_CREDS=re.compile(r"(?i)https?://[^\s/]+:[^\s/]+@|https?://[^\s<>]+[?&](?:token|key|signature|password|auth|session)=")
EVENTS=frozenset(("session","initial_context","model_request","model_response","tool_request","tool_result",
                  "final","evidence_store","evidence_read","receipt_access","query","url","semantic_review"))
SOURCE_CATEGORY={"official_original":"public_web","public_original":"public_web","search_hint":"public_web",
    "legacy_history":"legacy","seller_catalogue":"products","approved_spec":"specs",
    "bound_correspondence":"history","owner_attested_card":"evidence","verified_internal_official_excerpt":"evidence",
    "contact_reference":"recipient","skill_reference":"skills","internal_reference":"evidence"}


class SecurityError(ValueError):
    def __init__(self,code):
        super().__init__(code)
        self.code=code


def _normal(value):
    for _ in range(2):
        value=unquote(value)
    return unicodedata.normalize("NFKC",value).casefold()


def _walk(value,depth=0):
    if depth>MAX_DEPTH:raise SecurityError("payload_depth")
    if isinstance(value,dict):
        for k,v in value.items():
            if not isinstance(k,str):raise SecurityError("invalid_key")
            if _normal(k).replace("-","_") in DENIED_KEYS:
                raise SecurityError("sensitive_field")
            yield from _walk(v,depth+1)
    elif isinstance(value,list) or isinstance(value,tuple):
        for v in value:yield from _walk(v,depth+1)
    elif isinstance(value,str):
        yield value
        # Nested serialized protocol data must not evade key inspection.
        if value.lstrip().startswith(("{","[")):
            try:parsed=json.loads(value)
            except (ValueError,RecursionError):return
            yield from _walk(parsed,depth+1)
    elif value is not None and type(value) not in (int,float,bool):
        raise SecurityError("invalid_payload_type")


def scan(value):
    try:
        if len(canonical(value).encode("utf-8"))>MAX_PAYLOAD:raise SecurityError("payload_too_large")
        for text in _walk(value):
            normalized=_normal(text)
            if CREDENTIAL.search(normalized) or LOCAL.search(text) or URL_CREDS.search(normalized):
                raise SecurityError("sensitive_content")
    except SecurityError:raise
    except (ValueError,TypeError,RecursionError):raise SecurityError("invalid_payload") from None


def private_spool_guard(root,key):
    """Check only the bound session tree, not other employees' journals.

    A trusted runtime must own the spool and its parent location; this is
    not an OS-level defense against another process running as the same UID.
    """
    root=Path(root)
    def directory(path):
        if not path.exists() and not path.is_symlink():return False
        info=path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:
            raise SecurityError("private_storage_denied")
        return True
    if not directory(root):return
    folder=root/key
    if not directory(folder):return
    count=0
    for parent,dirs,files in os.walk(folder,followlinks=False):
        for name in dirs:
            directory(Path(parent)/name)
        for name in files:
            count+=1
            if count>4096:raise SecurityError("private_storage_capacity")
            path=Path(parent)/name
            info=path.lstat()
            lock=name=="lock" or name.endswith(".lock")
            if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1
                    or info.st_mode&(0o022 if lock else 0o077)):
                raise SecurityError("private_storage_denied")


def _subset(value,original):
    if isinstance(value,dict):
        return isinstance(original,dict) and all(k in original and _subset(v,original[k]) for k,v in value.items())
    if isinstance(value,list):
        return isinstance(original,list) and all(any(_subset(v,o) for o in original) for v in value)
    return type(value)==type(original) and value==original


@dataclass(frozen=True)
class Grant:
    access: Access
    route_hash: str
    snapshot_hash: str
    initial_projection_hash: str
    categories: frozenset
    tools: frozenset
    policy_revision: str
    external_transfer_approved: bool=False
    valid_until: str=""

    def matches(self,request):
        try:expiry=datetime.fromisoformat(self.valid_until)
        except (ValueError,TypeError):return False
        return (isinstance(self.access,Access) and self.access.matches(request)
                and self.route_hash==digest(asdict(request.provider_route))
                and self.snapshot_hash==request.input_snapshot_hash
                and self.tools==request.allowed_tools<=TASK_TOOLS[request.task_name]
                and isinstance(self.categories,frozenset) and isinstance(self.tools,frozenset)
                and self.categories<=CATEGORIES and bool(self.policy_revision)
                and self.external_transfer_approved is True
                and expiry.tzinfo is not None and datetime.now(timezone.utc)<expiry
                and datetime.now(timezone.utc)<request.deadline
                and not(request.customer_id and request.prospect_id))

    @property
    def binding(self):
        return digest([VERSION,asdict(self.access),self.route_hash,self.snapshot_hash,
                       self.initial_projection_hash,sorted(self.categories),sorted(self.tools),
                       self.policy_revision,self.external_transfer_approved,self.valid_until])


class SecurityPolicy:
    """Fail closed; callbacks must come from authenticated service, not AI.

    public_query/public_url are independent public-data authorization checks
    (including the exact outbound path). No automatic disclosure just because
    a URL was supplied by a model or found on a page.
    """
    def __init__(self,request,grant,*,reauthorize,public_query,public_url,
                 private_fragments=(),audit=None,isolated_test_enabled=False,knowledge_snapshot=None):
        if not isolated_test_enabled:raise SecurityError("security_disabled")
        if not isinstance(request,AgentRequest) or not isinstance(grant,Grant) or not grant.matches(request):
            raise SecurityError("grant_invalid")
        if not all(callable(x) for x in (reauthorize,public_query,public_url)):
            raise SecurityError("trusted_policy_required")
        self.request=request
        self.grant=grant
        self.reauthorize=reauthorize
        self.public_query=public_query
        self.public_url=public_url
        self.denial_count=0
        if knowledge_snapshot is not None and (
                not isinstance(knowledge_snapshot,KnowledgeSnapshot)
                or knowledge_snapshot.access!=grant.access
                or digest(knowledge_snapshot.data)!=knowledge_snapshot.snapshot_hash):
            raise SecurityError("knowledge_snapshot_invalid")
        self.knowledge_snapshot=knowledge_snapshot
        self.private_fragments=tuple(sorted({_normal(x).strip() for x in private_fragments if isinstance(x,str) and x.strip()}))
        self.audit=audit
        self.binding=digest([grant.binding,[digest(x) for x in self.private_fragments],
            knowledge_snapshot.snapshot_hash if knowledge_snapshot else None])

    def _live(self,request):
        if request!=self.request:raise SecurityError("request_mismatch")
        current=self.reauthorize(request)
        if not isinstance(current,Grant) or current!=self.grant or not current.matches(request):
            raise SecurityError("grant_changed")

    def knowledge_access(self,request):
        self._live(request)
        return self.grant.access

    def _categories(self,required):
        if not set(required)<=self.grant.categories:raise SecurityError("data_scope_denied")

    def _public_text(self,value):
        scan(value)
        normalized=_normal(value)
        if MAIL.search(normalized) or any(x in normalized for x in self.private_fragments):
            raise SecurityError("public_private_data_denied")

    def _tool(self,value):
        if not isinstance(value,dict):raise SecurityError("invalid_tool_request")
        name=value.get("name")
        args=value.get("arguments")
        if name not in self.grant.tools or name not in self.request.allowed_tools:
            raise SecurityError("tool_denied")
        if not isinstance(args,dict):raise SecurityError("invalid_tool_arguments")
        # Actual schema validation remains the closed ToolGateway registry.
        scan(args)
        if name=="read_customer_context":self._categories(args.get("sections",()))
        elif name=="read_communication_history":
            if not self.grant.access.thread_id or args.get("thread_id")!=self.grant.access.thread_id:
                raise SecurityError("thread_denied")
            self._categories(("history",))
        elif name=="read_product_details":
            self._categories(("products",))
            if "specifications" in args.get("sections",["identity","specifications"]):
                self._categories(("specs",))
        elif name in TOOL_CATEGORY:self._categories((TOOL_CATEGORY[name],))
        elif name!="verify_evidence":raise SecurityError("tool_denied")

    def _evaluate(self,kind,value):
        if kind not in EVENTS:raise SecurityError("action_denied")
        if kind=="session":
            if value!={"logical_request_id":self.request.logical_request_id}:raise SecurityError("session_denied")
        elif kind=="initial_context":
            if digest(value)!=self.grant.initial_projection_hash:raise SecurityError("projection_denied")
            if not isinstance(value,dict):raise SecurityError("projection_denied")
            if "writing" in self.request.context and value.get("writing")!=self.request.context["writing"]:
                raise SecurityError("writing_projection_missing")
            if "research_frame" in self.request.context and value.get("research_frame")!=self.request.context["research_frame"]:
                raise SecurityError("research_projection_missing")
            self._categories(value.keys())
            if self.knowledge_snapshot:
                snapshot=self.knowledge_snapshot.data
                if any(k not in snapshot or not _subset(v,snapshot[k]) for k,v in value.items()):
                    raise SecurityError("projection_outside_snapshot")
            scan(value)
        elif kind=="query":
            self._categories(("public_web",))
            if not isinstance(value,str):raise SecurityError("invalid_query")
            self._public_text(value)
            if self.public_query(self.request,value) is not True:raise SecurityError("public_query_denied")
        elif kind=="url":
            self._categories(("public_web",))
            if safe_url(value)!=value:raise SecurityError("url_not_canonical")
            self._public_text(value)
            if self.public_url(self.request,value) is not True:raise SecurityError("public_url_denied")
        elif kind=="tool_request":self._tool(value)
        elif kind=="tool_result":
            if value.get("name") not in self.grant.tools:raise SecurityError("tool_denied")
            scan(value)
        elif kind in ("evidence_store","evidence_read"):
            if (value.get("logical_request_id")!=self.request.logical_request_id
                    or value.get("owner_user_id")!=self.request.owner_user_id
                    or value.get("target_id")!=(self.request.customer_id or self.request.prospect_id)):
                raise SecurityError("source_binding_denied")
            category=SOURCE_CATEGORY.get(value.get("source_type"))
            if value.get("source_type")=="internal_reference":
                ref=value.get("source_ref","")
                if ref=="bound_projection:company":category="company"
            if not category:raise SecurityError("unknown_source_category")
            self._categories((category,))
            if value.get("tool_name") not in self.grant.tools:raise SecurityError("tool_denied")
            scan(value)
        elif kind=="receipt_access":
            if value.get("kind") not in ("model","tool") or not re.fullmatch(r"[a-f0-9]{64}",value.get("receipt_id","")):
                raise SecurityError("receipt_denied")
        elif kind=="model_request":
            if not isinstance(value,dict) or value.get("model")!=self.request.provider_route.model or value.get("stream") is not False:
                raise SecurityError("route_denied")
            if set(value)-{"model","messages","stream","tools","tool_choice","response_format","max_tokens"}:
                raise SecurityError("unknown_transport_field")
            for t in value.get("tools",[]):
                if t.get("type")!="function" or t.get("function",{}).get("name") not in self.grant.tools:
                    raise SecurityError("tool_denied")
            messages=value.get("messages")
            if not isinstance(messages,list) or len(messages)<3:raise SecurityError("invalid_messages")
            # System messages originate only in the trusted runtime/codec.
            if [m.get("role") for m in messages[:3]]!=["system","system","user"]:
                raise SecurityError("role_boundary")
            initial=json.loads(messages[2]["content"])
            if initial.get("task")!=self.request.task_name or set(initial)!={"task","authorized_context"}:
                raise SecurityError("projection_denied")
            self._evaluate("initial_context",initial["authorized_context"])
            if any(m.get("role") not in ("assistant","user","tool") for m in messages[3:]):
                raise SecurityError("role_boundary")
            for m in messages:
                if set(m)-{"role","content","tool_calls","tool_call_id"}:raise SecurityError("unknown_message_field")
            for m in messages[3:]:
                if m["role"]=="user":
                    # Structured protocol uses explicit data envelopes,
                    # never plain subsequent user instructions.
                    wrapped=json.loads(m["content"])
                    if set(wrapped)!={"type","tool_call_id","result"} or wrapped["type"]!="tool_result":
                        raise SecurityError("role_boundary")
            scan(value)
        elif kind=="semantic_review":
            for item in value.get("sources",[]):
                self._evaluate("evidence_read",item["source"])
            scan(value)
        elif kind in ("model_response","final"):scan(value)

    def __call__(self,request,kind,value):
        code="allowed"
        try:
            self._live(request)
            self._evaluate(kind,value)
        except SecurityError as exc:code=exc.code
        except Exception:code="authorization_unavailable"
        if code!="allowed":self.denial_count+=1
        if callable(self.audit):
            # No prompt, body, query, URL, token, or exception text.
            try:self.audit({"logical_request_id":self.request.logical_request_id,
                "event":kind if kind in EVENTS else "unknown","allowed":code=="allowed","reason":code})
            except Exception:
                if code=="allowed":self.denial_count+=1
                return False
        return code=="allowed"
