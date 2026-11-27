"""M6-24 formal-vs-pilot employee identity preflight (strictly read only)."""
from __future__ import annotations
import re
import sqlite3
from contextlib import closing
from pathlib import Path

EMAIL="iris@lanjingchemical.com"
TOP_LEVEL=("today","approvals","customers","prospects","tools",
           "notifications","attention","wa-inbox","board","search","knowledge")
TOOLS=("dossier","quotes","gaps","dups","country-admission",
       "products","imports","customer-intake","bounces","replies",
       "ai-replies","ai-provider","email-signature","followups",
       "p1-history","backups")


def _database(path:Path):
    file=Path(path).resolve(strict=True)
    c=sqlite3.connect(file.as_uri()+"?mode=ro",uri=True,timeout=7)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    return c


def check(formal_db:Path,pilot_db:Path,index_html:Path)->dict:
    """Only metadata; never return credentials, message bodies or customer names."""
    source=Path(index_html).read_text(encoding="utf-8")
    nav=re.findall(r'<nav class="tabs" id="tabs">(.*?)</nav>',source,re.S)
    tabs=tuple(re.findall(r'data-view="([^"]+)"',nav[0])) if len(nav)==1 else ()
    tools=re.findall(r'<main class="layout view" id="view-tools">(.*?)</main>',source,re.S)
    subtabs=tuple(re.findall(r'data-tool="([^"]+)"',tools[0])) if len(tools)==1 else ()
    with closing(_database(formal_db)) as f,closing(_database(pilot_db)) as p:
        if (f.execute("PRAGMA quick_check").fetchone()[0]!="ok"
                or p.execute("PRAGMA quick_check").fetchone()[0]!="ok"):
            raise ValueError("Employee registry integrity check failed")
        formal_users=[dict(r) for r in f.execute(
            "SELECT id,username,role,status FROM crm_users WHERE username=?",(EMAIL,))]
        pilot_users=[dict(r) for r in p.execute(
            "SELECT id,username,role,status FROM crm_users WHERE username=?",(EMAIL,))]
        alex=[dict(r) for r in f.execute(
            "SELECT id,role,status FROM crm_users WHERE id='usr_alex'")]
        mailbox=[dict(r) for r in f.execute(
            "SELECT id,enabled,verification_status FROM channel_accounts "
            "WHERE company_id='LANJING' AND channel='email' AND address_normalized=?",
            (EMAIL,))]
        owners={r[0]:r[1] for r in f.execute(
            "SELECT owner_user_id,COUNT(*) FROM customers GROUP BY owner_user_id")}
        count=f.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        outbox=f.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
    formal_status=formal_users[0]["status"] if len(formal_users)==1 else "not_registered"
    pilot_status=pilot_users[0]["status"] if len(pilot_users)==1 else "not_registered"
    blockers=[]
    if len(alex)!=1 or alex[0]["role"]!="admin" or alex[0]["status"]!="active":
        blockers.append("alex_admin_baseline_not_verified")
    if len(formal_users)!=1:
        blockers.append("iris_not_staged_in_formal_crm")
    elif formal_users[0]["role"]!="sales" or formal_status!="active":
        blockers.append("formal_iris_not_active")
    if len(mailbox)!=1:blockers.append("independent_mailbox_not_registered")
    if tabs!=TOP_LEVEL:blockers.append("top_level_menu_drift")
    if subtabs!=TOOLS:blockers.append("tools_feature_drift")
    return {
        "formal_iris_username":EMAIL,
        "formal_iris_status":formal_status,
        "formal_iris_role":formal_users[0]["role"] if len(formal_users)==1 else None,
        "pilot_iris_status":pilot_status,
        "separate_identity_registry":Path(formal_db).resolve()!=Path(pilot_db).resolve(),
        "formal_employee_count":len(formal_users),
        "formal_mailbox_registered":len(mailbox)==1,
        "formal_mailbox_enabled":bool(mailbox[0]["enabled"]) if len(mailbox)==1 else False,
        "alex_admin_ok":"alex_admin_baseline_not_verified" not in blockers,
        "company_customers":count,
        "owner_counts":owners,
        "email_outbox_count":outbox,
        "original_menus":len(tabs),
        "original_tool_submodules":len(subtabs),
        "original_feature_inventory_unchanged":tabs==TOP_LEVEL and subtabs==TOOLS,
        "formal_employee_login_ready":not blockers,
        "blockers":blockers,
        "production_mutations":0,
    }
