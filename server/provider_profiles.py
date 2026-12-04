"""CRM-local manual provider selection. Never expose or log credentials."""
from __future__ import annotations
import contextlib
import fcntl
import ipaddress
import http.client
import ssl
import urllib.request
import json
import os
import re
import socket
import tempfile
import urllib.parse
import uuid
from pathlib import Path

DEFAULT_ID="codex"
NEON_ID="antigravity-neon"
NEON_MODEL="gemini-4-neon-high"
NEON_PROFILE={"id":NEON_ID,"kind":"antigravity","name":"Gemini 4 Neon（Ultra 订阅）",
              "model":NEON_MODEL}
NEON_TASK_MODELS={
    "classify_inbound_inquiry_v1":"gemini-4-neon-low",
    "extract_bounce_replacement_contacts_v1":"gemini-4-neon-low",
    "verify_official_domain_v1":"gemini-4-neon-low",
    "classify_prospect_relevance_v1":"gemini-4-neon-medium",
    "generate_customer_followup_v1":"gemini-4-neon-high",
    "generate_linkedin_outreach_v1":"gemini-4-neon-medium",
    "generate_whatsapp_reply_assist_v1":"gemini-4-neon-medium",
    "generate_bounce_recovery_whatsapp_v1":"gemini-4-neon-medium",
    "generate_opportunity_whatsapp_v1":"gemini-4-neon-medium",
    "generate_initial_outreach_v1":"gemini-4-neon-high",
    "research_prospect_business_v2":"gemini-4-neon-high",
    "discover_procurement_contacts_v1":"gemini-4-neon-high",
    "analyze_customer_reply_v1":"gemini-4-neon-high",
}

def neon_model_for_task(task_name,*,prompt_version=None):
    """Route each CRM task to the minimum Neon reasoning effort that preserves quality."""
    if task_name=="generate_customer_followup_v1" and prompt_version=="customer-followup-v5-independent-quality-review":
        return "gemini-4-neon-low"
    return NEON_TASK_MODELS.get(task_name,NEON_MODEL)

def native_activation_ready():
    # First manual release: Worker/evidence, live assignment and essential
    # CLI permission acceptance recorded in the native implementation plan.
    # Runtime preflight, scope and admission checks remain mandatory.
    return True

PRESET_ID="agnes-flash"
PRESET={"id":PRESET_ID,"name":"Agnes 2.5 Flash","model":"agnes-2.5-flash",
        "base_url":"https://apihub.agnes-ai.com/v1","api_key":"","kind":"openai_compatible"}
ID_RE=re.compile(r"^[a-z0-9-]{1,80}$")
MODEL_RE=re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")
TASK_GROUPS={
    "simple":{"label":"基础提取与分类","tasks":{
        "classify_inbound_inquiry_v1":"入站邮件 / 询盘初筛",
        "extract_bounce_replacement_contacts_v1":"退信原文联系人提取",
        "verify_official_domain_v1":"模糊官网归属复核"}},
    "reasoning":{"label":"重要推理与商务决策","tasks":{
        "classify_prospect_relevance_v1":"潜客价值 / 买家相关性判断",
        "research_prospect_business_v2":"企业业务深度背调及选品",
        "discover_procurement_contacts_v1":"采购关键人物研究",
        "generate_initial_outreach_v1":"首封开发信 / AI 重写 / 自主选品",
        "generate_customer_followup_v1":"客户跟进 / 重写 / 质量审查",
        "analyze_customer_reply_v1":"客户回复分析与商务决策",
        "generate_linkedin_outreach_v1":"LinkedIn 开发文案",
        "generate_whatsapp_reply_assist_v1":"WhatsApp 回复",
        "generate_bounce_recovery_whatsapp_v1":"退信后 WhatsApp 开发",
        "generate_opportunity_whatsapp_v1":"商机 WhatsApp 沟通"}}}

def task_group(task_name):
    return "simple" if task_name in TASK_GROUPS["simple"]["tasks"] else "reasoning"

def _validate_task_routes(data,routes):
    ids={DEFAULT_ID,*[x["id"] for x in data["profiles"] if x.get("api_key")]}
    if not isinstance(routes,dict) or set(routes)!=set(TASK_GROUPS):
        raise ValueError("必须配置基础及重要任务两个分流组")
    for order in routes.values():
        if (not isinstance(order,list) or not 1<=len(order)<=2
            or any(not isinstance(x,str) or x not in ids for x in order)
            or len(order)!=len(set(order))):
            raise ValueError("每组须选择已配置且不重复的主模型及可选备用模型")

def routed_ids(data):
    return set(data.get("priority_order") or [data["active_id"]]) | {
        pid for group in (data.get("task_routes") or {}).values() for pid in group} | (
        {data["manual_id"]} if data.get("manual_id") else set())

def suggested_task_routes(data):
    # Only the suggested configuration identifies the currently installed
    # Agnes profile; runtime routing always uses saved profile IDs.
    agnes=next((p["id"] for p in data["profiles"]
                if p.get("api_key") and p.get("model")=="agnes-3.0-flash"),DEFAULT_ID)
    return {"simple":[agnes],"reasoning":[DEFAULT_ID]}

def path(settings):
    return Path(settings).parent/"ai_provider_profiles.json"

def read(settings):
    try:
        data=json.loads(path(settings).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"active_id":DEFAULT_ID,"profiles":[dict(PRESET)]}
    if not isinstance(data,dict) or not isinstance(data.get("profiles"),list):
        raise ValueError("Provider 配置文件异常")
    if any(x.get("id")==NEON_ID for x in data["profiles"]):
        raise ValueError("原生 Provider 不得写入 API 配置")
    native_manual=data.get("active_id")==NEON_ID and data.get("manual_id")==NEON_ID
    if native_manual and ("priority_order" in data or "task_routes" in data):
        raise ValueError("Neon 仅支持手动模式")
    if data.get("active_id")!=DEFAULT_ID and not native_manual and not any(x["id"]==data.get("active_id") for x in data["profiles"]):
        raise ValueError("当前 Provider 配置不存在")
    order=data.get("priority_order")
    if order is not None:
        ids={DEFAULT_ID,*[x["id"] for x in data["profiles"] if x.get("api_key")]}
        if not isinstance(order,list) or not order or len(order)!=len(set(order)) or any(x not in ids for x in order):
            raise ValueError("Provider 优先级配置异常")
    if "task_routes" in data:
        _validate_task_routes(data,data["task_routes"])
    if "manual_id" in data:
        pid=data["manual_id"]
        if not isinstance(pid,str) or (pid==NEON_ID and not native_manual) or (pid not in (DEFAULT_ID,NEON_ID) and not any(
                x["id"]==pid and x.get("api_key") for x in data["profiles"])):
            raise ValueError("手动 Provider 配置异常")
    return data

@contextlib.contextmanager
def locked(settings):
    p=path(settings);p.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(str(p)+".lock",os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield read(settings)

def write(settings,data):
    p=path(settings);fd,temp=tempfile.mkstemp(prefix=".provider-profiles-",dir=p.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as out:
            json.dump(data,out,ensure_ascii=False,indent=2)
            out.flush();os.fsync(out.fileno())
        os.replace(temp,p)
    finally:
        if os.path.exists(temp):os.unlink(temp)

def validate_url(value):
    url=str(value or "").strip().rstrip("/")
    p=urllib.parse.urlsplit(url)
    if (p.scheme!="https" or not p.hostname or p.username or p.password
        or p.query or p.fragment or p.port not in (None,443)
        or p.hostname.lower()=="localhost" or p.hostname.endswith((".local",".internal"))
        or any(ch in url for ch in ("\r","\n","\t"," "))):
        raise ValueError("接口地址必须为公开 HTTPS API 基础地址，不能含凭据、查询参数或片段")
    if p.path.endswith("/chat/completions"):
        raise ValueError("请填写 API 基础地址，例如 https://example.com/v1")
    try:
        ip=ipaddress.ip_address(p.hostname)
    except ValueError:ip=None
    if ip is not None and not ip.is_global:
        raise ValueError("禁止私有或本地网络接口")
    return url

# Fake-IP is reserved for network benchmarking and used by local tunnel
# software. Never connect to it, even after public DNS verification.
_FAKE_IP=ipaddress.ip_network("198.18.0.0/15")


def _public_ip(value):
    ip=ipaddress.ip_address(value)
    if isinstance(ip,ipaddress.IPv6Address) and ip.ipv4_mapped:
        return _public_ip(str(ip.ipv4_mapped))
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local)


def _fake_ip(value):
    ip=ipaddress.ip_address(value)
    return ip.version==4 and ip in _FAKE_IP


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect only to a checked numeric IP, preserving original TLS SNI/Host."""
    def __init__(self,host,*,verified_host,ip,**kwargs):
        if host.lower().rstrip(".") not in (verified_host.lower().rstrip("."),verified_host.lower().rstrip(".")+":443"):
            raise ValueError("API TLS host mismatch")
        if not _public_ip(ip):raise ValueError("API 地址不是公网 IP")
        super().__init__(host,**kwargs)
        self._verified_ip=ip
        self._create_connection=self._connect_verified

    def _connect_verified(self,address,timeout,source_address=None):
        return socket.create_connection((self._verified_ip,address[1]),timeout,source_address)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self,host,ip):
        super().__init__(context=ssl.create_default_context())
        self.verified_host=host
        self.ip=ip

    def https_open(self,req):
        def factory(host,**kwargs):
            return PinnedHTTPSConnection(host,verified_host=self.verified_host,ip=self.ip,**kwargs)
        return self.do_open(factory,req,context=self._context)


def _public_dns_answers(host):
    """Authenticated DNS-over-HTTPS with fixed resolver IP, no API credentials."""
    q=urllib.parse.urlencode({"name":host,"type":"A"})
    for resolver,ip,path in (("cloudflare-dns.com","1.1.1.1","/dns-query"),
                             ("dns.google","8.8.8.8","/resolve")):
        conn=None
        try:
            conn=PinnedHTTPSConnection(resolver,verified_host=resolver,ip=ip,
                timeout=5,context=ssl.create_default_context())
            conn.request("GET",path+"?"+q,headers={"Accept":"application/dns-json"})
            response=conn.getresponse()
            if response.status!=200:continue
            raw=response.read(65537)
            if len(raw)>65536:continue
            data=json.loads(raw)
            if data.get("Status")!=0:continue
            answers=[str(x["data"]) for x in data.get("Answer",[]) if x.get("type")==1]
            if answers and all(_public_ip(x) for x in answers):return sorted(set(answers))
        except (OSError,ValueError,TypeError,KeyError,http.client.HTTPException):
            continue
        finally:
            if conn:conn.close()
    raise ValueError("代理虚拟 IP 的公网 DNS 核验失败，未发送 API 请求")


def check_public_host(url):
    """Return only validated public connection addresses; Fake-IP itself is never used."""
    host=urllib.parse.urlsplit(validate_url(url)).hostname
    try:
        answers=sorted({x[4][0].split("%")[0] for x in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)})
    except OSError:raise ValueError("API 域名无法解析") from None
    if answers and all(_public_ip(x) for x in answers):return answers
    if answers and all(_fake_ip(x) for x in answers):
        verified=_public_dns_answers(host)
        if verified and all(_public_ip(x) for x in verified):return verified
    raise ValueError("API 域名解析到非公网地址，禁止调用")


def validate(fields,old=None):
    old=old or {};pid=old.get("id") or uuid.uuid4().hex
    name=str(fields.get("name") or "").strip()
    model=str(fields.get("model") or "").strip()
    if not name or len(name)>100 or not MODEL_RE.fullmatch(model):
        raise ValueError("请填写有效的配置名称和模型 ID")
    key=fields.get("api_key")
    url=validate_url(fields.get("base_url"))
    if old and old.get("api_key") and not key and url!=old.get("base_url"):
        raise ValueError("修改接口地址后请重新输入 API Key")
    if key is None or key=="":key=old.get("api_key","")
    if not isinstance(key,str) or len(key)>4096 or any(c in key for c in "\r\n"):
        raise ValueError("API Key 格式无效")
    if key and key.strip()!=key:raise ValueError("API Key 不能包含首尾空格")
    return {"id":pid,"kind":"openai_compatible","name":name,"model":model,
            "base_url":url,"api_key":key}

def find(data,pid):
    if pid==NEON_ID:return dict(NEON_PROFILE)
    return next((x for x in data["profiles"] if x["id"]==pid),None)

def ordered(settings,data=None,task_name=None):
    data=read(settings) if data is None else data
    ids=([data["manual_id"]] if data.get("manual_id") else
         data["task_routes"][task_group(task_name)] if "task_routes" in data
         else data.get("priority_order") or [data["active_id"]])
    return [(pid,None if pid==DEFAULT_ID else dict(find(data,pid))) for pid in ids]

def configure_task_routes(settings,routes,confirm_external=False):
    with locked(settings) as data:
        if data.get("manual_id"):raise ValueError("手动模式不支持自动分流")
        if routes is None:
            data.pop("task_routes",None)
        else:
            _validate_task_routes(data,routes)
            old=data.get("task_routes") or {}
            if any(set(order)-{DEFAULT_ID}-set(old.get(group,[]))
                   for group,order in routes.items()) and not confirm_external:
                raise ValueError("请确认分流中的外部 API 将接收对应 CRM 业务上下文")
            data["task_routes"]={key:list(order) for key,order in routes.items()}
        write(settings,data)
    return routes


def configure_priority(settings,order,confirm_external=False):
    if not isinstance(order,list) or not order or any(not isinstance(x,str) for x in order) or len(order)!=len(set(order)):
        raise ValueError("至少选择一个模型，优先级不能重复")
    with locked(settings) as data:
        if data.get("manual_id"):raise ValueError("手动模式不支持自动优先级")
        for pid in order:
            if pid!=DEFAULT_ID:
                p=find(data,pid)
                if not p or not p.get("api_key"):raise ValueError("配置不存在或缺少 API Key")
        if any(pid!=DEFAULT_ID and pid not in (data.get("priority_order") or [data["active_id"]]) for pid in order) and not confirm_external:
            raise ValueError("请确认新加入的外部 API 将接收 CRM 业务上下文")
        data["priority_order"]=list(order)
        data["active_id"]=order[0]
        write(settings,data)
    return list(order)


def active(settings):
    data=read(settings)
    pid=data.get("manual_id") or data["active_id"]
    return None if pid==DEFAULT_ID else dict(find(data,pid))

def quota_settings(settings,profile):
    return Path(settings).parent/"provider_profile_state"/profile["id"]/"settings.json"

def public(settings,codex_model,quota):
    data=read(settings)
    native={"id":DEFAULT_ID,"kind":"codex","name":"Codex（订阅额度）","model":codex_model,"configured":True,"quota":quota(settings)}
    out=[native]
    for x in data["profiles"]:
        out.append({k:x[k] for k in ("id","kind","name","model","base_url")} |
                   {"configured":bool(x.get("api_key")),"has_api_key":bool(x.get("api_key")),
                    "quota":quota(quota_settings(settings,x))})
    # Built-in native profile, never an HTTP profile or editable API secret.
    # Release readiness is separate from local CLI availability and the
    # operator's explicit selection. Registration never activates Neon.
    out.append({**NEON_PROFILE,"configured":False,"activation_ready":native_activation_ready(),
                "activation_blocker":None if native_activation_ready() else "原生业务调用尚未完成上线验收",
                "has_api_key":False,"quota":quota(quota_settings(settings,NEON_PROFILE))})
    return {"active_id":data.get("manual_id") or data["active_id"],
            "manual_id":data.get("manual_id"),"routing_mode":"manual" if data.get("manual_id") else "auto",
            "priority_order":data.get("priority_order") or [data["active_id"]],
            "automatic_failover":not data.get("manual_id") and data.get("priority_order") is not None,
            "automatic_priority_configured":data.get("priority_order") is not None,"profiles":out,
            "task_routes":data.get("task_routes"),"task_groups":TASK_GROUPS,
            "suggested_task_routes":suggested_task_routes(data),"routed_ids":sorted(routed_ids(data))}

def save(settings,fields):
    with locked(settings) as data:
        pid=fields.get("id")
        if pid==NEON_ID:raise ValueError("原生 Provider 不支持 API 配置编辑")
        old=find(data,pid) if pid else None
        if pid and not old:raise ValueError("配置不存在")
        profile=validate(fields,old)
        if not profile["api_key"]:raise ValueError("请填写 API Key")
        # Do not change live configuration silently; switch away before editing.
        if old and pid in routed_ids(data):raise ValueError("请先将该模型移出优先级队列和任务分流，再编辑配置")
        if old:data["profiles"]=[profile if x["id"]==pid else x for x in data["profiles"]]
        else:data["profiles"].append(profile)
        write(settings,data)
        return profile["id"]

def activate(settings,pid,confirm_external=False):
    with locked(settings) as data:
        if data.get("manual_id"):raise ValueError("请使用手动启用操作")
        if data.get("priority_order") is not None:raise ValueError("请使用模型优先级设置")
        if pid!=DEFAULT_ID:
            x=find(data,pid)
            if not x or not x.get("api_key"):raise ValueError("配置不存在或缺少 API Key")
            if not confirm_external:raise ValueError("请确认外部 API 将接收 CRM 业务上下文")
        data["active_id"]=pid;write(settings,data)

def set_manual(settings,pid,confirm_external=False):
    """Owner-selected single provider. Retire automatic routing atomically."""
    with locked(settings) as data:
        if not isinstance(pid,str):
            raise ValueError("请选择有效的 Provider")
        if pid==NEON_ID and not native_activation_ready():
            raise ValueError("Neon 原生业务调用尚未完成上线验收，可先测试连接")
        if pid==NEON_ID:
            if not confirm_external:raise ValueError("请确认 Neon 将接收 CRM 业务上下文")
        elif pid!=DEFAULT_ID:
            profile=find(data,pid)
            if not profile or not profile.get("api_key"):
                raise ValueError("配置不存在或缺少 API Key")
            if not confirm_external:
                raise ValueError("请确认外部 API 将接收 CRM 业务上下文")
        if "priority_order" in data or "task_routes" in data:
            data["retired_auto_routes"]={k:data[k] for k in ("active_id","priority_order","task_routes") if k in data}
        data.pop("priority_order",None)
        data.pop("task_routes",None)
        data["active_id"]=pid
        data["manual_id"]=pid
        write(settings,data)
    return pid

def delete(settings,pid):
    with locked(settings) as data:
        if pid in (DEFAULT_ID,NEON_ID) or pid in routed_ids(data):raise ValueError("不能删除原生或参与队列及任务分流的配置")
        if not find(data,pid):raise ValueError("配置不存在")
        data["profiles"]=[x for x in data["profiles"] if x["id"]!=pid]
        write(settings,data)
