"""M6-20: reuse the ACTUAL original CRM customer DOM and stylesheet.

Read-only entry: original index.html #view-customers copied verbatim except
disabling customer creation and activating view. Do NOT execute legacy app.js:
it contains global mutating operations not safe for second user yet.
"""
from __future__ import annotations
from functools import lru_cache
from html import escape
from pathlib import Path

WEB=Path(__file__).resolve().parent.parent/"web"

@lru_cache(maxsize=1)
def original_customer_pane()->str:
    source=(WEB/"index.html").read_text("utf-8")
    start="  <!-- ============ 客户 ============ -->"
    end="  <!-- ============ 潜客候选 ============ -->"
    if source.count(start)!=1 or source.count(end)!=1:
        raise RuntimeError("Original CRM customer template no longer matches")
    pane=source.split(start,1)[1].split(end,1)[0]
    if pane.count('id="view-customers"')!=1 or pane.count('id="detail"')!=1:
        raise RuntimeError("Original CRM customer pane markers changed")
    pane=pane.replace('class="layout view" id="view-customers"',
                      'class="layout view active" id="view-customers"',1)
    pane=pane.replace('class="primary wide" id="btnNewCustomer"',
                      'class="primary wide" id="btnNewCustomer" disabled hidden',1)
    return pane


@lru_cache(maxsize=1)
def original_full_navigation()->str:
    """Original CRM business tabs; remove the strictly admin-only log tab for staff."""
    import re
    source=(WEB/"index.html").read_text("utf-8")
    matches=re.findall(r'<nav class="tabs" id="tabs">(.*?)</nav>',source,re.S)
    if len(matches)!=1:
        raise RuntimeError("Original CRM navigation not found or ambiguous")
    menu=matches[0]
    expected=("today","agentlog","approvals","held","customers","prospects","tools",
              "notifications","attention","wa-inbox","board","search","knowledge")
    found=re.findall(r'<button\b[^>]*data-view="([^"]+)"',menu)
    if tuple(found)!=expected:
        raise RuntimeError("Original CRM navigation changed: review menus before publishing")
    # The signed employee read-only shell does not run the administrator app.js.
    # Never expose its admin-only entry even as an inert/hidden link.
    admin_item='<button class="tab" data-view="agentlog" id="agentLogTab" style="display:none">Agent 日志</button>'
    if menu.count(admin_item)!=1:
        raise RuntimeError("Admin Agent log menu marker changed")
    menu=menu.replace(admin_item,"",1)
    # The legacy read-only rollback shell has no independent held view.
    # The canonical signed CRM retains the fully supported held tab.
    held_item='<button class="tab" data-view="held">已挂起</button>'
    if menu.count(held_item)!=1:
        raise RuntimeError("Held mail menu marker changed")
    menu=menu.replace(held_item,"",1)
    menu=menu.replace('data-view="today"','data-view="today" id="employeeNavHome"',1)
    menu=menu.replace('data-view="customers"','data-view="customers" id="employeeNavCustomers"',1)
    return '<nav class="tabs employee-nav" id="tabs" aria-label="CRM 全部业务菜单">'+menu+'</nav>'



@lru_cache(maxsize=1)
def original_tools_pane()->str:
    """Extract every original Tools subtab and its actual container verbatim."""
    import re
    source=(WEB/"index.html").read_text("utf-8")
    blocks=re.findall(r'  <main class="layout view" id="view-tools">(.*?)</main>',source,re.S)
    if len(blocks)!=1:
        raise RuntimeError("Original CRM Tools page missing/ambiguous")
    body=blocks[0]
    expected=(
      "website-inquiries","dossier","quotes","gaps","dups","country-admission","products",
      "imports","customer-intake","email-address-check","email-engagement-ops",
      "bounces","replies","ai-replies",
      "ai-provider","email-signature","followups","p1-history","backups",
    )
    found=tuple(re.findall(r'data-tool="([^"]+)"',body))
    if found!=expected or body.count('id="toolsBody"')!=1:
        raise RuntimeError("Original Tools feature inventory changed: update integration")
    # The old read-only shell has no website-inquiry module; the canonical
    # signed CRM implements it with employee-scoped access.
    inquiry_item='<button class="subtab" data-tool="website-inquiries">官网询盘监控</button>'
    if body.count(inquiry_item)!=1:
        raise RuntimeError("Website inquiry menu marker changed")
    body=body.replace(inquiry_item,"",1)
    # Keep the administrator's hidden engagement operations out of the
    # employee-only shell, even if the original menu later toggles visibility.
    body=body.replace(
        '<button class="subtab" data-tool="email-engagement-ops" style="display:none">邮件追踪运维</button>',
        "", 1)
    return '<main class="layout view" id="view-tools" data-employee-module="tools">'+body+'</main>'


EMPLOYEE_VIEWS=(
    ("approvals","待审批"),("prospects","潜客候选"),("tools","工具"),
    ("notifications","消息"),("attention","异常"),("wa-inbox","WA消息"),
    ("board","看板"),("search","检索"),("knowledge","洛可历史知识"),
)

def original_module_panels()->str:
    """Restore every original route, always fail closed for unreviewed actions."""
    parts=[]
    for view,label in EMPLOYEE_VIEWS:
        if view=="tools":
            parts.append(original_tools_pane())
            continue
        safe_label=escape(label)
        parts.append(
            f'<main class="layout view" id="view-{view}" '
            f'data-employee-module="{view}"><div class="wide-pane employee-home">'
            '<div class="customer-detail-v2 employee-module-content">'
            '<div class="employee-home-heading"><div>'
            '<div class="employee-home-eyebrow">LANJING · SHARED WORKSPACE</div>'
            f'<h1>{safe_label}</h1>'
            '<p>复用原版菜单。员工操作权限与个人渠道独立控制。</p>'
            '</div><span class="pill st">只读试用</span></div>'
            f'<div class="employee-module-body" id="employeeModule-{view}" '
            'aria-live="polite"><div class="employee-home-panel">'
            '正在载入安全只读内容…</div></div></div></div></main>'
        )
    return "".join(parts)


def page(actor:dict,*,editable:bool=False)->str:
    name=escape(str(actor.get("display_name") or actor["username"]))
    account=escape(str(actor["username"]))
    role=escape(str(actor.get("role") or "sales"))
    initial=escape(str(actor.get("display_name") or actor["username"])[:1].upper())
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>澜晶 CRM · 员工工作台 · {name}</title>
<link rel="stylesheet" href="/styles.css">
<link rel="stylesheet" href="/employee-original.css">
<script src="/employee-original.js?v=7" defer></script>
</head>
<body class="employee-original-readonly">
<header class="topbar employee-topbar">
  <a class="brand employee-brand-link" href="#today" aria-label="返回 CRM 今日工作台">澜晶客户开发 CRM
    <span class="sub">Qingdao Lanjing Chemical · 公司客户资料共享</span>
  </a>
  {original_full_navigation()}
  <div class="top-right employee-identity">
    <div class="top-actions">
      <div class="employee-account-chip" aria-label="当前登录员工">
        <span class="employee-account-avatar" aria-hidden="true">{initial}</span>
        <span class="employee-account-info">
          <strong id="employeeAccountName">{name} <span class="employee-role" id="employeeAccountRole">· {role}</span></strong>
          <small id="employeeAccountEmail">{account}</small>
        </span>
      </div>
      <a class="employee-logout" href="/_auth/logout">退出</a>
    </div>
  </div>
</header>
<main class="layout view" id="view-home">
  <div class="wide-pane employee-home">
    <div class="customer-detail-v2">
      <div class="employee-home-heading">
        <div>
          <div class="employee-home-eyebrow">LANJING · PERSONAL WORKSPACE</div>
          <h1>我的工作台</h1>
          <p>公司客户资料全员共享，客户负责人独立归属。{'本人业务操作已开放，个人通信渠道需单独绑定。' if editable else '当前为只读试用环境。'}</p>
        </div>
        <span class="pill st">{'真实业务数据 · 本人可编辑' if editable else '真实业务数据 · 只读'}</span>
      </div>
      <div id="employeeHomeStats" class="employee-home-stats" aria-live="polite">
        <div class="employee-home-stat"><span>公司客户</span><b>—</b></div>
        <div class="employee-home-stat"><span>本人负责客户</span><b>—</b></div>
        <div class="employee-home-stat"><span>公司开放任务</span><b>—</b></div>
        <div class="employee-home-stat"><span>客户联系人</span><b>—</b></div>
      </div>
      <section class="employee-home-panel">
        <h2>客户工作</h2>
        <p>{'公司全部客户共享查看；本人客户可以新增联系人、登记报价和跟进任务。邮箱与 WA 独立开通后才能发送。' if editable else '可以查看全部客户的资料、联系人、报价和沟通历史。新增、修改、审批和发送尚未开放。'}</p>
        <a class="primary employee-home-action" id="employeeHomeGoCustomers" href="#customers">查看全部客户</a>
      </section>
      <section class="employee-home-panel">
        <h2>我的账号</h2>
        <p>当前登录：<b id="employeeHomeIdentity">{name} · {account}</b></p>
        <p>客户共享查看与负责人归属分开管理；个人邮箱和 WhatsApp 发送主体不共享。</p>
      </section>
    </div>
  </div>
</main>
{original_customer_pane()}
{original_module_panels()}
</body>
</html>"""
