"""Account-scoped IMAP read-only transport; no SMTP or mutation methods.

Only child workers should construct this class. Production network activation
is disabled by default; tests inject a fake IMAP factory.
"""
from __future__ import annotations
import imaplib
import ipaddress
import os
import socket
import ssl
from dataclasses import dataclass
from multi_sales_mail_hub_runtime_m659 import RuntimeSpec

class ReadonlyIMAPDenied(ValueError):pass

@dataclass(frozen=True)
class IMAPReadonlyConfig:
    host:str='imap.hostinger.com'
    port:int=993
    timeout:int=10

def _public_endpoint(host,port,*,resolver=None):
    """Resolve once and pin a single public IP before opening the socket."""
    try:
        infos=(resolver or socket.getaddrinfo)(
            host,port,type=socket.SOCK_STREAM,proto=socket.IPPROTO_TCP)
        if not infos:raise ReadonlyIMAPDenied("IMAP DNS unavailable")
        addresses=[]
        for family,kind,proto,_canon,sockaddr in infos:
            if family not in (socket.AF_INET,socket.AF_INET6) or kind!=socket.SOCK_STREAM:
                raise ReadonlyIMAPDenied("Unsupported IMAP DNS response")
            ip=ipaddress.ip_address(sockaddr[0])
            if not ip.is_global:
                raise ReadonlyIMAPDenied("Non-public IMAP address")
            addresses.append((family,kind,proto,sockaddr))
        return addresses[0]
    except (OSError,ValueError,IndexError,TypeError):
        raise ReadonlyIMAPDenied("IMAP DNS validation failed") from None


class _PinnedTLSIMAP(imaplib.IMAP4_SSL):
    """Connect to the validated IP; TLS SNI and hostname verify original host."""
    def _create_socket(self,timeout):
        family,kind,proto,sockaddr=_public_endpoint(self.host,self.port)
        raw=socket.socket(family,kind,proto)
        try:
            raw.settimeout(timeout)
            raw.connect(sockaddr)
            return self.ssl_context.wrap_socket(raw,server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def commissioned_tls_factory(*, enabled:bool=False):
    """Opt-in TLS IMAP factory; caller must separately authorize vault use.

    Only a pinned provider hostname is supported. This does not authorize
    SMTP or changing the existing 4192/4193 services.
    """
    if not enabled or os.environ.get("LANJING_4193_IMAP_SHADOW_ENABLED")!="1":
        raise ReadonlyIMAPDenied("Real IMAP shadow access disabled")
    if os.environ.get("CRM_TEST_MODE")=="1":
        raise ReadonlyIMAPDenied("Real IMAP forbidden in synthetic tests")
    def connect(host,port,*,timeout):
        if host!="imap.hostinger.com" or port!=993 or not 1<=timeout<=15:
            raise ReadonlyIMAPDenied("Unapproved IMAP endpoint")
        return _PinnedTLSIMAP(host,port,ssl_context=ssl.create_default_context(),
                              timeout=timeout)
    return connect


class AccountReadonlyIMAP:
    def __init__(self,spec:RuntimeSpec,password:str,*,factory=None,enabled=False,config=None):
        if not enabled or not isinstance(spec,RuntimeSpec) or not password:
            raise ReadonlyIMAPDenied('IMAP read-only worker not authorized')
        if spec.keychain_account!=spec.sender:
            raise ReadonlyIMAPDenied('Account sender mismatch')
        if factory is None:
            raise ReadonlyIMAPDenied('Production IMAP factory not commissioned')
        self.spec=spec
        self._password=password
        self._factory=factory
        self.config=config or IMAPReadonlyConfig()

    def auth_only(self)->dict:
        """Authenticate and logout; no SELECT, SEARCH, FETCH or STORE."""
        client=None
        try:
            client=self._factory(self.config.host,self.config.port,timeout=self.config.timeout)
            result=client.login(self.spec.sender,self._password)
            if result[0]!='OK':
                raise ReadonlyIMAPDenied('IMAP login rejected')
            return {'ok':True,'account_id':self.spec.account_id,
                    'slot':self.spec.slot,'sender':self.spec.sender,
                    'authenticated':True,'mail_read':False,
                    'readonly':True,'send_enabled':False}
        except (OSError,imaplib.IMAP4.error):
            raise ReadonlyIMAPDenied('IMAP unavailable') from None
        finally:
            if client is not None:
                try:client.logout()
                except Exception:pass

    def status(self)->dict:
        client=None
        try:
            client=self._factory(self.config.host,self.config.port,timeout=self.config.timeout)
            result=client.login(self.spec.sender,self._password)
            if result[0]!='OK':raise ReadonlyIMAPDenied('IMAP login rejected')
            typ,_=client.select('INBOX',readonly=True)
            if typ!='OK':raise ReadonlyIMAPDenied('Read-only select rejected')
            typ,ids=client.search(None,'ALL')
            if typ!='OK':raise ReadonlyIMAPDenied('IMAP search rejected')
            count=len(ids[0].split()) if ids and ids[0] else 0
            return {'ok':True,'account_id':self.spec.account_id,
                    'slot':self.spec.slot,'sender':self.spec.sender,
                    'message_count':count,'readonly':True,'send_enabled':False}
        except (OSError,imaplib.IMAP4.error) as exc:
            raise ReadonlyIMAPDenied('IMAP unavailable') from None
        finally:
            if client is not None:
                try:client.logout()
                except Exception:pass
