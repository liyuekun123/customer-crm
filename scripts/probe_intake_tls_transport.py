"""Engineering-only stratified public HTTPS diagnostics. No business data mutation."""
import sys,json,collections,socket,ipaddress,subprocess,concurrent.futures,time,os
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import prospect_website_research as W
import prospect_source_identity_resolver as S
def classify(e):
    s=str(e).lower()
    if "certificate" in s or "cert_verify" in s:return "certificate"
    if "eof" in s:return "eof"
    if "timeout" in s or "timed out" in s:return "timeout"
    if "403" in s:return "http403"
    if "redirect" in s:return "redirect"
    if "non_public" in s:return "nonpublic_dns"
    return type(e).__name__
def sample(rows):
    groups=collections.defaultdict(list)
    for r in rows:
        if r["failure_class"]!="tls_certificate_or_handshake":continue
        err=r["research_error"].lower()
        k="eof" if "unexpected_eof" in err else "self_signed" if "self-signed" in err else "expired" if "expired" in err else "timeout" if "handshake" in err else "other"
        groups[k].append(r)
    return [(k,r) for k,cap in [("eof",10),("other",4),("self_signed",2),("expired",2),("timeout",2)] for r in groups[k][:cap]]
def probe(pair):
    kind,r=pair
    host=W.urlparse("https://"+r["domain"]).hostname
    url="https://"+host+"/"
    out={"customer_id":r["customer_id"],"original":kind}
    try:
        ips={ipaddress.ip_address(x[4][0]) for x in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)}
        out["dns"]="global" if ips and all(x.is_global for x in ips) else "nonpublic"
    except Exception as e:out["dns"]=classify(e);return out
    if out["dns"]!="global":
        if not ips or not all(x in ipaddress.ip_network("198.18.0.0/15") for x in ips):
            return out
        out["dns"]="fake_ip_198_18_15"
        try:
            public=S._double_doh_card_public_ips(host)
            out["dual_doh"]="agreed_public"
            ips={ipaddress.ip_address(x) for x in public}
        except Exception as e:
            out["dual_doh"]=str(e)[:100];return out
        direct=lambda u:S._safe_fetch_evidence_page(u,allow_verified_card_fakeip=True)
    else:
        direct=S._safe_fetch_evidence_page
    for label,fn in [("httpx_default",W._default_fetch),("pinned_direct",direct)]:
        t=time.monotonic()
        try:fn(url);out[label]="html_ok"
        except Exception as e:out[label]=classify(e)
        out[label+"_seconds"]=round(time.monotonic()-t,2)
    # curl uses the same public IP and original TLS name, no redirects, no credentials.
    ip=sorted(str(x) for x in ips if x.version==4)
    if ip:
        try:
            cp=subprocess.run(["/usr/bin/curl","--noproxy","*","--resolve",host+":443:"+ip[0],"--proto","=https","--max-time","8","--max-redirs","0","--silent","--show-error","--output","/dev/null","--write-out","%{http_code}",url],capture_output=True,text=True,timeout=10)
            out["curl_direct"]="http_"+cp.stdout if not cp.returncode else "curl_exit_"+str(cp.returncode)
        except Exception as e:out["curl_direct"]=classify(e)
    return out
if __name__=="__main__":
    rows=json.loads((ROOT/"reports/iris_intake_category_audit_20261127.json").read_text())["rows"]
    selection=sample(rows)
    assert len(selection)==20,len(selection)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:results=list(ex.map(probe,selection))
    report={"sample_count":len(results),"proxy_env_present":{k:bool(os.environ.get(k)) for k in ("HTTPS_PROXY","HTTP_PROXY","ALL_PROXY","https_proxy","http_proxy","all_proxy")},"rows":results}
    (ROOT/"reports/iris_tls_transport_probe_20261127.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps(report,ensure_ascii=False))
