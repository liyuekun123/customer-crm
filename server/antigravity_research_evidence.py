"""A06 isolated research evidence primitives, not a production Agent route.

Native search events are discovery evidence only. Original page contents must
come from the CRM's existing pinned-public-HTTPS reader. Do not equate a model's
source list or a DONE tool event with proof of the reported claim.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from urllib.parse import urlsplit

from agent_provider_adapter import strict_json, ProtocolError
from agent_web_tools import PublicHTTPS, safe_url, decode_page, MAX_EXCERPT
import provider_profiles as NETWORK
from prospect_website_research import _parse_html

MAX_EVENTS_BYTES = 8 * 1024 * 1024


class ResearchEvidenceError(ValueError):
    pass


@dataclass(frozen=True)
class ResearchActivity:
    conversation_id: str
    searches_attempted: int
    searches_completed: int
    searches_failed: int
    original_reads_reported: int
    status: str = "native_tool_events_only"


def search_activity(stdout, *, exit_code, model, max_searches=3):
    """Accept only known single-session CLI tool events in the research probe.

    No raw queries or source content returned to the status UI. This validator
    is retrospective, NOT a pre-execution permission boundary.
    """
    if type(exit_code) is not int or exit_code != 0:
        raise ResearchEvidenceError("nonzero_exit")
    if not isinstance(stdout, str) or len(stdout.encode()) > MAX_EVENTS_BYTES:
        raise ResearchEvidenceError("invalid_stream")
    if type(max_searches) is not int or not 0 <= max_searches <= 12:
        raise ResearchEvidenceError("invalid_budget")
    cid = None
    final = None
    calls = {}
    input_steps = set()
    try:
        for line in stdout.splitlines():
            if not line.strip():
                continue
            event = strict_json(line)
            if not isinstance(event, dict) or final is not None:
                raise ResearchEvidenceError("invalid_event_order")
            kind = event.get("event")
            if kind == "init":
                meta = event.get("init")
                if cid or not isinstance(meta, dict) or meta.get("model") != model:
                    raise ResearchEvidenceError("invalid_init")
                cid = event.get("conversation_id")
                if not isinstance(cid,str) or not cid or meta.get("permission_mode") != "request-review":
                    raise ResearchEvidenceError("invalid_session")
            elif kind == "step_update":
                step = event.get("step_update")
                if not cid or not isinstance(step,dict) or step.get("conversation_id") != cid:
                    raise ResearchEvidenceError("invalid_step")
                idx = step.get("step_index")
                if type(idx) is not int or idx < 0:
                    raise ResearchEvidenceError("invalid_step_index")
                if step.get("step_type") == "user_input":
                    input_steps.add(idx)
                if step.get("step_type") != "tool" and not step.get("tool_name") and not step.get("tool_info"):
                    if step.get("subagent_info"):
                        raise ResearchEvidenceError("unexpected_delegation")
                    continue
                info = step.get("tool_info")
                name = step.get("tool_name")
                if not isinstance(info,dict) or name != info.get("name") or name != "search_web":
                    # The isolated native-search probe never grants a page,
                    # browser, MCP, command or file tool.
                    raise ResearchEvidenceError("unexpected_tool")
                args = info.get("parameters")
                if not isinstance(args,dict) or set(args)-{"query","domain"} or not isinstance(args.get("query"),str):
                    raise ResearchEvidenceError("invalid_search_args")
                fingerprint = hashlib.sha256(repr(sorted(args.items())).encode()).hexdigest()
                state = step.get("state")
                if state == "ACTIVE":
                    if idx in calls and calls[idx] != (fingerprint,"ACTIVE"):
                        raise ResearchEvidenceError("invalid_tool_transition")
                    calls[idx] = (fingerprint,"ACTIVE")
                    if len(calls)>max_searches:
                        raise ResearchEvidenceError("search_budget_exceeded")
                elif state in ("DONE","ERROR"):
                    if calls.get(idx) != (fingerprint,"ACTIVE"):
                        raise ResearchEvidenceError("unbound_tool_result")
                    if state=="DONE" and info.get("error"):
                        raise ResearchEvidenceError("contradictory_tool_result")
                    calls[idx]=(fingerprint,state)
                else:
                    raise ResearchEvidenceError("invalid_tool_state")
            elif kind == "result":
                final=event.get("result")
                if not isinstance(final,dict):
                    raise ResearchEvidenceError("invalid_result")
            else:
                raise ResearchEvidenceError("unknown_event")
    except (ProtocolError,TypeError,UnicodeError) as exc:
        raise ResearchEvidenceError("invalid_stream") from exc
    if (not cid or not final or final.get("conversation_id")!=cid or
            final.get("status")!="SUCCESS" or final.get("error") or
            final.get("finished_reason") not in (None,"","stop","completed") or
            final.get("num_turns")!=1 or len(input_steps)!=1 or
            any(state=="ACTIVE" for _,state in calls.values())):
        raise ResearchEvidenceError("incomplete_research")
    return ResearchActivity(cid,len(calls),sum(s=="DONE" for _,s in calls.values()),
                            sum(s=="ERROR" for _,s in calls.values()),0)


@dataclass(frozen=True)
class OriginalPage:
    requested_url: str
    final_url: str
    fetched_at: str
    body_sha256: str
    excerpt: str = field(repr=False)
    truncated: bool = False

    def supports_quote(self, quote):
        # Whitespace-normalized literal substring only, not semantic entailment.
        if not isinstance(quote,str) or not quote.strip():
            return False
        normalized=" ".join(quote.split())
        return normalized in " ".join(self.excerpt.split())


class PublicSourceReader:
    """Bounded per-assignment public original reader.

    Trusted CRM caller supplies an exact allowed host set, not the Agent.
    Existing PublicHTTPS enforces DNS and pinned TLS at each redirect.
    No native URL auto-approval, private data, auth or global MCP changes.
    """
    def __init__(self, allowed_hosts, *, max_reads=3, network=None, allowed_urls=(), allow_public_urls=False):
        if type(max_reads) is not int or not 1<=max_reads<=12:
            raise ResearchEvidenceError("invalid_read_budget")
        if (not isinstance(allowed_hosts,(set,frozenset,list,tuple))
                or len(allowed_hosts)>24 or (not allowed_hosts and not allowed_urls and not allow_public_urls)):
            raise ResearchEvidenceError("invalid_host_scope")
        hosts=set()
        for host in allowed_hosts:
            if not isinstance(host,str):
                raise ResearchEvidenceError("invalid_host_scope")
            canonical=safe_url("https://"+host+"/")
            if canonical!="https://"+host+"/":
                raise ResearchEvidenceError("invalid_host_scope")
            hosts.add(host)
        self._hosts=frozenset(hosts)
        self._allow_public_urls=bool(allow_public_urls)
        if not isinstance(allowed_urls,(list,tuple)) or len(allowed_urls)>12:
            raise ResearchEvidenceError("invalid_url_scope")
        self._urls=frozenset(safe_url(url) for url in allowed_urls)
        self._remaining=max_reads
        # Reuse the existing CRM Fake-IP-aware resolver: only all-Fake-IP
        # answers may trigger authenticated public DNS re-resolution. Neither
        # private addresses nor the Fake-IP itself can be used for a socket.
        # PublicHTTPS still rechecks DNS and pins each authorized TLS hop.
        self._network=network or PublicHTTPS(resolver=_verified_public_dns)
        self._pages={}

    def _authorized(self,url):
        try:
            canonical=safe_url(url)
            if self._allow_public_urls:
                return True
            if canonical in self._urls:
                return True
            hostname=(urlsplit(canonical).hostname or "").lower().rstrip(".")
            for allowed in self._hosts:
                base=allowed.lower().rstrip(".")
                root=base[4:] if base.startswith("www.") else base
                if hostname==base or hostname==root or hostname.endswith("."+root):
                    return True
            return False
        except ValueError:
            return False

    def _read_via_cdp(self, canonical, cdp_mod):
        cdp_page=cdp_mod.fetch_page_text(canonical)
        final_url=safe_url(cdp_page.get("final_url") or canonical)
        if not self._authorized(final_url):
            raise ResearchEvidenceError("source_binding_mismatch")
        content=str(cdp_page.get("text") or "")
        if not content.strip():
            raise ResearchEvidenceError("empty_original")
        page=OriginalPage(
            canonical,
            final_url,
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            hashlib.sha256(content.encode("utf-8")).hexdigest(),
            content[:MAX_EXCERPT],
            len(content)>MAX_EXCERPT,
        )
        self._pages[canonical]=page
        return page

    def read(self,url):
        canonical=safe_url(url)
        if not self._authorized(canonical):
            raise ResearchEvidenceError("url_outside_assignment_scope")
        if canonical in self._pages:
            return self._pages[canonical]
        if self._remaining<=0:
            raise ResearchEvidenceError("read_budget_exceeded")
        # Consume budget on each attempt, including failures.
        self._remaining-=1
        import local_chrome_cdp as CDP
        cdp_ready=CDP.is_available()
        if cdp_ready and CDP.prefers_cdp(canonical):
            try:
                return self._read_via_cdp(canonical,CDP)
            except ResearchEvidenceError:
                raise
            except CDP.ChromeCDPBlockedError as exc:
                raise ResearchEvidenceError("cdp_blocked:"+str(exc)) from exc
            except Exception:
                pass
        try:
            fetched=self._network.fetch(canonical,authorize=self._authorized)
        except Exception as exc:
            if cdp_ready and not isinstance(exc,ResearchEvidenceError) and getattr(exc,"code","") not in (
                    "invalid_url","unsafe_url","unsafe_host","literal_ip_denied","unsafe_path","query_url_denied","nonpublic_dns"):
                try:
                    return self._read_via_cdp(canonical,CDP)
                except ResearchEvidenceError:
                    raise
                except Exception:
                    pass
            raise
        if fetched.requested_url!=canonical or not self._authorized(fetched.final_url):
            raise ResearchEvidenceError("source_binding_mismatch")
        raw,encoding=decode_page(fetched)
        if fetched.content_type.lower().startswith("text/plain"):
            content=raw
        else:
            content,_=_parse_html(raw)
        if (not content or len(content.strip())<180) and cdp_ready:
            try:
                cdp_page=CDP.fetch_page_text(canonical)
                cdp_final=safe_url(cdp_page.get("final_url") or canonical)
                if not self._authorized(cdp_final):
                    raise ResearchEvidenceError("source_binding_mismatch")
                cdp_text=str(cdp_page.get("text") or "")
                if len(cdp_text.strip())>len((content or "").strip()):
                    page=OriginalPage(canonical,cdp_final,datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        hashlib.sha256(cdp_text.encode("utf-8")).hexdigest(),cdp_text[:MAX_EXCERPT],
                        len(cdp_text)>MAX_EXCERPT)
                    self._pages[canonical]=page
                    return page
            except ResearchEvidenceError:
                raise
            except Exception:
                pass
        if not content or not content.strip():
            raise ResearchEvidenceError("empty_original")
        page=OriginalPage(canonical,fetched.final_url,fetched.fetched_at,
            hashlib.sha256(fetched.body).hexdigest(),content[:MAX_EXCERPT],
            len(content)>MAX_EXCERPT)
        self._pages[canonical]=page
        return page

    def verify_quote(self,url,quote):
        # Only actually fetched, task-bound originals; never fetch as a side
        # effect of validating model output. No guessed or snippet-only proof.
        canonical=safe_url(url)
        page=self._pages.get(canonical)
        return bool(page and page.supports_quote(quote))


def _verified_public_dns(host):
    canonical=safe_url("https://"+host+"/")
    if canonical!="https://"+host+"/":
        raise ResearchEvidenceError("invalid_dns_host")
    return NETWORK.check_public_host(canonical)
