"""Build standards-friendly reply bodies from stored inbound mail.

Thread identity lives in Message-ID/In-Reply-To/References.  This module adds the
human-readable quoted original that normal mail clients also include in replies.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from html import escape
from email.utils import formataddr
from typing import Any, Mapping

import luoke_business_context as LBC


SIGNATURE = LBC.EMAIL_SIGNATURE_TEXT


def _loads_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    try:
        parsed = json.loads(str(value or "[]"))
    except Exception:
        return []
    return [str(x).strip() for x in parsed if str(x).strip()] if isinstance(parsed, list) else []


def reply_thread_fields(inbound: Mapping[str, Any]) -> tuple[str, list[str]]:
    """Return direct parent Message-ID and full de-duplicated References ancestry."""
    parent = str(inbound.get("message_id") or "").strip()
    refs = _loads_list(inbound.get("references_json"))
    # RFC References must end with the direct parent. Older imported mail
    # sometimes already contains that ID earlier in its ancestry; retaining
    # that position makes a follow-up appear to fork into another thread.
    refs = list(dict.fromkeys(ref for ref in refs if ref != parent))
    if parent:
        refs.append(parent)
    return parent, refs


def _sender(inbound: Mapping[str, Any]) -> str:
    name = str(inbound.get("from_name") or "").strip()
    addr = str(inbound.get("from_addr") or "").strip()
    # This is visible quoted-body text, not an RFC header.  Keep Unicode names
    # human-readable instead of RFC-2047 encoding them via formataddr().
    return f"{name} <{addr}>" if name and addr else (addr or name or "Unknown sender")


def _recipients(inbound: Mapping[str, Any]) -> str:
    values = _loads_list(inbound.get("to_json"))
    return ", ".join(values) if values else LBC.COMPANY["sender_email"]


def _compact_reply_label(inbound: Mapping[str, Any]) -> str:
    name = str(inbound.get("from_name") or "").strip()
    addr = str(inbound.get("from_addr") or "").strip()
    sender = name or addr or "Sender"
    if name and addr and name.lower() != addr.lower():
        sender = f"{name} &lt;{escape(addr)}&gt;"
    else:
        sender = escape(sender)
    raw_date = str(inbound.get("received_at_bj") or "").strip()
    display_date = raw_date
    try:
        display_date = datetime.strptime(raw_date, "%Y-%m-%d %H:%M:%S").strftime("%b %d, %Y at %H:%M")
    except ValueError:
        pass
    return f"{sender} wrote on {escape(display_date)}:"


def _direct_parent_text(value: Any) -> str:
    """Keep the latest visible reply and drop already-quoted older history."""
    text = str(value or "").strip()
    separators = (
        r"(?im)^\s*-{2,}\s*Replied Message\s*-{2,}\s*$",
        r"(?im)^\s*-{2,}\s*Original Message\s*-{2,}\s*$",
        r"(?im)^\s*On .+ wrote:\s*$",
    )
    cut = len(text)
    for pattern in separators:
        match = re.search(pattern, text)
        if match:
            cut = min(cut, match.start())
    return text[:cut].rstrip()


def editable_reply_text(value: Any) -> str:
    """Return only the user-authored reply portion from a full quoted reply body."""
    return _direct_parent_text(value)


def has_visible_reply_quote(body_text: Any, body_html: Any) -> bool:
    """A threaded reply must carry a human-readable quote, not only RFC thread headers."""
    text = str(body_text or "")
    html = str(body_html or "")
    return bool(
        re.search(r"(?i)Original\s+Message", text)
        or re.search(r"(?i)<blockquote\b", html)
        or re.search(r"(?i)class=[\"'][^\"']*gmail_quote", html)
    )


def has_matching_parent_quote(body_text: Any, body_html: Any,
                              parent: Mapping[str, Any]) -> bool:
    """Validate quoted content against the actual parent, not a generic quote.

    Some older drafts retained a random HTML blockquote or 'Original Message'
    label without the real direct parent. Require the direct parent's From,
    Subject and the first substantive original line in the plain-text quote.
    """
    if not has_visible_reply_quote(body_text,body_html):
        return False
    text=str(body_text or "")
    if not re.search(r"(?im)^-{2,}\s*Original Message\s*-{2,}\s*$",text):
        return False
    author=_sender(parent)
    subject=str(parent.get("subject") or "").strip()
    if f"From: {author}" not in text or f"Subject: {subject}" not in text:
        return False
    original=_direct_parent_text(parent.get("body_text"))
    lines=[line.strip() for line in original.splitlines() if line.strip()]
    return not lines or f"> {lines[0]}" in text


def build_reply_body(
    reply_text: str,
    inbound: Mapping[str, Any],
    *,
    signature_text: str | None = None,
) -> str:
    """Append standard Alex signature and a readable quoted copy of the direct parent."""
    reply = LBC.ensure_email_signature(reply_text, signature_text)

    original = _direct_parent_text(inbound.get("body_text"))
    quoted = "\n".join(f"> {line}" if line else ">" for line in original.splitlines())
    meta = [
        "------------------ Original Message ------------------",
        f"From: {_sender(inbound)}",
        f"Date: {str(inbound.get('received_at_bj') or '').strip()}",
        f"To: {_recipients(inbound)}",
        f"Subject: {str(inbound.get('subject') or '').strip()}",
        "",
        quoted,
    ]
    return reply.rstrip() + "\n\n" + "\n".join(meta).rstrip() + "\n"


def append_parent_quote_preserving_existing(
    body_text: Any, body_html: Any, parent: Mapping[str, Any]
) -> tuple[str,str]:
    """Preserve every existing authored/signature byte; append only a quote.

    Used for legacy already-edited drafts. Do NOT run signature normalization
    here: it can rewrite an employee's signature or even another brand's
    signature when the maintenance process has a different runtime context.
    """
    text=str(body_text or "")
    html=str(body_html or "")
    if has_matching_parent_quote(text,html,parent):
        return text,html
    template=build_reply_body("",parent)
    marker="------------------ Original Message ------------------"
    pos=template.find(marker)
    if pos<0:
        raise ValueError("Cannot construct verified visible original quote")
    direct_quote=template[pos:]
    template_html=build_reply_html("",parent)
    marker_html='<br><div class="gmail_quote"'
    hpos=template_html.find(marker_html)
    if hpos<0:
        raise ValueError("Cannot construct verified HTML parent quote")
    direct_quote_html=template_html[hpos:]
    combined_text=text.rstrip()+"\n\n"+direct_quote
    combined_html=html.rstrip()+direct_quote_html if html.strip() else (
        "<div>"+ "<br>".join(escape(x) for x in text.splitlines())+
        "</div>"+direct_quote_html
    )
    return combined_text,combined_html


def _strip_unresolved_cid_images(value: Any) -> str:
    """Drop quoted inline images that cannot be re-emitted with their Content-ID parts.

    The outbound mailer only sends the current draft HTML plus explicit attachments; it
    does not copy inline MIME parts from the historical inbound message.  Keeping
    ``<img src=\"cid:...\">`` in a quoted reply would therefore produce broken-image
    placeholders for recipients.  Restrict the cleanup to IMG tags whose own ``src``
    uses the cid: scheme; ordinary http/https/data images and all surrounding quoted
    text/links are left untouched.
    """
    html = str(value or "")

    def repl(match: re.Match[str]) -> str:
        tag = match.group(0)
        src = re.search(
            r"(?is)\bsrc\s*=\s*(?:([\"'])\s*(.*?)\1|([^\s>]+))",
            tag,
        )
        if not src:
            return tag
        url = (src.group(2) if src.group(1) else src.group(3) or "").strip()
        return "" if url.lower().startswith("cid:") else tag

    return re.sub(r"(?is)<img\b[^>]*>", repl, html)


def _strip_quoted_prior_tracking_pixels(value: Any) -> str:
    """Never carry our old open-count pixel into a newly quoted message.

    Only a known-domain tracking IMG tag is removed from the *direct parent's*
    archived HTML. Other image tags and all visible quote content remain.
    The tracking-preparation service also verifies token ownership when
    handling historical already-created drafts.
    """
    markup = str(value or "")
    return re.sub(
        r'''(?is)<img\b[^>]*\bsrc\s*=\s*(["'])
        https://(?:track\.lanjingchemical\.com|tracking\.example\.test)
        /o/[A-Za-z0-9_-]{40,100}\1[^>]*>''',
        "", markup, flags=re.VERBOSE,
    )


def build_reply_html(
    reply_text: str,
    inbound: Mapping[str, Any],
    *,
    signature_text: str | None = None,
    signature_html: str | None = None,
) -> str:
    """Build an HTML reply with the direct parent in a semantic blockquote."""
    text_signature = str(signature_text if signature_text is not None else LBC.EMAIL_SIGNATURE_TEXT).strip()
    html_signature = str(signature_html if signature_html is not None else LBC.EMAIL_SIGNATURE_HTML).strip()
    reply = LBC.outbound_authored_with_closing(reply_text, text_signature)
    reply_body_html = "<br>".join(escape(line) for line in reply.splitlines())
    reply_html = (
        (reply_body_html + "<br><br>") if reply_body_html else ""
    ) + html_signature

    original_html = _strip_quoted_prior_tracking_pixels(
        _strip_unresolved_cid_images(inbound.get("body_html"))).strip()
    if not original_html:
        original = _direct_parent_text(inbound.get("body_text"))
        original_html = "<br>".join(escape(line) for line in original.splitlines())

    label = _compact_reply_label(inbound)
    return (
        f"<div>{reply_html}</div>"
        "<br><div class=\"gmail_quote\" style=\"margin-top:16px\">"
        f"<div style=\"margin:0 0 8px;color:#6b7280;font-size:12px;line-height:1.5\">{label}</div>"
        "<blockquote class=\"gmail_quote\" "
        "style=\"margin:0;border-left:2px solid #d1d5db;padding-left:12px\">"
        f"{original_html}</blockquote></div>"
    )


def rewrite_reply_preserving_parent_quote(
    edited_text: Any,
    existing: Mapping[str, Any],
    parent: Mapping[str, Any],
) -> tuple[str, str]:
    """Change only the new reply; preserve a VERIFIED old quote byte for byte.

    Both CRM editors submit only authored reply text. If the existing original
    quote matches the actual direct parent, its plain-text and HTML segments
    are copied unchanged. Otherwise derive both from the verified direct
    parent (never from user-supplied arbitrary quoted history).
    """
    authored = editable_reply_text(edited_text)
    fresh_text = build_reply_body(authored, parent)
    fresh_html = build_reply_html(authored, parent)
    old_text = str(existing.get("body_text") or "")
    old_html = str(existing.get("body_html") or "")
    if not has_matching_parent_quote(old_text, old_html, parent):
        return fresh_text, fresh_html

    text_marker = re.compile(r"(?m)^-{2,}\s*Original Message\s*-{2,}\s*$")
    html_marker = re.compile(r'<br><div class="gmail_quote"(?=\s|>)', re.I)
    previous_quote = text_marker.search(old_text)
    generated_quote = text_marker.search(fresh_text)
    previous_html_quote = html_marker.search(old_html)
    generated_html_quote = html_marker.search(fresh_html)
    if not all((previous_quote,generated_quote,previous_html_quote,generated_html_quote)):
        return fresh_text, fresh_html
    return (
        fresh_text[:generated_quote.start()] + old_text[previous_quote.start():],
        fresh_html[:generated_html_quote.start()] + old_html[previous_html_quote.start():],
    )
