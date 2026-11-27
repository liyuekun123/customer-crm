"""M738: explicitly owner-triggered, zero-delivery SMTP AUTH-only verification.

Only the signed employee web POST may call verify_for_owner. No worker,
test email, mail queue, SMTP MAIL FROM, RCPT TO or DATA is authorized.
Passwords are read solely inside the 4181 process from the M737 AES-GCM
vault and are never returned, logged or included in exceptions.
"""
from __future__ import annotations

import ipaddress
import json
import smtplib
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_smtp_auth_receipt_m740 as RECEIPT

TIMEOUT_SECONDS=8
WINDOW_SECONDS=600
MAX_ATTEMPTS=3
FAKE_IP_V4=ipaddress.ip_network("198.18.0.0/15")
DOH_PROVIDERS=(
    "https://cloudflare-dns.com/dns-query",
    "https://dns.google/resolve",
)
_guard=threading.Lock()
_attempts:dict[str,list[float]]={}
_active:set[str]=set()


class SMTPAuthRefused(ValueError):
    """Safe result codes, never third-party error text or credentials."""


def _limit(owner_slot:str,*,now:float|None=None)->None:
    clock=time.monotonic() if now is None else now
    with _guard:
        recent=[t for t in _attempts.get(owner_slot,[])
                if clock-t<WINDOW_SECONDS]
        if owner_slot in _active:
            raise SMTPAuthRefused("already_running")
        if len(recent)>=MAX_ATTEMPTS:
            raise SMTPAuthRefused("rate_limited")
        recent.append(clock)
        _attempts[owner_slot]=recent
        _active.add(owner_slot)


def _release(owner_slot:str)->None:
    with _guard:
        _active.discard(owner_slot)


def _is_public_ip(ip:str)->bool:
    try:return ipaddress.ip_address(ip).is_global
    except ValueError:return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        # A provider redirect cannot introduce a new unvalidated DNS target.
        raise urllib.error.HTTPError(
            req.full_url,code,"DoH redirect refused",headers,fp)


def _https_doh_a_lookup(host:str)->list[str]:
    """Bounded HTTPS-validated DoH ONLY for observed proxy Fake-IP.

    Never use an arbitrary DNS server, user-controlled URL, HTTP downgrade
    or unverified TLS. Results are still required to be public before TCP.
    """
    query=urllib.parse.urlencode({"name":host,"type":"A"})
    for provider in DOH_PROVIDERS:
        url=provider+"?"+query
        context=ssl.create_default_context()
        opener=urllib.request.build_opener(
            urllib.request.ProxyHandler(),
            urllib.request.HTTPSHandler(context=context),
            _NoRedirect())
        request=urllib.request.Request(
            url,headers={
                "Accept":"application/dns-json",
                "User-Agent":"Lanjing-CRM-SMTP-DNS-Verification/1.0"})
        try:
            with opener.open(request,timeout=6) as reply:
                if reply.status!=200:
                    continue
                raw=reply.read(16385)
            if len(raw)>16384:
                continue
            response=json.loads(raw)
            if not isinstance(response,dict) or response.get("Status")!=0:
                continue
            answers=response.get("Answer",[])
            if not isinstance(answers,list) or len(answers)>32:
                continue
            # Reject unrelated A records. Only the queried hostname and
            # CNAME chain (up to five hops) may supply an address.
            names={host.lower().rstrip(".")}
            for _ in range(5):
                changed=False
                for item in answers:
                    if not isinstance(item,dict) or item.get("type")!=5:
                        continue
                    owner=item.get("name")
                    destination=item.get("data")
                    if not isinstance(owner,str) or not isinstance(destination,str):
                        continue
                    if owner.lower().rstrip(".") not in names:
                        continue
                    target=destination.lower().rstrip(".")
                    if not SETTINGS.HOST.fullmatch(target):
                        continue
                    if target not in names:
                        names.add(target)
                        changed=True
                if not changed:break
            found=[]
            for item in answers:
                if not isinstance(item,dict) or item.get("type")!=1:
                    continue
                name=item.get("name")
                value=item.get("data")
                if (not isinstance(name,str) or
                    name.lower().rstrip(".") not in names or
                    not isinstance(value,str)):
                    continue
                try:
                    if not isinstance(ipaddress.ip_address(value),
                                      ipaddress.IPv4Address):
                        continue
                except ValueError:
                    continue
                found.append(value)
            if found:
                # Do not make a public/private mixture safe by filtering.
                return found
        except (OSError,urllib.error.URLError,ValueError,
                UnicodeError,TimeoutError):
            continue
    raise SMTPAuthRefused("secure_dns_unavailable")


def _resolve_pinned_global_ip(
        host:str,port:int,*,resolver=None,doh_resolver=None)->str:
    resolve=resolver or socket.getaddrinfo
    try:
        answer=resolve(host,port,type=socket.SOCK_STREAM)
        addresses={r[4][0] for r in answer}
    except (OSError,IndexError,TypeError,ValueError):
        raise SMTPAuthRefused("dns_unavailable") from None
    if not addresses or len(addresses)>16:
        raise SMTPAuthRefused("dns_unavailable")
    try:
        parsed=[ipaddress.ip_address(ip) for ip in addresses]
    except ValueError:
        raise SMTPAuthRefused("dns_unavailable") from None
    # Reject mixed public/private DNS responses. Do not resolve the
    # hostname again when connecting: this prevents DNS rebinding.
    if all(ip.is_global for ip in parsed):
        return sorted(addresses)[0]
    # A local TUN Fake-IP is NOT a real destination. Only when *every*
    # system answer is in the designated Fake-IP range may we retry via
    # certificate-verified public DoH. Real RFC1918/loopback/ULA,
    # unknown non-global ranges and mixed responses remain blocked.
    if not all(isinstance(ip,ipaddress.IPv4Address) and
               ip in FAKE_IP_V4 for ip in parsed):
        raise SMTPAuthRefused("host_not_public")
    doh=doh_resolver or _https_doh_a_lookup
    try:
        verified=doh(host)
        if (not isinstance(verified,(list,tuple)) or
            not 1<=len(verified)<=16):
            raise SMTPAuthRefused("secure_dns_unavailable")
        public=[ipaddress.ip_address(ip) for ip in verified]
    except SMTPAuthRefused:raise
    except (OSError,ValueError,TypeError):
        raise SMTPAuthRefused("secure_dns_unavailable") from None
    if not all(isinstance(ip,ipaddress.IPv4Address) and
               ip.is_global for ip in public):
        raise SMTPAuthRefused("host_not_public")
    return sorted(str(ip) for ip in public)[0]


class _PinnedSSL(smtplib.SMTP_SSL):
    def __init__(self,server_ip:str,*args,**kwargs):
        self._pinned_server_ip=server_ip
        super().__init__(*args,**kwargs)

    def _get_socket(self,host,port,timeout):
        # Host stays the real DNS name in self._host for SNI and TLS
        # hostname/certificate verification; socket uses validated IP.
        raw=socket.create_connection(
            (self._pinned_server_ip,port),timeout=timeout)
        try:
            return self.context.wrap_socket(
                raw,server_hostname=self._host)
        except BaseException:
            raw.close()
            raise


class _PinnedStartTLS(smtplib.SMTP):
    def __init__(self,server_ip:str,*args,**kwargs):
        self._pinned_server_ip=server_ip
        super().__init__(*args,**kwargs)

    def _get_socket(self,host,port,timeout):
        return socket.create_connection(
            (self._pinned_server_ip,port),timeout=timeout)


def _smtp_auth(host:str,port:int,security:str,
               sender:str,password:str,*,resolver=None,factory=None,
               doh_resolver=None)->None:
    ip=_resolve_pinned_global_ip(
        host,port,resolver=resolver,doh_resolver=doh_resolver)
    context=ssl.create_default_context()
    if security=="ssl_tls" and port==465:
        client=(factory("ssl_tls",ip,host,port,context)
                if factory is not None
                else _PinnedSSL(ip,host,port,timeout=TIMEOUT_SECONDS,
                                context=context))
    elif security=="starttls" and port==587:
        client=(factory("starttls",ip,host,port,context)
                if factory is not None
                else _PinnedStartTLS(ip,host,port,timeout=TIMEOUT_SECONDS))
    else:
        raise SMTPAuthRefused("invalid_tls_configuration")
    try:
        status,_=client.ehlo()
        if status!=250:
            raise SMTPAuthRefused("smtp_protocol_error")
        if security=="starttls":
            if not client.has_extn("starttls"):
                raise SMTPAuthRefused("tls_not_supported")
            client.starttls(context=context)
            status,_=client.ehlo()
            if status!=250:
                raise SMTPAuthRefused("smtp_protocol_error")
        # SSL/TLS was established before EHLO on 465; STARTTLS before AUTH
        # on 587. NO mail()/rcpt()/data()/sendmail() is invoked.
        if not client.has_extn("auth"):
            raise SMTPAuthRefused("smtp_auth_not_supported")
        client.login(sender,password)
    finally:
        try:client.quit()
        except (OSError,smtplib.SMTPException,ssl.SSLError):
            try:client.close()
            except Exception:pass


def verify_for_owner(db:Path,runtime_root:Path,actor:str,account_id:str,
                     *,resolver=None,factory=None,now:float|None=None,
                     doh_resolver=None)->dict:
    """Web-only operator-initiated authentication, no customer mail."""
    spec=SETTINGS.resolve_owner_spec(db,runtime_root,actor,account_id)
    if (resolver is not None or factory is not None or now is not None
            or doh_resolver is not None):
        if not spec.sender.endswith("@example.test"):
            raise SMTPAuthRefused("synthetic_test_hooks_refused")
    _limit(spec.slot,now=now)
    try:
        data=SETTINGS._load(runtime_root,spec)
        if data is None:
            raise SMTPAuthRefused("smtp_not_configured")
        revision=SETTINGS._revision(data)
        try:
            password=SETTINGS.VAULT.open_secret(
                data,SETTINGS._aad(data))
        except SETTINGS.VAULT.VaultUnavailable:
            raise SMTPAuthRefused("encrypted_password_unavailable") from None
        if (SETTINGS.resolve_owner_spec(
                db,runtime_root,actor,account_id)!=spec):
            raise SMTPAuthRefused("account_changed")
        # Existing saved settings have already passed hostname/TLS/owner
        # checks; revalidate before any network connection.
        SETTINGS._record(
            spec,data["smtp_host"],data["smtp_port"],
            data["security"],data["smtp_login"])
        try:
            _smtp_auth(
                data["smtp_host"],data["smtp_port"],data["security"],
                spec.sender,password,resolver=resolver,factory=factory,
                doh_resolver=doh_resolver)
        except smtplib.SMTPAuthenticationError:
            raise SMTPAuthRefused("authentication_rejected") from None
        except ssl.SSLCertVerificationError:
            raise SMTPAuthRefused("tls_certificate_invalid") from None
        except (ssl.SSLError,smtplib.SMTPNotSupportedError):
            raise SMTPAuthRefused("tls_or_auth_unavailable") from None
        except (socket.timeout,TimeoutError):
            raise SMTPAuthRefused("connection_timed_out") from None
        except (smtplib.SMTPException,OSError):
            raise SMTPAuthRefused("smtp_connection_failed") from None
        if SETTINGS._revision(SETTINGS._load(runtime_root,spec))!=revision:
            raise SMTPAuthRefused("settings_changed")
        if SETTINGS.resolve_owner_spec(db,runtime_root,actor,account_id)!=spec:
            raise SMTPAuthRefused("account_changed")
        try:
            proof=RECEIPT.record_after_success(
                db,runtime_root,actor,account_id,spec,revision)
        except RECEIPT.SMTPReceiptRefused as exc:
            if str(exc) in ("account_changed","settings_changed"):
                raise SMTPAuthRefused(str(exc)) from None
            raise SMTPAuthRefused("receipt_storage_unavailable") from None
        return {
            "ok":True,"mailbox":spec.sender,
            "smtp_authentication":"verified","tls_verified":True,
            "smtp_login_accepted":True,"smtp_messages_sent":0,
            **proof,
            "outbound_enabled_by_verification":False,
            "can_send":False,"old_4192_or_4193_modified":False,
        }
    finally:
        _release(spec.slot)
