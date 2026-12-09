"""Bounded TLS-verified public original-page transport. No private addresses,
credentialed URLs, arbitrary ports, cross-company redirects or insecure TLS."""
from __future__ import annotations
import socket,ssl,ipaddress,http.client,os,time,re
from urllib.parse import urlsplit,urljoin,urlunsplit
from functools import lru_cache
MAX_BYTES=2_000_000
MAX_REDIRECTS=2
TIMEOUT=6
FAKE=ipaddress.ip_network("198.18.0.0/15")
def enabled():
    return os.environ.get("CRM_SHARED_EVIDENCE_RECOVERY_V1")=="1"
def host(url):
    try:return (urlsplit(url if "://" in url else "https://"+url).hostname or "").lower().rstrip(".").removeprefix("www.")
    except (ValueError,TypeError):return ""
def is_grounding_redirect(url):
    try:
        p=urlsplit(str(url or ""))
        return p.scheme=="https" and host(url)=="vertexaisearch.cloud.google.com" and p.path.startswith("/grounding-api-redirect/")
    except (ValueError,TypeError):
        return False
def validated_url(url,root=None):
    p=urlsplit(url)
    h=p.hostname or ""
    if (p.scheme!="https" or not h or p.username or p.password or p.port not in (None,443)
        or len(url)>1024 or not re.fullmatch(r"[a-zA-Z0-9.-]+",h) or "." not in h):
        raise ValueError("shared_evidence_unsafe_url")
    try:ipaddress.ip_address(h)
    except ValueError:pass
    else:raise ValueError("shared_evidence_ip_literal")
    if root and host(url)!=host(root) and not is_grounding_redirect(root):
        raise ValueError("shared_evidence_cross_company_redirect")
    return p
@lru_cache(maxsize=256)
def _resolve(hostname,bucket):
    addresses={ipaddress.ip_address(x[4][0]) for x in socket.getaddrinfo(hostname,443,type=socket.SOCK_STREAM)}
    if not addresses:raise ValueError("shared_evidence_dns_empty")
    if all(x.is_global for x in addresses):
        return tuple(str(x) for x in sorted(addresses,key=lambda x:(x.version,int(x))))
    if all(x in FAKE for x in addresses):
        from prospect_source_identity_resolver import _double_doh_card_public_ips
        ips=tuple(_double_doh_card_public_ips(hostname,allow_geodns_union=True))
        if not ips or not all(ipaddress.ip_address(x).is_global for x in ips):
            raise ValueError("shared_evidence_fakeip_not_verified")
        return ips
    raise ValueError("shared_evidence_nonpublic_dns")
def resolve_public(hostname):
    return _resolve(hostname,int(time.monotonic()//60))
class Pinned(http.client.HTTPSConnection):
    def __init__(self,h,ip):
        super().__init__(h,443,timeout=TIMEOUT,context=ssl.create_default_context())
        self.ip=ip
    def connect(self):
        raw=socket.create_connection((self.ip,443),self.timeout)
        try:self.sock=self._context.wrap_socket(raw,server_hostname=self.host)
        except BaseException:raw.close();raise
def error_class(error):
    s=str(error).lower()
    if isinstance(error,ssl.SSLCertVerificationError) or "certificate" in s or "cert_verify" in s:return "certificate"
    if "eof" in s or isinstance(error,ssl.SSLError) or "ssl" in s or "tls" in s:return "tls"
    if "timeout" in s or "timed out" in s:return "timeout"
    if "fakeip" in s or "nonpublic" in s or "dns" in s:return "dns"
    if "403" in s:return "http403"
    if "404" in s:return "http404"
    if "redirect" in s:return "identity_redirect"
    return "other"
def _www_fallback_url(url):
    p=urlsplit(str(url or ""))
    h=str(p.hostname or "").lower().rstrip(".")
    if (p.scheme!="https" or not h or h.startswith("www.")
            or is_grounding_redirect(url) or h.count(".")>2):
        return None
    netloc="www."+h+(f":{p.port}" if p.port else "")
    return urlunsplit((p.scheme,netloc,p.path or "/",p.query,""))
def fetch(url,*,resolver=None,connection=None,document=False,_www_tried=False):
    root=url
    validated_url(url)
    resolver=resolver or resolve_public
    connection=connection or Pinned
    try:
        return _fetch_direct(url,root=root,resolver=resolver,connection=connection,document=document)
    except Exception as exc:
        if not _www_tried and error_class(exc) in ("certificate","timeout","tls","other"):
            alt=_www_fallback_url(url)
            if alt:
                try:
                    return _fetch_direct(alt,root=alt,resolver=resolver,connection=connection,document=document)
                except Exception as www_exc:
                    import logging
                    logging.getLogger(__name__).warning("shared_business_transport www fallback failed for %s: %s", alt, type(www_exc).__name__)
        raise
def _fetch_direct(url,*,root,resolver,connection,document=False):
    for _ in range(MAX_REDIRECTS+1):
        p=validated_url(url,root)
        ips=tuple(resolver(p.hostname))
        if not ips or any(not ipaddress.ip_address(x).is_global for x in ips):
            raise ValueError("shared_evidence_nonpublic_dns")
        last=None;redirect=None
        for ip in ips[:2]:
            conn=connection(p.hostname,ip)
            try:
                conn.request("GET",urlunsplit(("","",p.path or "/",p.query,"")),headers={
                    "Host":p.hostname,"User-Agent":"Mozilla/5.0 (compatible; LanjingCRM-Evidence/1.0)",
                    "Accept":"text/html,application/xhtml+xml,application/xml,text/plain,application/pdf" if document else "text/html,application/xhtml+xml,application/xml,text/plain",
                    "Accept-Encoding":"identity","Connection":"close"})
                response=conn.getresponse()
                if response.status in (301,302,303,307,308):
                    location=response.getheader("Location")
                    if not location:raise ValueError("shared_evidence_redirect_missing")
                    redirect=urljoin(url,location);validated_url(redirect,root);break
                if response.status!=200:raise ValueError("shared_evidence_http_"+str(response.status))
                ct=str(response.getheader("Content-Type") or "").lower()
                is_index=p.path.lower().endswith((".xml",".xml.gz","/robots.txt"))
                accepted=(("xml" in ct or "text/plain" in ct) if is_index else ("text/html" in ct or "application/xhtml+xml" in ct))
                if document:accepted=accepted or any(x in ct for x in ("application/pdf","text/plain","application/octet-stream"))
                if not accepted:raise ValueError("shared_evidence_wrong_content_type")
                size=response.getheader("Content-Length")
                if size and size.isdigit() and int(size)>MAX_BYTES:raise ValueError("shared_evidence_page_too_large")
                raw=response.read(MAX_BYTES+1)
                if len(raw)>MAX_BYTES:raise ValueError("shared_evidence_page_too_large")
                if document:return raw,ct
                match=re.search(r"charset\s*=\s*[\"']?([a-zA-Z0-9._-]+)",ct)
                for enc in ([match.group(1)] if match else [])+["utf-8-sig","gb18030","cp1252"]:
                    try:return raw.decode(enc)
                    except (UnicodeError,LookupError):continue
                raise ValueError("shared_evidence_encoding_unknown")
            except ssl.SSLCertVerificationError:raise
            except (OSError,http.client.HTTPException) as exc:last=exc
            finally:conn.close()
        if redirect:
            if is_grounding_redirect(root):
                root=redirect
            url=redirect;continue
        if last:raise last
        raise ValueError("shared_evidence_transport_failed")
    raise ValueError("shared_evidence_redirect_limit")
