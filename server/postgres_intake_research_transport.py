"""Explicit private transport replay for original Intake research algorithms.

Every search result, response body or error is supplied by the rehearsal.
No socket, browser, DNS, provider or caller-supplied callback is permitted.
"""
from copy import deepcopy
import prospect_source_identity_resolver as RES
import prospect_website_research as WEB

KEY="synthetic_intake_transport_v1"

def is_transport(value):
    return isinstance(value,dict) and KEY in value

class Transport:
    def __init__(self,value):
        if set(value)!={KEY} or not isinstance(value[KEY],dict):
            raise ValueError("Invalid isolated transport envelope")
        self.data=deepcopy(value[KEY])
        if not set(self.data)<={"search","html","recovery_html","rendered_html"}:
            raise ValueError("Unknown isolated transport channel")
        if any(type(v) is not dict for v in self.data.values()):
            raise ValueError("Explicit response maps required")
        self.missing=[]
        self.calls=[]

    def _response(self,channel,key):
        self.calls.append((channel,key))
        if key not in self.data.get(channel,{}):
            self.missing.append((channel,key))
            raise ValueError("Unprovided synthetic "+channel+" response")
        value=self.data[channel][key]
        if isinstance(value,dict) and set(value)=={"error"} and isinstance(value["error"],str):
            raise ValueError(value["error"])
        return deepcopy(value)

    def search(self,query,limit=8,**kwargs):
        value=self._response("search",query)
        if not isinstance(value,list) or any(not isinstance(r,dict) for r in value):
            self.missing.append(("invalid_search",query))
            raise ValueError("Invalid synthetic search response")
        return value[:limit]

    def html(self,url):
        return self._html("html",url)

    def recovery_html(self,url):
        return self._html("recovery_html",url)

    def _html(self,channel,url):
        value=self._response(channel,url)
        if not isinstance(value,str):
            self.missing.append(("invalid_"+channel,url))
            raise ValueError("Invalid synthetic HTML response")
        return value

    def rendered(self,url):
        html=self._html("rendered_html",url)
        text,links=WEB._parse_html(html)
        return {"url":url,"page_type":"homepage","text":text,"links":links,"html":html}

    def resolve(self,identity,**options):
        def crawl(site,products):
            return WEB.research_website(site,products,fetcher=self.html,
                max_pages=RES.MAX_WEBSITE_PAGES,exact_official_hint=True)
        return RES.resolve_official_site(identity,**options,search_fn=self.search,
            research_fn=crawl,profile_fetcher=self.html,evidence_fetcher=self.html)

    def official(self,site,catalogue,*,shared=False):
        return WEB.research_website(site,catalogue,fetcher=self.html,
            rescue_403=True,exact_official_hint=True,max_pages=WEB.MAX_PAGES,
            recovery_transport=shared,recovery_fetcher=self.recovery_html)

    def require_complete(self):
        if self.missing:
            raise ValueError("Incomplete explicit synthetic transport: "+repr(self.missing[:4]))
