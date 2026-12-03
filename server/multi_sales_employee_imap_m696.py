"""M6-96 isolated read-only IMAP HTTP bridge for any active Lanjing sales user.

No SMTP imports, queues, scheduler or send routes. Credentials are read from
macOS Keychain only inside this local process (never environment, argv, DB).
Only response headers are fetched, with IMAP READ-ONLY SELECT and BODY.PEEK.
"""
from __future__ import annotations

import argparse
import email
import email.header
import imaplib
import json
import re
import socket
import sqlite3
import ssl
import subprocess
from contextlib import closing
from email.policy import default
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.concurrency import run_in_threadpool

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_credential_m662 as MAIL_CREDENTIAL

KEYCHAIN_SERVICE="com.lanjing.crm.employee.imap"
IMAP_HOST="imap.hostinger.com"
IMAP_PORT=993
ALLOWED_PORTS=range(4200,4216)


class BridgeRefused(RuntimeError):
    pass


def check_owner(database:Path,user_id:str,account_id:str,port:int) -> dict:
    """No cached grant: re-check formal employee identity for EVERY request."""
    if port not in ALLOWED_PORTS:
        raise BridgeRefused("Dedicated employee bridge port not approved")
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                                uri=True,timeout=5)) as conn:
        conn.row_factory=sqlite3.Row
        rows=conn.execute("""SELECT u.username,u.role,u.status,
            c.address_normalized,c.enabled,c.verification_status,b.permission,
            b.active,p.transport_key,p.status AS transport_status FROM crm_users u
            JOIN user_channel_bindings b ON b.user_id=u.id
            JOIN channel_accounts c ON c.id=b.account_id
            LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
            WHERE u.id=? AND c.id=? AND c.company_id='LANJING'
              AND c.channel='email'""",(user_id,account_id)).fetchall()
        if len(rows)!=1:
            raise BridgeRefused("Employee's independent mailbox not uniquely bound")
        x=rows[0]
        sender=str(x["address_normalized"] or "").strip().lower()
        if (x["role"]!="sales" or x["status"]!="active"
                or not x["active"] or x["permission"]!="owner"
                or x["enabled"]!=0 or x["username"].strip().lower()!=sender
                or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@lanjingchemical\.com",sender)):
            raise BridgeRefused("Employee identity, channel owner or disabled-send status changed")
        endpoint=f"http://127.0.0.1:{port}"
        if x["transport_key"] and x["transport_key"]!=endpoint:
            raise BridgeRefused("CRM mailbox transport assigned to another endpoint")
        if x["transport_status"] not in (None,"unconfigured","ready"):
            raise BridgeRefused("CRM mailbox transport status not approved")
        # Once explicitly disconnected, the service may not keep reading
        # merely because launchd restarted it. A fresh service install must
        # be the only path to a new startup.
        import database_access as DB_ACCESS
        order_tail=DB_ACCESS.sql_for(conn,sqlite="ORDER BY created_at DESC,rowid DESC LIMIT 1",pg="ORDER BY created_at DESC NULLS LAST,id DESC LIMIT 1")
        last=conn.execute(f"""SELECT event_type FROM crm_sales_onboarding_audit
            WHERE subject_user_id=? AND mailbox_account_id=?
              AND event_type IN ('self_service_inbound_bridge_verified',
                                 'self_service_inbound_bridge_disconnected',
                                 'self_service_inbound_bridge_reconnect_requested')
            {order_tail}""",
            (user_id,account_id)).fetchone()
        if (last and last[0]=="self_service_inbound_bridge_disconnected"
                and x["transport_status"]!="ready"):
            raise BridgeRefused("Employee has disconnected this bridge")
        other=conn.execute("""SELECT p.transport_key FROM mailbox_transport_profiles p
             JOIN channel_accounts c ON c.id=p.mailbox_account_id
             WHERE c.id<>? AND c.company_id='LANJING' AND c.channel='email'
               AND p.transport_key IS NOT NULL""",(account_id,)).fetchall()
        for y in other:
            if y[0] in (endpoint,f"http://localhost:{port}"):
                raise BridgeRefused("Bridge endpoint assigned to another mailbox")
        return {"mailbox_id":sender,"account_id":account_id,
                "owner_user_id":user_id,"port":port}


def read_keychain(email_address:str,*,runner=subprocess.run,service:str|None=None) -> str:
    if service is not None and (not isinstance(service,str) or
        not re.fullmatch(r"com\.lanjing\.crm\.mailhub\.4193\.[a-f0-9]{32}",service)):
        raise BridgeRefused("Employee credential namespace not permitted")
    service=service or KEYCHAIN_SERVICE
    try:
        result=runner(["/usr/bin/security","find-generic-password",
            "-s",service,"-a",email_address,"-w"],
            capture_output=True,text=True,timeout=9,check=False)
    except (OSError,subprocess.SubprocessError) as exc:
        raise BridgeRefused("Employee mailbox Keychain record not available") from exc
    secret=result.stdout.rstrip("\r\n") if result.returncode==0 else ""
    if not secret:
        raise BridgeRefused("Employee mailbox Keychain record not available")
    return secret


def _open_imap(mailbox:str,password:str,*,imap_factory=None):
    factory=imap_factory or imaplib.IMAP4_SSL
    session=factory(IMAP_HOST,IMAP_PORT,ssl_context=ssl.create_default_context(),timeout=12)
    try:
        state,_=session.login(mailbox,password)
        if state!="OK":
            raise BridgeRefused("Employee IMAP authentication refused")
        return session
    except BaseException:
        try:session.logout()
        except Exception:pass
        raise


def preflight_imap(mailbox:str,password:str,*,imap_factory=None):
    conn=_open_imap(mailbox,password,imap_factory=imap_factory)
    try:
        status,_=conn.select("INBOX",readonly=True)
        if status!="OK":
            raise BridgeRefused("Employee IMAP read-only INBOX not available")
    finally:
        try:conn.logout()
        except Exception:pass


def _decode_header(text:str) -> str:
    try:
        return str(email.header.make_header(email.header.decode_header(text or "")))[:400]
    except (UnicodeError,ValueError):
        return str(text or "")[:400]


def header_search(mailbox:str,password:str,limit:int,*,imap_factory=None) -> list:
    if not isinstance(limit,int) or not 1<=limit<=20:
        raise BridgeRefused("IMAP preview item limit is 1-20")
    conn=_open_imap(mailbox,password,imap_factory=imap_factory)
    try:
        state,_=conn.select("INBOX",readonly=True)
        if state!="OK":raise BridgeRefused("IMAP READ-ONLY selection refused")
        code,uids=conn.uid("SEARCH",None,"ALL")
        if code!="OK":raise BridgeRefused("IMAP search failed")
        candidates=(uids[0] or b"").split()[-limit:] if uids else []
        out=[]
        for uid in reversed(candidates):
            if not uid.isdigit():continue
            result,data=conn.uid("FETCH",uid,
                "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
            if result!="OK":raise BridgeRefused("Header-only IMAP fetch failed")
            header=next((r[1] for r in data if isinstance(r,tuple)
                        and isinstance(r[1],bytes)),b"")
            msg=email.message_from_bytes(header,policy=default)
            out.append({"uid":uid.decode("ascii"),"date":str(msg.get("Date") or "")[:80],
                "from_addr":_decode_header(str(msg.get("From") or "")),
                "subject":_decode_header(str(msg.get("Subject") or "")),
                "message_id":str(msg.get("Message-ID") or "")[:400]})
        return out
    finally:
        try:conn.logout()
        except Exception:pass


def create_app(*,database:Path,user_id:str,account_id:str,port:int,
               password:str,imap_factory=None):
    check_owner(database,user_id,account_id,port)
    if not password:
        raise BridgeRefused("Employee Keychain credential unavailable")
    def identity():
        return check_owner(database,user_id,account_id,port)
    async def health(request):
        try: data=identity()
        except (BridgeRefused,sqlite3.Error,OSError):
            return JSONResponse({"ok":False,"read_only":True,
                "outbound_enabled":False},status_code=403)
        return JSONResponse({"ok":True,"company_id":"LANJING",
            "mailbox_id":data["mailbox_id"],"service":"lanjing-employee-imap-readonly",
            "port":port,"account_isolated":True,"scheduler_running":False,
            "read_only":True,"outbound_enabled":False})
    async def history(request):
        try:
            data=identity()
            args=await request.json()
            if (not isinstance(args,dict)
                or args.get("folder","INBOX")!="INBOX"
                or args.get("criterion","ALL")!="ALL"):
                return JSONResponse({"ok":False,"detail":"Invalid read-only IMAP request"},status_code=422)
            limit=args.get("limit",10)
            items=await run_in_threadpool(header_search,
                data["mailbox_id"],password,limit,imap_factory=imap_factory)
            return JSONResponse({"ok":True,"items":items})
        except (BridgeRefused,sqlite3.Error,OSError):
            return JSONResponse({"ok":False,"detail":"Mailbox not accessible"},status_code=403)
        except (imaplib.IMAP4.error,socket.timeout,ssl.SSLError):
            return JSONResponse({"ok":False,"detail":"IMAP read unavailable"},status_code=503)
        except (json.JSONDecodeError,UnicodeDecodeError):
            return JSONResponse({"ok":False,"detail":"Invalid request"},status_code=422)
    return Starlette(debug=False,routes=[
        Route("/health",health,methods=["GET"]),
        Route("/imap/history-search",history,methods=["POST"])])


def main():
    parser=argparse.ArgumentParser(description="Read-only employee IMAP bridge")
    parser.add_argument("--database",type=Path,required=True)
    parser.add_argument("--user-id",required=True)
    parser.add_argument("--account-id",required=True)
    parser.add_argument("--port",type=int,required=True)
    a=parser.parse_args()
    try:
        owner=check_owner(a.database,a.user_id,a.account_id,a.port)
        slot=HUB._slot(a.account_id,owner["mailbox_id"])
        service=MAIL_CREDENTIAL.KEYCHAIN_PREFIX+slot[:32]
        password=read_keychain(owner["mailbox_id"],service=service)
        preflight_imap(owner["mailbox_id"],password)
    except (BridgeRefused,imaplib.IMAP4.error,socket.timeout,ssl.SSLError,sqlite3.Error,OSError):
        raise SystemExit("Independent read-only employee IMAP bridge refused startup")
    import uvicorn
    uvicorn.run(create_app(database=a.database,user_id=a.user_id,
        account_id=a.account_id,port=a.port,password=password),
        host="127.0.0.1",port=a.port,log_level="warning",access_log=False)


if __name__=="__main__":main()
