"""Public, unauthenticated, read-only API documentation for Lanjing CRM.

Serves live documentation derived directly from the running FastAPI OpenAPI
schema plus curated authentication, workflow and safety guidance.

Security invariants:
- Never opens or queries any database.
- Never exposes secrets, tokens, Keychain identifiers, local filesystem paths,
  customer records, or employee usernames.
- Excludes non-API UI routes and internal ingestion hooks from the catalog.
- Marks responses `X-Robots-Tag: noindex, nofollow`.
"""
from __future__ import annotations

import copy
import html
import json
import os
import re
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

router = APIRouter(include_in_schema=False)

PUBLIC_API_DOC_PATHS = frozenset({
    "/llms.txt",
    "/api-docs",
    "/api-docs.md",
    "/api-docs.json",
    "/api-docs/openapi.json",
})

_EXCLUDED_PATH_PREFIXES = (
    "/track/",
    "/api-docs",
    "/llms.txt",
)

_GATEWAY_ROUTES: list[dict[str, Any]] = [
    {
        "method": "GET",
        "path": "/api/my/crm-api-tokens",
        "group": "tokens",
        "surface": "gateway",
        "summary": "List the authenticated user's Full CRM API tokens",
        "parameters": [],
        "request_body_schema": None,
        "required_fields": [],
    },
    {
        "method": "POST",
        "path": "/api/my/crm-api-tokens",
        "group": "tokens",
        "surface": "gateway",
        "summary": "Issue a new Full CRM API token for the authenticated user (plaintext shown once)",
        "parameters": [],
        "request_body_schema": "TokenIssueIn",
        "required_fields": ["name"],
    },
    {
        "method": "POST",
        "path": "/api/my/crm-api-tokens/{token_id}/revoke",
        "group": "tokens",
        "surface": "gateway",
        "summary": "Revoke an owned Full CRM API token",
        "parameters": [{"name": "token_id", "in": "path", "required": True, "type": "string"}],
        "request_body_schema": None,
        "required_fields": [],
    },
]

_GROUP_LABELS: dict[str, str] = {
    "customers": "客户管理 (Customers)",
    "contacts": "联系人与邮箱核验 (Contacts)",
    "events": "沟通事件与时间线 (Events)",
    "tasks": "待办与推进任务 (Tasks)",
    "email-outbox": "邮件草稿与审批队列 (Email Outbox)",
    "email-approvals": "邮件审批视图 (Email Approvals)",
    "email-inbound": "入站邮件与 AI 回复 (Email Inbound)",
    "email-ai": "邮件 AI 配置与状态 (Email AI)",
    "email-accounts": "发件邮箱与绑定 (Email Accounts)",
    "whatsapp-outbox": "WhatsApp 草稿与排程 (WhatsApp Outbox)",
    "whatsapp-inbound": "WhatsApp 入站与记录 (WhatsApp Inbound)",
    "whatsapp-history": "WhatsApp 历史同步 (WhatsApp History)",
    "products": "产品目录与校验 (Products)",
    "quotes": "报价台账 (Quotes)",
    "discovery": "潜客挖掘与渠道配额 (Discovery)",
    "prospects": "潜客池与晋升 (Prospects)",
    "daily-acquisition": "每日获客与报表 (Daily Acquisition)",
    "acquisition": "获客供给与 SLO (Acquisition Supply)",
    "intel": "商业情报与档案 (Company Intel)",
    "v3": "客户洞察与商机 v3 (Intel & Opportunity v3)",
    "market-radar": "行情雷达 (Market Radar)",
    "customs-radar": "海关数据与切换雷达 (Customs Radar)",
    "outreach": "每日外联计划器 (Outreach Planner)",
    "intake": "客户接入中心 (Customer Intake)",
    "v1": "外部 Agent 客户接入 API v1 (External Intake v1)",
    "tokens": "API Token 管理 (Gateway Token Management)",
    "lanjing": "澜晶工作区与历史参考 (Lanjing Workspace)",
    "employee-workspace": "员工工作区 (Employee Workspace)",
    "orchestrator": "后台编排器状态 (Orchestrator)",
    "tools": "工具与诊断 (Tools)",
    "other": "其他接口 (Other)",
}

_HARD_RULES = [
    "Authentication: Pass `Authorization: Bearer <token>` and `Accept: application/json`. Never fabricate or send `X-CRM-*` internal signed headers.",
    "Token scopes: Full CRM API tokens (`ljapi_...`) match the issuing user's web permissions and employee scoping; Intake API tokens (`ljint_...`) ONLY work on `POST /api/v1/integrations/customers`, `/research`, and `/contacts`.",
    "Read before write: Always search (`GET /api/customers?q=...`) and inspect `GET /api/customers/{cid}/full` before creating or mutating records. Use `idempotency_key` wherever supported.",
    "No write replay on timeout: If a write request times out (504/network error), read back the target resource first to check whether it committed before retrying.",
    "Human authorization gate: Holding a valid API token does NOT authorize approving, scheduling, or sending emails/WhatsApp, deleting/merging customers, or changing do-not-send / exclusion flags without explicit user instruction.",
    "Compliance & exclusions: Russia and Iran legal entities are excluded (entity-only; companies legally registered in third countries such as Turkey are not excluded based on beneficial owner background). Never send to bounced/invalid/do-not-send addresses.",
    "Product catalog integrity: Verify sellable grades via `GET /api/products/check?codes=...` before recommending grades. Never invent stock, pricing, certificates, or EU REACH registration/OR details.",
]

_PUBLIC_DOC_HEADERS = {
    "Cache-Control": "public, max-age=60",
    "X-Robots-Tag": "noindex, nofollow",
}

_CACHE: dict[tuple[int, int], dict[str, Any]] = {}


def _sanitize_text(text: str) -> str:
    if not text:
        return ""
    cleaned = text.strip()
    cleaned = re.sub(r"http://127\.0\.0\.1:\d+", "<CRM_BASE_URL>", cleaned)
    cleaned = re.sub(r"/Users/[^\s`'\")]+", "<LOCAL_PATH>", cleaned)
    return cleaned


def _public_base_url(request: Request) -> str:
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    host = forwarded_host or (request.headers.get("host") or "").strip()
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto in {"http", "https"}:
        proto = forwarded_proto
    elif host and not host.startswith(("127.0.0.1", "localhost", "[::1]")):
        proto = "https"
    else:
        proto = request.url.scheme or "http"
    if host:
        return f"{proto}://{host}"
    configured = (os.environ.get("CRM_PUBLIC_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return "https://crm.lanjingchemical.com"


def _classify_group(path: str) -> str:
    if path.startswith("/api/outreach") or path.startswith("/api/daily-focus"):
        return "outreach"
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "api":
        seg = parts[1]
        if seg in _GROUP_LABELS:
            return seg
    return "other"


def _resolve_schema_name(schema: dict[str, Any] | None) -> str | None:
    if not isinstance(schema, dict):
        return None
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        return ref.rsplit("/", 1)[-1]
    if schema.get("type"):
        return str(schema["type"])
    for key in ("anyOf", "oneOf"):
        items = schema.get(key)
        if isinstance(items, list):
            names = [n for n in (_resolve_schema_name(i) for i in items) if n and n != "null"]
            if names:
                return " | ".join(names[:3])
    return None


def _extract_openapi_snapshot(app: Any) -> dict[str, Any]:
    routes_len = len(getattr(app, "routes", ()) or ())
    cache_key = (id(app), routes_len)
    cached = _CACHE.get(cache_key)
    if cached is not None:
        return cached

    raw_schema = app.openapi()
    schemas = copy.deepcopy((raw_schema.get("components") or {}).get("schemas") or {})
    sanitized_paths: dict[str, Any] = {}
    route_entries: list[dict[str, Any]] = []

    http_methods = ("get", "post", "put", "patch", "delete")
    for path, path_item in sorted((raw_schema.get("paths") or {}).items()):
        if not path.startswith("/api/"):
            continue
        if any(path.startswith(prefix) for prefix in _EXCLUDED_PATH_PREFIXES):
            continue
        if not isinstance(path_item, dict):
            continue

        clean_item: dict[str, Any] = {}
        for method in http_methods:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            op_copy = copy.deepcopy(op)
            if op_copy.get("summary"):
                op_copy["summary"] = _sanitize_text(str(op_copy["summary"]))
            if op_copy.get("description"):
                op_copy["description"] = _sanitize_text(str(op_copy["description"]))
            clean_item[method] = op_copy

            params: list[dict[str, Any]] = []
            for p in op_copy.get("parameters") or []:
                if not isinstance(p, dict):
                    continue
                p_schema = p.get("schema") if isinstance(p.get("schema"), dict) else {}
                params.append({
                    "name": p.get("name"),
                    "in": p.get("in"),
                    "required": bool(p.get("required")),
                    "type": _resolve_schema_name(p_schema) or "string",
                })

            req_schema_name = None
            required_fields: list[str] = []
            rb = op_copy.get("requestBody")
            if isinstance(rb, dict):
                content = rb.get("content") or {}
                json_ct = content.get("application/json") or next(iter(content.values()), None)
                if isinstance(json_ct, dict) and isinstance(json_ct.get("schema"), dict):
                    req_schema_name = _resolve_schema_name(json_ct["schema"])
                    if req_schema_name and req_schema_name in schemas:
                        req_def = schemas[req_schema_name]
                        if isinstance(req_def, dict):
                            required_fields = list(req_def.get("required") or [])

            summary = op_copy.get("summary") or ""
            if not summary and op_copy.get("description"):
                summary = str(op_copy["description"]).splitlines()[0].strip()

            route_entries.append({
                "method": method.upper(),
                "path": path,
                "group": _classify_group(path),
                "surface": "main",
                "summary": summary[:180],
                "parameters": params,
                "request_body_schema": req_schema_name,
                "required_fields": required_fields,
            })

        if clean_item:
            sanitized_paths[path] = clean_item

    existing_keys = {(r["method"], r["path"]) for r in route_entries}
    for gw in _GATEWAY_ROUTES:
        if (gw["method"], gw["path"]) not in existing_keys:
            route_entries.append(copy.deepcopy(gw))

    route_entries.sort(key=lambda r: (r["group"], r["path"], r["method"]))

    openapi_clean: dict[str, Any] = {
        "openapi": raw_schema.get("openapi", "3.1.0"),
        "info": {
            "title": "Qingdao Lanjing Chemical CRM API",
            "version": (raw_schema.get("info") or {}).get("version", "0.2.0"),
            "description": (
                "Live HTTP API reference for Qingdao Lanjing Chemical CRM. "
                "This documentation endpoint is public and read-only; all `/api/*` "
                "business routes require authentication via `Authorization: Bearer <token>`."
            ),
        },
        "paths": sanitized_paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Full CRM API token (`ljapi_...`) or External Intake token (`ljint_...`).",
                }
            },
        },
        "security": [{"BearerAuth": []}],
    }

    snapshot = {
        "openapi": openapi_clean,
        "routes": route_entries,
        "schemas_count": len(schemas),
    }
    _CACHE.clear()
    _CACHE[cache_key] = snapshot
    return snapshot


def _filter_routes(
    routes: list[dict[str, Any]],
    *,
    q: str = "",
    prefix: str = "",
    group: str = "",
) -> list[dict[str, Any]]:
    qn = (q or "").strip().lower()
    pn = (prefix or "").strip().lower()
    gn = (group or "").strip().lower()
    out = routes
    if pn:
        out = [r for r in out if r["path"].lower().startswith(pn)]
    if gn:
        out = [r for r in out if r["group"].lower() == gn]
    if qn:
        out = [
            r for r in out
            if qn in r["path"].lower()
            or qn in (r.get("summary") or "").lower()
            or qn in (r.get("group") or "").lower()
            or qn in (r.get("request_body_schema") or "").lower()
        ]
    return out


def _render_llms_txt(base_url: str, route_count: int, schemas_count: int) -> str:
    return f"""# Qingdao Lanjing Chemical CRM API

> Public, unauthenticated API documentation index for AI agents and integrations.
> All business endpoints under `/api/*` require `Authorization: Bearer <token>`.

## Documentation Endpoints (No Login / No Token Required)
- [Quickstart & Complete Route Reference (Markdown)]({base_url}/api-docs.md): Full guide, auth rules, examples, and all {route_count} live routes (supports `?q=<keyword>` and `?group=<group>` filtering).
- [Machine-Readable Route Catalog (JSON)]({base_url}/api-docs.json): Structured JSON catalog of all {route_count} routes and metadata (supports `?q=<keyword>`, `?prefix=/api/...`, `?group=<group>`).
- [Live OpenAPI 3.1 Schema (JSON)]({base_url}/api-docs/openapi.json): Live FastAPI OpenAPI schema with {schemas_count} Pydantic request models.
- [Interactive Web Docs (HTML / Content-Negotiated)]({base_url}/api-docs): Searchable HTML docs in browsers, Markdown for non-HTML clients.

## Base URL & Authentication
- Base URL: `{base_url}`
- Header: `Authorization: Bearer <token>` + `Accept: application/json` + `Content-Type: application/json`
- Full CRM API Token (`ljapi_...`): Issued in CRM > Tools > Customer Intake > Full CRM API Token. Matches the issuing user's web permissions and employee data scope.
- External Intake API Token (`ljint_...`): Narrow scope ONLY for `POST /api/v1/integrations/customers`, `POST /api/v1/integrations/customers/{{cid}}/research`, and `POST /api/v1/integrations/customers/{{cid}}/contacts`.
- Never send internal `X-CRM-*` headers. Never echo or store tokens in logs, prompts, or repositories.

## Core Read-First Workflow
1. `GET /api/customers?q=<company_or_domain>` — check duplicates before creating.
2. `GET /api/customers/{{cid}}/full` — read customer context, contacts, timeline, quotes, tasks, drafts, and audit log.
3. `GET /api/customers/{{cid}}/profile` — read full Markdown research profile.
4. `GET /api/products` or `GET /api/products/check?codes=AO-1010,UV-326` — verify sellable product grades.
5. `GET /api/taxonomy` — fetch controlled status/priority/channel vocabularies.
6. After any write, read back with `GET` to verify. Never blindly replay a timed-out write.

## Hard Safety Rules
- Holding an API token NEVER grants implicit permission to approve, schedule, or send emails/WhatsApp, delete/merge customers, or alter do-not-send/exclusion flags. Require explicit user authorization per action.
- Exclude Russian and Iranian legal entities only (do not exclude third-country registered entities based on beneficial-owner background).
- Do not send to bounced, invalid, or do-not-send contacts.
"""


def _render_markdown_docs(
    base_url: str,
    routes: list[dict[str, Any]],
    total_routes: int,
    schemas_count: int,
    *,
    q: str = "",
    group: str = "",
) -> str:
    lines: list[str] = [
        "# Qingdao Lanjing Chemical CRM · Public API Reference",
        "",
        "> 本接口文档由运行中的 CRM 实时生成，**无需登录、无需 Token 即可直接读取**；不含任何客户数据、密钥或员工账号信息。",
        "> 所有 `/api/*` 业务接口仍受登录态或 `Authorization: Bearer <token>` 权限与员工隔离约束。",
        "",
        "## 1. 文档入口（免登录 / 免 Token）",
        "",
        f"- **Markdown 全量文档**：`GET {base_url}/api-docs.md`（支持 `?q=关键词`、`?group=分组` 过滤）",
        f"- **JSON 结构化清单**：`GET {base_url}/api-docs.json`（支持 `?q=`、`?prefix=/api/...`、`?group=`）",
        f"- **实时 OpenAPI 3.1**：`GET {base_url}/api-docs/openapi.json`（含 {schemas_count} 个数据模型）",
        f"- **AI Agent 入口索引**：`GET {base_url}/llms.txt`",
        f"- **交互式检索网页**：`GET {base_url}/api-docs`",
        "",
        "## 2. 基础地址与认证",
        "",
        f"- **Base URL**：`{base_url}`",
        "- **通用请求头**：",
        "```http",
        "Authorization: Bearer <token>",
        "Accept: application/json",
        "Content-Type: application/json",
        "```",
        "",
        "| Token 类型 | 签发位置 | 权限边界 |",
        "|---|---|---|",
        "| **完整 CRM API Token**（`ljapi_...`） | CRM → 工具 → 客户接入 → 完整 CRM API Token | 与签发人网页权限一致，受员工客户归属、审批与禁联门禁约束 |",
        "| **客户接入 API Token**（`ljint_...`） | CRM → 工具 → 客户接入 → 外部 Agent API | 仅限 `POST /api/v1/integrations/customers`、`/research`、`/contacts` |",
        "",
        "- 不要自行提交 `X-CRM-*` 内部签名头；网关在校验 Token 后负责向后端签发可信员工身份。",
        "- 公网域名在 Cloudflare 后方时，如 Python 默认 `urllib` 触发 403/1010，请改用 `httpx`/`requests` 或标准 User-Agent。",
        "",
        "## 3. 硬性安全与业务边界",
        "",
    ]
    for idx, rule in enumerate(_HARD_RULES, 1):
        lines.append(f"{idx}. {rule}")

    lines.extend([
        "",
        "## 4. 推荐 Agent 工作流与常用示例",
        "",
        "```text",
        "1. GET  /api/health                          确认服务与数据库引擎健康",
        "2. GET  /api/customers?q=<公司名或域名>       先查重，避免重复建档",
        "3. GET  /api/customers/{cid}/full            一次读取客户全量上下文（联系人/事件/待办/报价/邮件草稿）",
        "4. GET  /api/customers/{cid}/profile         读取完整 Markdown 背调档案",
        "5. GET  /api/products/check?codes=AO-1010    校验牌号是否在澜晶可售目录内",
        "6. GET  /api/taxonomy                        获取受控状态与词表",
        "7. 执行写入后 GET 回读确认；写请求超时严禁直接重放",
        "```",
        "",
        "### 4.1 幂等新建客户（完整 Token）",
        "",
        "```http",
        "POST /api/customers",
        "Authorization: Bearer <ljapi_token>",
        "Content-Type: application/json",
        "",
        '{',
        '  "name": "Example Polymer Ltd.",',
        '  "domain": "example-polymer.com",',
        '  "country": "South Korea",',
        '  "on_conflict": "return",',
        '  "notes": "Public-source lead; purchase intent not confirmed"',
        '}',
        "```",
        "",
        "### 4.2 外部 Agent 客户接入（`ljint_` 窄权限 Token）",
        "",
        "```http",
        "POST /api/v1/integrations/customers",
        "Authorization: Bearer <ljint_token>",
        "Content-Type: application/json",
        "",
        '{',
        '  "company_name": "Example Polymer Ltd.",',
        '  "website": "https://example-polymer.com",',
        '  "country": "Germany",',
        '  "products": ["AO-1010", "UV-326"],',
        '  "evidence_urls": ["https://example-polymer.com/products"],',
        '  "idempotency_key": "agent-lead-example-001"',
        '}',
        "```",
        "",
        "### 4.3 Token 管理（网关 4181）",
        "",
        "- `GET /api/my/crm-api-tokens` — 查询本人 Token 列表",
        "- `POST /api/my/crm-api-tokens` — 签发新 Token（`{\"name\": \"Agent\", \"valid_days\": 30}`）",
        "- `POST /api/my/crm-api-tokens/{token_id}/revoke` — 撤销指定 Token（Body `{}`）",
        "",
        "## 5. 实时后端路由目录",
        "",
    ])

    if q or group:
        lines.append(
            f"当前筛选条件：`q={q or '*'}`、`group={group or '*'}` — 命中 **{len(routes)}** / {total_routes} 条路由。"
        )
    else:
        lines.append(
            f"共收录 **{total_routes}** 条实时活跃 API 路由（完整请求体 Schema 见 `{base_url}/api-docs/openapi.json`）。"
        )
    lines.append("")

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in routes:
        grouped[item["group"]].append(item)

    for grp in sorted(grouped.keys(), key=lambda g: (g == "other", g)):
        label = _GROUP_LABELS.get(grp, grp)
        items = grouped[grp]
        lines.append(f"### {label}（{len(items)}）")
        lines.append("")
        lines.append("| Method | Path | Body / Params | Summary |")
        lines.append("|---|---|---|---|")
        for r in items:
            meta_parts: list[str] = []
            if r.get("request_body_schema"):
                req_part = f"body:`{r['request_body_schema']}`"
                if r.get("required_fields"):
                    req_part += f" (req: {','.join(r['required_fields'][:4])})"
                meta_parts.append(req_part)
            qparams = [p["name"] for p in (r.get("parameters") or []) if p.get("in") == "query" and p.get("name")]
            if qparams:
                suffix = "…" if len(qparams) > 4 else ""
                meta_parts.append(f"query:`{','.join(qparams[:4])}{suffix}`")
            meta_str = "; ".join(meta_parts) or "—"
            summary = (r.get("summary") or "—").replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{r['method']}` | `{r['path']}` | {meta_str} | {summary} |")
        lines.append("")

    return "\n".join(lines)


def _render_html_docs(base_url: str, routes: list[dict[str, Any]], schemas_count: int) -> str:
    escaped_base = html.escape(base_url, quote=True)
    routes_json = json.dumps(routes, ensure_ascii=False).replace("</", "<\\/")
    group_labels_json = json.dumps(_GROUP_LABELS, ensure_ascii=False).replace("</", "<\\/")
    agent_prompt = (
        f"你将通过 Qingdao Lanjing Chemical CRM HTTP API（{base_url}）协助工作。"
        f"请先直接读取免登录公开接口文档：{base_url}/llms.txt 与 {base_url}/api-docs.md"
        f"（需要精确字段结构时读取 {base_url}/api-docs/openapi.json 或 {base_url}/api-docs.json?q=关键词）。"
        f"Token 单独提供，请求头使用 Authorization: Bearer <token>，切勿回显 Token。"
        f"所有写操作前先查重并读取完整客户上下文；未经我明确授权，严禁批准、排程或发送邮件/WhatsApp，严禁删除/合并客户或改动禁联状态。"
    )
    agent_prompt_json = json.dumps(agent_prompt, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>澜晶 CRM · 公开接口文档（免登录）</title>
<style>
:root{{color-scheme:dark;--bg:#0f1115;--card:#161a21;--line:#2a313c;--text:#e6e9ee;--muted:#9aa4b2;--accent:#4a90e2;--ok:#2ecc71;--warn:#f5a623;--err:#e74c3c}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;padding:24px 16px 64px}}
.wrap{{max-width:1120px;margin:0 auto}}
header{{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap;margin-bottom:20px}}
h1{{margin:0 0 6px;font-size:24px}}
.sub{{color:var(--muted);margin:0}}
.badge{{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;border:1px solid #2b4c72;background:#132235;color:#8cc2ff;vertical-align:middle;margin-left:8px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:16px}}
.links{{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}}
a.btn,button.btn{{display:inline-flex;align-items:center;gap:6px;padding:8px 13px;border-radius:9px;border:1px solid var(--line);background:#10141a;color:var(--text);text-decoration:none;cursor:pointer;font:inherit;font-size:13px}}
a.btn:hover,button.btn:hover{{border-color:var(--accent)}}
button.btn.primary{{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}}
.codebar{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;margin-top:12px}}
.urlbox{{background:#10141a;border:1px solid var(--line);border-radius:10px;padding:10px 12px}}
.urlbox b{{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}}
.urlbox code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;word-break:break-all;color:#a8d1ff}}
.controls{{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}}
input.search,select.sel{{background:#10141a;border:1px solid var(--line);color:var(--text);border-radius:9px;padding:9px 12px;font:inherit}}
input.search{{flex:1;min-width:240px}}
.stats{{color:var(--muted);font-size:13px}}
.table-wrap{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{text-align:left;padding:9px 10px;border-bottom:1px solid #232934;vertical-align:top}}
th{{color:var(--muted);font-weight:600;position:sticky;top:0;background:var(--card)}}
.m{{display:inline-block;min-width:54px;text-align:center;padding:2px 7px;border-radius:6px;font-family:ui-monospace,Menlo,monospace;font-size:11px;font-weight:700}}
.m-GET{{background:#123026;color:#4be39c}}.m-POST{{background:#152a45;color:#6eb5ff}}.m-PATCH{{background:#362912;color:#f5c26b}}.m-PUT{{background:#2c1d3d;color:#c792ff}}.m-DELETE{{background:#3b181c;color:#ff7b86}}
code.path{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;color:#e6e9ee}}
.meta{{color:var(--muted);font-size:12px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}}
.rules{{margin:8px 0 0;padding-left:18px;color:#c8d0dc}}
.rules li{{margin:4px 0}}
.toast{{position:fixed;right:20px;bottom:20px;background:#1f6feb;color:#fff;padding:10px 14px;border-radius:10px;opacity:0;pointer-events:none;transition:opacity .2s}}
.toast.show{{opacity:1}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Qingdao Lanjing Chemical CRM · API Docs <span class="badge">免登录只读</span></h1>
      <p class="sub">实时同步运行中的 CRM 后端路由（{len(routes)} 条接口 · {schemas_count} 个 Schema）。不含任何客户业务数据或密钥。</p>
    </div>
    <div class="links">
      <button class="btn primary" id="copyPromptBtn">复制给 Agent 的一句话入口</button>
      <a class="btn" href="{escaped_base}/llms.txt" target="_blank" rel="noopener">llms.txt</a>
      <a class="btn" href="{escaped_base}/api-docs.md" target="_blank" rel="noopener">Markdown 全量文档</a>
      <a class="btn" href="{escaped_base}/api-docs.json" target="_blank" rel="noopener">JSON 清单</a>
      <a class="btn" href="{escaped_base}/api-docs/openapi.json" target="_blank" rel="noopener">OpenAPI 3.1</a>
    </div>
  </header>

  <div class="card">
    <b>Agent 免传文件接入地址（直接把网址告诉 Agent 即可）</b>
    <div class="codebar">
      <div class="urlbox"><b>AI Agent 标准入口（llms.txt）</b><code>{escaped_base}/llms.txt</code></div>
      <div class="urlbox"><b>完整 Markdown 接口手册</b><code>{escaped_base}/api-docs.md</code></div>
      <div class="urlbox"><b>结构化 JSON（支持 ?q= 筛选）</b><code>{escaped_base}/api-docs.json</code></div>
      <div class="urlbox"><b>实时 OpenAPI 3.1 规范</b><code>{escaped_base}/api-docs/openapi.json</code></div>
    </div>
    <ul class="rules">
      <li><b>认证方式</b>：调用业务接口 <code>/api/*</code> 时携带 <code>Authorization: Bearer &lt;token&gt;</code>（完整 Token 为 <code>ljapi_...</code>，外部线索接入 Token 为 <code>ljint_...</code>）。</li>
      <li><b>安全红线</b>：拥有 Token 不等于授权批准/排程/发信、删除/合并客户或更改禁联；写请求超时先 <code>GET</code> 回读，勿直接重放。</li>
    </ul>
  </div>

  <div class="card">
    <div class="controls">
      <input class="search" id="q" placeholder="搜索路径、功能、Schema（如 customers / email-outbox / market-radar / products）">
      <select class="sel" id="methodSel">
        <option value="">全部 Method</option>
        <option value="GET">GET</option>
        <option value="POST">POST</option>
        <option value="PATCH">PATCH</option>
        <option value="PUT">PUT</option>
        <option value="DELETE">DELETE</option>
      </select>
      <select class="sel" id="groupSel"><option value="">全部分组</option></select>
      <span class="stats" id="stats"></span>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr><th style="width:76px">Method</th><th>Path</th><th style="width:230px">Body / Query</th><th>Summary</th></tr></thead>
        <tbody id="rows"></tbody>
      </table>
    </div>
  </div>
</div>
<div class="toast" id="toast">已复制到剪贴板</div>
<script>
const ROUTES = {routes_json};
const GROUP_LABELS = {group_labels_json};
const AGENT_PROMPT = {agent_prompt_json};
const qEl = document.getElementById("q");
const mEl = document.getElementById("methodSel");
const gEl = document.getElementById("groupSel");
const rowsEl = document.getElementById("rows");
const statsEl = document.getElementById("stats");
const toastEl = document.getElementById("toast");

const groups = [...new Set(ROUTES.map(r => r.group))].sort((a,b) => (a==="other")-(b==="other") || a.localeCompare(b));
for (const g of groups) {{
  const opt = document.createElement("option");
  opt.value = g;
  opt.textContent = GROUP_LABELS[g] || g;
  gEl.appendChild(opt);
}}

function esc(s) {{
  return String(s || "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
}}

function render() {{
  const q = qEl.value.trim().toLowerCase();
  const m = mEl.value;
  const g = gEl.value;
  const list = ROUTES.filter(r => {{
    if (m && r.method !== m) return false;
    if (g && r.group !== g) return false;
    if (!q) return true;
    return r.path.toLowerCase().includes(q)
      || (r.summary || "").toLowerCase().includes(q)
      || (r.group || "").toLowerCase().includes(q)
      || (r.request_body_schema || "").toLowerCase().includes(q);
  }});
  statsEl.textContent = `显示 ${{list.length}} / ${{ROUTES.length}} 条`;
  rowsEl.innerHTML = list.map(r => {{
    const parts = [];
    if (r.request_body_schema) parts.push("body:" + r.request_body_schema);
    const qp = (r.parameters || []).filter(p => p.in === "query").map(p => p.name);
    if (qp.length) parts.push("query:" + qp.slice(0, 4).join(",") + (qp.length > 4 ? "…" : ""));
    return `<tr>
      <td><span class="m m-${{esc(r.method)}}">${{esc(r.method)}}</span></td>
      <td><code class="path">${{esc(r.path)}}</code></td>
      <td class="meta">${{esc(parts.join(" · ") || "—")}}</td>
      <td>${{esc(r.summary || "—")}}</td>
    </tr>`;
  }}).join("");
}}

qEl.addEventListener("input", render);
mEl.addEventListener("change", render);
gEl.addEventListener("change", render);
document.getElementById("copyPromptBtn").addEventListener("click", async () => {{
  try {{
    await navigator.clipboard.writeText(AGENT_PROMPT);
    toastEl.textContent = "已复制给 Agent 的接入提示词";
  }} catch (_) {{
    toastEl.textContent = AGENT_PROMPT;
  }}
  toastEl.classList.add("show");
  setTimeout(() => toastEl.classList.remove("show"), 2200);
}});
render();
</script>
</body>
</html>"""


@router.api_route("/llms.txt", methods=["GET", "HEAD"])
def get_llms_txt(request: Request):
    snapshot = _extract_openapi_snapshot(request.app)
    base_url = _public_base_url(request)
    body = _render_llms_txt(base_url, len(snapshot["routes"]), snapshot["schemas_count"])
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8", headers=_PUBLIC_DOC_HEADERS)


@router.api_route("/api-docs.md", methods=["GET", "HEAD"])
def get_api_docs_markdown(request: Request, q: str = "", group: str = ""):
    snapshot = _extract_openapi_snapshot(request.app)
    base_url = _public_base_url(request)
    filtered = _filter_routes(snapshot["routes"], q=q, group=group)
    body = _render_markdown_docs(
        base_url,
        filtered,
        len(snapshot["routes"]),
        snapshot["schemas_count"],
        q=q,
        group=group,
    )
    return PlainTextResponse(body, media_type="text/markdown; charset=utf-8", headers=_PUBLIC_DOC_HEADERS)


@router.api_route("/api-docs.json", methods=["GET", "HEAD"])
def get_api_docs_json(request: Request, q: str = "", prefix: str = "", group: str = ""):
    snapshot = _extract_openapi_snapshot(request.app)
    base_url = _public_base_url(request)
    filtered = _filter_routes(snapshot["routes"], q=q, prefix=prefix, group=group)
    payload = {
        "service": "lanjing-crm",
        "company": "Qingdao Lanjing Chemical Co., Ltd.",
        "version": snapshot["openapi"]["info"]["version"],
        "base_url": base_url,
        "auth_required_for_docs": False,
        "auth_required_for_api": True,
        "links": {
            "llms_txt": f"{base_url}/llms.txt",
            "html": f"{base_url}/api-docs",
            "markdown": f"{base_url}/api-docs.md",
            "json": f"{base_url}/api-docs.json",
            "openapi": f"{base_url}/api-docs/openapi.json",
        },
        "auth": {
            "header": "Authorization: Bearer <token>",
            "full_token_prefix": "ljapi_",
            "intake_token_prefix": "ljint_",
            "intake_only_paths": [
                "POST /api/v1/integrations/customers",
                "POST /api/v1/integrations/customers/{customer_id}/research",
                "POST /api/v1/integrations/customers/{customer_id}/contacts",
            ],
            "forbidden_client_headers": ["X-CRM-Signed-User", "X-CRM-Signed-Timestamp", "X-CRM-Signed-Signature"],
        },
        "hard_rules": _HARD_RULES,
        "total_route_count": len(snapshot["routes"]),
        "route_count": len(filtered),
        "schemas_count": snapshot["schemas_count"],
        "groups": _GROUP_LABELS,
        "routes": filtered,
    }
    return JSONResponse(payload, headers=_PUBLIC_DOC_HEADERS)


@router.api_route("/api-docs/openapi.json", methods=["GET", "HEAD"])
def get_public_openapi_json(request: Request):
    snapshot = _extract_openapi_snapshot(request.app)
    base_url = _public_base_url(request)
    schema = dict(snapshot["openapi"])
    schema["servers"] = [{"url": base_url}]
    return JSONResponse(schema, headers=_PUBLIC_DOC_HEADERS)


@router.api_route("/api-docs", methods=["GET", "HEAD"])
def get_api_docs_portal(request: Request, fmt: str = "", q: str = "", group: str = ""):
    fmt_clean = (fmt or "").strip().lower()
    if fmt_clean in {"md", "markdown"}:
        return get_api_docs_markdown(request, q=q, group=group)
    if fmt_clean == "json":
        return get_api_docs_json(request, q=q, group=group)
    accept = (request.headers.get("accept") or "").lower()
    if fmt_clean == "html" or (not fmt_clean and "text/html" in accept):
        snapshot = _extract_openapi_snapshot(request.app)
        base_url = _public_base_url(request)
        body = _render_html_docs(base_url, snapshot["routes"], snapshot["schemas_count"])
        return HTMLResponse(body, headers=_PUBLIC_DOC_HEADERS)
    return get_api_docs_markdown(request, q=q, group=group)
