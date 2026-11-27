"""Private employee communications on a shared company customer registry.

The customer's owner is NEVER evidence of which mailbox received/sent an
email. Only recorded mailbox provenance authorizes any email projection.
Unbound historical messages can only be viewed by the legacy Alex identity.
WhatsApp messages are unavailable to other users until a dedicated channel
provenance link is implemented. Do not expose company-wide switches.
"""
from __future__ import annotations
import sqlite3


LEGACY_ALEX_ID="usr_alex"
PRIVATE_CHANNELS=("email","whatsapp","wa")


def account_ids(conn:sqlite3.Connection, uid:str,channel:str="email") -> tuple[str,...]:
    if not uid:return ()
    rows=conn.execute("""SELECT a.id FROM channel_accounts a
       JOIN user_channel_bindings b ON b.account_id=a.id
       JOIN crm_users u ON u.id=b.user_id
       WHERE b.user_id=? AND u.status='active' AND b.active=1
         AND a.company_id='LANJING' AND a.channel=?
         AND b.permission IN ('owner','delegate')
       ORDER BY a.id""",(uid,channel)).fetchall()
    return tuple(r[0] for r in rows)


def _match(conn:sqlite3.Connection,uid:str,column:str,channel:str="email") -> tuple[str,list]:
    """Parameterized predicate for an explicitly attributed private channel."""
    ids=account_ids(conn,uid,channel)
    terms=[];args=[]
    if ids:
        terms.append(column+" IN ("+",".join("?" for _ in ids)+")")
        args.extend(ids)
    # Historical old CRM mail was handled solely by Alex's 4192 bridge.
    # This NEVER applies to another employee and does not infer from the
    # customer owner, which may change after transfer.
    if channel=="email" and uid==LEGACY_ALEX_ID:
        terms.append(column+" IS NULL")
    return ("("+" OR ".join(terms)+")" if terms else "0",args)


def email_row(conn,uid,alias:str,table:str):
    if table not in {"email_outbox","email_inbound","email_bounces"}:
        raise ValueError("Unapproved mail provenance source")
    return _match(conn,uid,alias+".mailbox_account_id")


def event_row(conn,uid,alias="e",*,set_membership=False):
    """No direct unproven email-event fallback. Match inbound/outbox provenance."""
    inbound,ia=email_row(conn,uid,"i","email_inbound")
    outbound,oa=email_row(conn,uid,"o","email_outbox")
    # A manually typed private-channel transcript is normalized to 'other'
    # so it cannot masquerade as verified transport. Its visible content is
    # nevertheless restricted to the signed author, not the customer team.
    manual_private=(f"({alias}.source IS NULL OR "
        f"{alias}.source NOT LIKE 'signed_manual_private:%' OR "
        f"{alias}.source LIKE ?)")
    # A large list needs the same positive provenance test without
    # rescanning the mail tables once per event. NULL cannot grant access:
    # both EXISTS and positive IN in this WHERE expression reject it.
    inbound_match=(f"{alias}.id IN (SELECT i.event_id FROM email_inbound i WHERE {inbound})"
        if set_membership else
        f"EXISTS (SELECT 1 FROM email_inbound i WHERE i.event_id={alias}.id AND {inbound})")
    outbound_match=(f"{alias}.id IN (SELECT o.crm_event_id FROM email_outbox o WHERE {outbound})"
        if set_membership else
        f"EXISTS (SELECT 1 FROM email_outbox o WHERE o.crm_event_id={alias}.id AND {outbound})")
    return (f"(({alias}.channel NOT IN ('email','whatsapp','wa') AND "
            +manual_private+") OR "
            f"({alias}.channel='email' AND ("+inbound_match+" OR "+outbound_match+
            ")))",["signed_manual_private:"+uid+":%",*ia,*oa])


def reply_event(conn,uid,alias="e",*,set_membership=False):
    # Reply events require a corresponding inbound ID and receiving mailbox.
    # Sent-event provenance cannot authorize an incoming email transcript.
    pred,args=email_row(conn,uid,"i","email_inbound")
    match=(f"{alias}.id IN (SELECT i.event_id FROM email_inbound i WHERE {pred})"
           if set_membership else
           f"EXISTS (SELECT 1 FROM email_inbound i WHERE i.event_id={alias}.id AND {pred})")
    return (f"({alias}.direction='in' AND {alias}.channel='email' AND "+match+")",args)


def analyzed_reply(conn,uid,alias="x"):
    pred,args=email_row(conn,uid,"i","email_inbound")
    return (f"EXISTS (SELECT 1 FROM email_inbound i "
            f"WHERE i.id={alias}.inbound_id AND {pred})",args)


def generated_followup(conn,uid,alias="x"):
    pred,args=email_row(conn,uid,"o","email_outbox")
    return (f"EXISTS (SELECT 1 FROM email_outbox o "
            f"WHERE o.id={alias}.outbox_id AND {pred})",args)
