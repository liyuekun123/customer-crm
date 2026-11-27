"""M6-09 fail-closed, opt-in authorization for employee business writes.

The signed gateway establishes who is calling; this layer establishes whose
business object is being changed. Browsing shared timelines remains read-only.
Only audited routes can mutate in CRM_MULTI_USER_AUTH=1. Unknown mutating routes
are deliberately blocked for everyone, including admins, until reviewed.

Never infer ownership from user-controlled request bodies, display-name fields,
email addresses, or an ambient Alex singleton. Existing single-user mode is
unchanged and does not use this module.
"""
from __future__ import annotations

import sqlite3
from starlette.routing import Match

WRITE_METHODS=frozenset({"POST","PUT","PATCH","DELETE"})
ADMIN_ONLY=frozenset({
    "/api/customers/{cid}/handoff",
    "/api/sales-onboarding/stage",
    "/api/sales-onboarding/shadow-email-health",
    "/api/sales-onboarding/activate-login",
    "/api/sales-onboarding/activate-crm-only",
    "/api/sales-onboarding/suspend",
    "/api/sales-onboarding/enable-outbound",
    "/api/sales-onboarding/suspended-email-jobs/{email_id}/inspect",
    "/api/sales-onboarding/suspended-email-jobs/{email_id}/cancel",
})
PERSONAL_SELF_CHECKED=frozenset({
    "/api/intake/quick",
    "/api/intake/customers/{customer_id}/manual-first-touch-release",
    "/api/intake/tokens",
    "/api/intake/tokens/{token_id}/revoke",
    "/api/intake/submissions/{sid}/approve",
    "/api/intake/submissions/{sid}/reject",
    "/api/v1/integrations/customers",
    "/api/email-accounts/{account_id}/signature",
    "/api/email-accounts/{account_id}/inbound-review/decide",
    "/api/notifications/{notification_id}/read",
    "/api/notifications/read-all",
    "/api/push/subscribe",
    "/api/push/subscription",
})
# These are owner-bound writes; all other global/bulk/worker/API mutations are
# *not yet audited* and must remain inaccessible in multiuser mode.
OWNER_RESOURCE_TABLES={
    "contacts":"contacts",
    "quotes":"quotes",
    "events":"events",
    "tasks":"tasks",
    "email-inbound":"email_inbound",
    "email-outbox":"email_outbox",
    "opportunities":"sales_opportunities",
    "samples":"opportunity_samples",
}
ROUTE_RESOURCE_PARAMS={
    "contacts":"cid","quotes":"qid","events":"eid","tasks":"task_id",
    "email-inbound":"inbound_id","email-outbox":"email_id",
    "opportunities":"opportunity_id","samples":"sample_id",
}
# These endpoints have additional internal identity checks in their routers.
PROSPECT_PROMOTIONS=frozenset({
    "/api/prospects/{candidate_id}/promote",
    "/api/prospects/{candidate_id}/add-to-customer-pool",
    # promote-category also triggers a company-global draft builder; block
    # it until per-owner draft creation is independently verified.
})


class ScopeViolation(ValueError):
    pass


def _lookup_route(app, scope):
    """Resolve the actual FastAPI route, including dynamic included routers.

    FastAPI's _IncludedRouter has no top-level path; its generic match always
    returns FULL. Treating that wrapper as an endpoint would deny legitimate
    owner requests (or permit a policy bypass if blindly trusted).
    """
    path=scope.get("path","")
    method=scope.get("method","").upper()
    for route in app.routes:
        contexts=getattr(route,"effective_route_contexts",None)
        if callable(contexts):
            for candidate in contexts():
                if method not in candidate.methods:
                    continue
                m=candidate.path_regex.match(path)
                if m:
                    params={name:candidate.param_convertors[name].convert(value)
                            for name,value in m.groupdict().items()}
                    return candidate.path,params
            continue
        if not getattr(route,"methods",None):
            continue
        match,child=route.matches(scope)
        if match==Match.FULL and getattr(route,"path",None):
            return route.path,dict(child.get("path_params") or {})
    raise ScopeViolation("Unrecognized business mutation endpoint")


def _user(conn, actor_id, asserted_role):
    row=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(actor_id,)).fetchone()
    if not row or row[1]!="active" or row[0]!=asserted_role:
        raise ScopeViolation("Trusted employee identity no longer active")
    return row[0]


def _customer_owner(conn,customer_id,actor):
    if not customer_id:
        raise ScopeViolation("Business object has no customer reference")
    row=conn.execute("SELECT owner_user_id FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not row or not row[0] or row[0]!=actor:
        raise ScopeViolation("Customer belongs to a different employee or is unassigned")
    return customer_id


def _customer_of(conn, table, entity_id):
    if not entity_id:
        raise ScopeViolation("Business item reference missing")
    result=conn.execute("SELECT customer_id FROM "+table+" WHERE id=?",(entity_id,)).fetchone()
    if not result or not result[0]:
        raise ScopeViolation("Business item not found or has no customer")
    return result[0]


def _inbound_bound(conn,inbound_id,actor):
    """Incoming replies must be from the employee's own verified mailbox.

    A customer match alone is not sufficient proof that this actor received
    the message. Legacy unbound inbound records require manual migration.
    """
    row=conn.execute(
        """SELECT i.customer_id,i.mailbox_account_id,i.outbox_id,
                  c.owner_user_id
           FROM email_inbound i
           JOIN customers c ON c.id=i.customer_id
           WHERE i.id=?""",(inbound_id,),
    ).fetchone()
    if not row or not row[0] or row[3]!=actor or not row[1]:
        raise ScopeViolation("Inbound customer or original mailbox is not attributed")
    allowed=conn.execute(
        """SELECT 1 FROM user_channel_bindings b
           JOIN channel_accounts a ON a.id=b.account_id
           WHERE b.user_id=? AND b.account_id=?
             AND b.active=1 AND b.permission='owner'
             AND a.channel='email' AND a.company_id='LANJING'
           LIMIT 1""",(actor,row[1]),
    ).fetchone()
    if not allowed:
        raise ScopeViolation("Inbound message belongs to another employee mailbox")
    if row[2]:
        _email_bound(conn,row[2],actor)
        source=conn.execute(
            "SELECT mailbox_account_id FROM email_outbox WHERE id=?",
            (row[2],),
        ).fetchone()
        if not source or source[0]!=row[1]:
            raise ScopeViolation("Reply is attributed to a different original sender mailbox")
    return row[0]


def _email_bound(conn,email_id,actor):
    # In multi-user mode legacy unbound Alex records must not be silently sent,
    # approved or cancelled via another employee's mailbox.
    r=conn.execute(
        """SELECT e.customer_id,e.sales_owner_user_id,e.mailbox_account_id,
                  c.owner_user_id FROM email_outbox e
           JOIN customers c ON c.id=e.customer_id WHERE e.id=?""",(email_id,),
    ).fetchone()
    if not r or r[0] is None or r[1]!=actor or r[3]!=actor or not r[2]:
        raise ScopeViolation("Email owner, customer owner or immutable mailbox does not match")
    return r[0]


def authorize(conn:sqlite3.Connection, *,actor_id:str,role:str,
              template:str,params:dict,method:str) -> str:
    if method.upper() not in WRITE_METHODS:
        return "read_only"
    role=_user(conn,actor_id,role)
    if template in ADMIN_ONLY:
        if role!="admin":
            raise ScopeViolation("Administrator permission required")
        return "admin_operation"
    if template in {
        "/api/employee-workspace/engagement/v1/emails/{email_id}/prepare",
        "/api/employee-workspace/engagement/v1/emails/{email_id}/revoke",
    } and method.upper()=="POST":
        # The signed actor must own both customer and frozen sender account.
        # Unknown write endpoints still remain denied for every employee.
        customer_id=_email_bound(conn,params.get("email_id"),actor_id)
        _customer_owner(conn,customer_id,actor_id)
        return "engagement_email_owner"
    if (template=="/api/employee-workspace/engagement/v1/contacts/{contact_id}/permission"
            and method.upper()=="POST"):
        owned=conn.execute(
            "SELECT customer_id FROM contacts WHERE id=?",
            (params.get("contact_id"),)).fetchone()
        if not owned:
            raise ScopeViolation("Tracking contact not found")
        _customer_owner(conn,owned[0],actor_id)
        return "engagement_contact_owner"
    if template in {
        "/api/employee-workspace/ai-writing/v1/customers/{customer_id}/compose",
        "/api/employee-workspace/ai-writing/v1/customers/{customer_id}/review",
        "/api/employee-workspace/ai-writing/v1/customers/{customer_id}/ab-preview",
    } and method.upper()=="POST":
        # Authenticated, explicitly enabled, read-only draft previews;
        # no SMTP or CRM draft mutation. Require exact employee ownership.
        _customer_owner(conn,params.get("customer_id"),actor_id)
        return "ai_draft_preview_owner"
    if template in PERSONAL_SELF_CHECKED:
        # The individual handler verifies owner/binding or assigned review.
        return "personally_bound_operation"
    if template=="/api/customers" and method.upper()=="POST":
        return "new_customer_creator"
    if template in PROSPECT_PROMOTIONS and method.upper()=="POST":
        return "human_prospect_promotion"
    if not template.startswith("/api/"):
        raise ScopeViolation("Unsupported mutation scope")
    suffix=template.removeprefix("/api/").split("/")
    kind=suffix[0] if suffix else ""
    if kind=="customers" and len(suffix)>1 and suffix[1].startswith("{"):
        key=suffix[1][1:-1]
        customer_id=params.get(key)
        _customer_owner(conn,customer_id,actor_id)
        return "customer_owner"
    # WA bridge/account ownership is not fully activated; fail closed.
    if kind.startswith("whatsapp") or kind in {"attention-center","wa"}:
        raise ScopeViolation("Personal WhatsApp/attention mutation not yet authorized")
    table=OWNER_RESOURCE_TABLES.get(kind)
    key=ROUTE_RESOURCE_PARAMS.get(kind)
    if table and key and len(suffix)>1 and suffix[1]=="{"+key+"}":
        entity_id=params.get(key)
        if kind=="email-outbox":
            customer_id=_email_bound(conn,entity_id,actor_id)
        elif kind=="email-inbound":
            customer_id=_inbound_bound(conn,entity_id,actor_id)
        else:
            customer_id=_customer_of(conn,table,entity_id)
        _customer_owner(conn,customer_id,actor_id)
        return "resource_owner"
    raise ScopeViolation("This global/bulk/worker mutation has not passed employee isolation audit")


def authorize_http(conn,request,*,actor_id,role):
    template,params=_lookup_route(request.app,request.scope)
    return authorize(conn,actor_id=actor_id,role=role,
                     template=template,params=params,method=request.method)
