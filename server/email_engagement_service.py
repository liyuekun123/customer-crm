"""Lanjing email engagement: opt-in, low-confidence telemetry.

No external mail send, approval or prospect development occurs here. Production
schema migration and edge deployment are separately gated by the owner.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import secrets
import sqlite3
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import email_outbox_service as OUTBOX
import email_engagement_edge_publish as EDGE

SCHEMA = """
CREATE TABLE IF NOT EXISTS email_engagement_permissions (
 contact_id TEXT PRIMARY KEY REFERENCES contacts(id),
 customer_id TEXT NOT NULL REFERENCES customers(id),
 allowed INTEGER NOT NULL DEFAULT 0 CHECK(allowed IN (0,1)),
 legal_basis TEXT NOT NULL,
 policy_version TEXT NOT NULL,
 evidence_ref TEXT NOT NULL,
 recorded_by TEXT NOT NULL,
 recorded_at_utc TEXT NOT NULL,
 expires_at_utc TEXT,
 revoked_at_utc TEXT
);
CREATE TABLE IF NOT EXISTS email_engagement_manifests (
 email_id TEXT PRIMARY KEY REFERENCES email_outbox(id) ON DELETE CASCADE,
 customer_id TEXT NOT NULL REFERENCES customers(id),
 contact_id TEXT NOT NULL REFERENCES contacts(id),
 sender_user_id TEXT NOT NULL,
 rendered_hash TEXT NOT NULL,
 policy_version TEXT NOT NULL,
 render_version TEXT NOT NULL DEFAULT 'engagement-v1',
 created_at_utc TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1,
 revoked_at_utc TEXT
);
CREATE TABLE IF NOT EXISTS email_engagement_links (
 link_id TEXT PRIMARY KEY,
 email_id TEXT NOT NULL REFERENCES email_engagement_manifests(email_id) ON DELETE CASCADE,
 destination_url TEXT NOT NULL,
 product_category TEXT NOT NULL DEFAULT '',
 grade_hint TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS email_engagement_tokens (
 token_hash TEXT PRIMARY KEY,
 email_id TEXT NOT NULL REFERENCES email_engagement_manifests(email_id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('open','click')),
 link_id TEXT REFERENCES email_engagement_links(link_id),
 expires_at_utc TEXT NOT NULL,
 revoked_at_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_engagement_tokens_email ON email_engagement_tokens(email_id);
CREATE TABLE IF NOT EXISTS email_engagement_observations (
 event_id TEXT PRIMARY KEY,
 email_id TEXT NOT NULL REFERENCES email_engagement_manifests(email_id),
 customer_id TEXT NOT NULL REFERENCES customers(id),
 contact_id TEXT NOT NULL REFERENCES contacts(id),
 kind TEXT NOT NULL CHECK(kind IN ('open','click')),
 link_id TEXT REFERENCES email_engagement_links(link_id),
 observed_at_utc TEXT NOT NULL,
 bot_suspected INTEGER NOT NULL DEFAULT 0,
 source TEXT NOT NULL DEFAULT 'edge',
 confidence TEXT NOT NULL DEFAULT 'low',
 dedup_key TEXT NOT NULL UNIQUE,
 created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_engagement_customer_time
 ON email_engagement_observations(customer_id,observed_at_utc);
CREATE INDEX IF NOT EXISTS idx_engagement_email_time
 ON email_engagement_observations(email_id,observed_at_utc);
CREATE TABLE IF NOT EXISTS email_engagement_rollups (
 email_id TEXT PRIMARY KEY REFERENCES email_engagement_manifests(email_id),
 first_open_utc TEXT,
 last_open_utc TEXT,
 open_requests INTEGER NOT NULL DEFAULT 0,
 unique_open_windows INTEGER NOT NULL DEFAULT 0,
 click_requests INTEGER NOT NULL DEFAULT 0,
 qualified_clicks INTEGER NOT NULL DEFAULT 0,
 unique_clicked_links INTEGER NOT NULL DEFAULT 0,
 last_click_utc TEXT,
 updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS email_engagement_global_switch (
 id INTEGER PRIMARY KEY CHECK(id=1),
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 updated_by TEXT NOT NULL,
 updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS email_engagement_customer_switches (
 customer_id TEXT PRIMARY KEY REFERENCES customers(id),
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 updated_by TEXT NOT NULL,
 updated_at_utc TEXT NOT NULL
);
"""

class EngagementError(ValueError):
    pass


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def schema_ready(conn: sqlite3.Connection) -> bool:
    from database_access import table_exists
    return table_exists(conn, "email_engagement_manifests")


def switches_ready(conn: sqlite3.Connection) -> bool:
    from database_access import table_exists
    return (
        table_exists(conn, "email_engagement_global_switch")
        and table_exists(conn, "email_engagement_customer_switches")
    )


def tracking_switches(conn: sqlite3.Connection, customer_id: str | None = None) -> dict:
    """Effective runtime switch with customer OFF taking priority over global ON."""
    ready = switches_ready(conn)
    global_enabled = True
    customer_enabled = True
    customer_override = None
    if ready:
        row = conn.execute(
            "SELECT enabled FROM email_engagement_global_switch WHERE id=1"
        ).fetchone()
        if row is not None:
            global_enabled = bool(row[0])
        if customer_id:
            row = conn.execute(
                "SELECT enabled FROM email_engagement_customer_switches WHERE customer_id=?",
                (customer_id,),
            ).fetchone()
            if row is not None:
                customer_override = bool(row[0])
                customer_enabled = customer_override
    return {"switches_ready": ready, "global_enabled": global_enabled,
            "customer_enabled": customer_enabled, "customer_override": customer_override,
            "effective_enabled": global_enabled and customer_enabled}


def effective_mode(conn: sqlite3.Connection) -> str:
    """The explicit administrator switch owns the live/off runtime mode.

    Until the first global selection, keep the original owner_test baseline.
    Test fixtures always remain isolated regardless of switch records.
    """
    configured = os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE", "off")
    if configured == "test":
        return configured
    if switches_ready(conn):
        row = conn.execute(
            "SELECT enabled FROM email_engagement_global_switch WHERE id=1"
        ).fetchone()
        if row is not None:
            return "live" if bool(row[0]) else "off"
    return configured


def live_switch_explicit(conn: sqlite3.Connection) -> bool:
    if not switches_ready(conn):
        return False
    return bool(conn.execute(
        "SELECT 1 FROM email_engagement_global_switch WHERE id=1 AND enabled=1"
    ).fetchone())


def migrate_empty_schema(conn: sqlite3.Connection) -> None:
    """Only call for approved maintenance or an isolated synthetic test DB."""
    conn.executescript(SCHEMA)


def active_for_tests_or_consent(conn: sqlite3.Connection | None = None) -> bool:
    mode = effective_mode(conn) if conn is not None else os.environ.get(
        "CRM_EMAIL_ENGAGEMENT_MODE", "off")
    if mode == "test":
        return os.environ.get("CRM_TEST_MODE") == "1"
    if mode == "owner_test":
        # One self-controlled mailbox can be exercised before the general
        # privacy-policy rollout, never any prospect or a different employee.
        return (os.environ.get("CRM_EMAIL_ENGAGEMENT_EDGE_READY") == "1"
                and bool(_owner_test_scope()))
    if mode != "live":
        return False
    if conn is not None and live_switch_explicit(conn):
        return os.environ.get("CRM_EMAIL_ENGAGEMENT_EDGE_READY") == "1"
    return (os.environ.get("CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED") == "1"
            and os.environ.get("CRM_EMAIL_ENGAGEMENT_EDGE_READY") == "1")


def _owner_test_scope() -> tuple[str, str, str, str] | None:
    email = os.environ.get("CRM_ENGAGEMENT_OWNER_TEST_EMAIL", "").strip().casefold()
    customer = os.environ.get("CRM_ENGAGEMENT_OWNER_TEST_CUSTOMER", "").strip()
    contact = os.environ.get("CRM_ENGAGEMENT_OWNER_TEST_CONTACT", "").strip()
    owner = os.environ.get("CRM_ENGAGEMENT_OWNER_TEST_OWNER", "").strip()
    if (email == "liyuekunqd@gmail.com" and customer == "CUS-0281"
            and contact == "CON-0405" and owner == "usr_alex"):
        return email, customer, contact, owner
    return None


def _owner_test_matches(*, email: str, customer: str, contact: str,
                        owner: str) -> bool:
    scope = _owner_test_scope()
    return bool(scope and scope == (
        str(email or "").strip().casefold(), str(customer or "").strip(),
        str(contact or "").strip(), str(owner or "").strip()))


def owner_test_permission_allowed(conn: sqlite3.Connection, actor: str,
                                  contact_id: str) -> bool:
    if (effective_mode(conn) != "owner_test"
            or not active_for_tests_or_consent(conn)):
        return False
    row = conn.execute(
        """SELECT x.customer_id,x.email,c.owner_user_id
           FROM contacts x JOIN customers c ON c.id=x.customer_id
           WHERE x.id=?""", (contact_id,),
    ).fetchone()
    return bool(row and _owner_test_matches(
        email=row[1], customer=row[0], contact=contact_id,
        owner=row[2]) and actor == row[2])

def _is_formal_fixture(conn: sqlite3.Connection) -> bool:
    from database_access import db_dialect
    if db_dialect(conn) == "postgresql":
        return False
    return any(
        (str(row[2] or "").replace("\\", "/").endswith("/server/data/lanjing_crm.db")
         or str(row[2] or "").endswith("lanjing_crm.db"))
        for row in conn.execute("PRAGMA database_list")
    )

def _forbid_test_on_formal_db(conn: sqlite3.Connection) -> None:
    if os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE") == "test" and _is_formal_fixture(conn):
        raise EngagementError("Test tracking mode must never operate on formal CRM data")


def _valid_primary_external_recipient(conn, row: dict) -> None:
    # Tokens belong to an email, not to a person. CC/BCC must not silently
    # disable globally enabled tracking: any recipient may trigger requests.
    import email_reply_all_recipients as REPLY_ALL
    if not row.get("contact_id"):
        raise EngagementError("A named CRM contact is required")
    target = str(row.get("to_addr") or "").strip().casefold()
    contact = conn.execute(
        "SELECT email,is_do_not_send FROM contacts WHERE id=? AND customer_id=?",
        (row["contact_id"], row["customer_id"]),
    ).fetchone()
    is_reply = bool(row.get("reply_to_inbound_id"))
    if not contact or not REPLY_ALL.contact_matches_to_addr(
        contact[0], target, is_reply=is_reply
    ):
        raise EngagementError("Recipient does not match this customer contact")
    if is_reply:
        addrs = REPLY_ALL.parse_address_list(target)
        if not addrs or any("@" not in a for a in addrs):
            raise EngagementError("At least one valid external recipient required")
        if any(a.endswith("@lanjingchemical.com") for a in addrs):
            raise EngagementError("Internal recipients are not client signals")
        for a in addrs:
            dnc = conn.execute(
                "SELECT 1 FROM contacts WHERE customer_id=? AND lower(trim(email))=? AND is_do_not_send=1 LIMIT 1",
                (row["customer_id"], a),
            ).fetchone()
            if dnc:
                raise EngagementError("Do-not-send contact cannot be tracked")
    else:
        if not target or "," in target or ";" in target or "@" not in target:
            raise EngagementError("Exactly one external recipient required")
        if target.endswith("@lanjingchemical.com"):
            raise EngagementError("Internal recipients are not client signals")
    if contact[1]:
        raise EngagementError("Do-not-send contact cannot be tracked")


def _target_allowed(url: str) -> bool:
    try:
        p = urlsplit(html.unescape(url))
        path = p.path.lower()
        return (p.scheme == "https" and (p.hostname or "").lower()
            in {"lanjingchemical.com", "www.lanjingchemical.com"}
            and not p.username and not p.password and p.port in (None, 443)
            and not p.query and not p.fragment
            and not any(word in path for word in
                        ("unsubscribe", "privacy", "login", "payment", "checkout"))
            and (re.match(r"^/(product|products|catalogue|catalog|downloads?)\b", path)
                 or path.endswith(".pdf")))
    except ValueError:
        return False


def _labels(url: str) -> tuple[str, str]:
    path = urlsplit(html.unescape(url)).path.lower()
    if "catalog" in path or "brochure" in path:
        return "catalogue", ""
    for family in ("hals", "uv", "ao", "fr"):
        if family in path:
            match = re.search(r"(?i)"+family+r"[-_/]([0-9a-z]+)", path)
            return family.upper(), match.group(1).upper() if match else ""
    return "", ""


def render_approved_preview(source_html: str, body_text: str, base_url: str):
    """Returns complete HTML, token details, and link details before approval."""
    if source_html.strip():
        markup = source_html
    else:
        safe = html.escape(body_text or "").replace("\n", "<br>\n")
        markup = "<html><body><div>"+safe+"</div></body></html>"
    if re.search(r"/o/[A-Za-z0-9_-]{40,}", markup):
        raise EngagementError("Tracking pixel already present")
    if not base_url.startswith("https://") or urlsplit(base_url).hostname not in {
            "track.lanjingchemical.com", "tracking.example.test"}:
        raise EngagementError("Tracking endpoint is not allowlisted")
    links: list[dict] = []
    tokens: list[dict] = []

    def replace_href(match):
        url = html.unescape(match.group(3))
        if not _target_allowed(url):
            return match.group(0)
        raw = secrets.token_urlsafe(32)
        lid = "lnk_"+secrets.token_hex(10)
        category, grade = _labels(url)
        links.append({"link_id": lid, "destination_url": url,
                      "product_category": category, "grade_hint": grade})
        tokens.append({"hash": _token_hash(raw), "kind": "click", "link_id": lid,
                       "raw": raw})
        return match.group(1)+"href="+match.group(2)+base_url+"/c/"+raw+match.group(2)

    markup = re.sub(
        r'(\b)href\s*=\s*(["\'])(https://[^"\']+)\2',
        replace_href, markup, flags=re.IGNORECASE,
    )
    open_raw = secrets.token_urlsafe(32)
    tokens.append({"hash": _token_hash(open_raw), "kind": "open",
                   "link_id": None, "raw": open_raw})
    pixel = ('<img src="'+base_url+'/o/'+open_raw+
             '" width="1" height="1" alt="" style="display:none">')
    markup = re.sub(r"</body\s*>", lambda m: pixel+m.group(0), markup,
                    count=1, flags=re.IGNORECASE)
    if pixel not in markup:
        markup += pixel
    return markup, tokens, links


def clean_verified_replacement_html(conn: sqlite3.Connection,
                                    source_email_id: str, cloned_html: str, *, proven_presend=False) -> str:
    """Remove ONLY the source email's proven tracking decoration from a clone.

    Replacements are new mail identities: reusing an old open/click token
    would attribute the replacement to the failed parent. Never strip an
    unknown pixel or an edited arbitrary HTML fragment.
    """
    markup = str(cloned_html or "")
    if not re.search(r"https://(?:track\.lanjingchemical\.com|tracking\.example\.test)/[oc]/",
                     markup):
        return markup
    if not schema_ready(conn):
        raise EngagementError("Source tracking manifest unavailable")
    original = conn.execute("SELECT * FROM email_outbox WHERE id=?",
                            (source_email_id,)).fetchone()
    allowed = bool(original and original["status"] in ("failed", "delivery_unconfirmed"))
    if proven_presend:
        allowed = bool(original and original["status"] in ("failed","cancelled")
                       and original["smtp_status"]=="preflight_refused"
                       and original["delivery_status"]=="blocked_before_smtp"
                       and not any(original[k] for k in ("sent_at","smtp_message_id","crm_event_id"))
                       and original["content_hash"]==OUTBOX.compute_content_hash(dict(original)))
    if (not allowed or str(original["body_html"] or "") != markup):
        raise EngagementError("Replacement is not an exact failed source clone")
    if not conn.execute("SELECT 1 FROM email_engagement_manifests WHERE email_id=?",
                        (source_email_id,)).fetchone():
        raise EngagementError("Source tracking manifest unavailable")
    pixel_pattern = re.compile(
        r'<img src="https://(?:track\.lanjingchemical\.com|tracking\.example\.test)/o/'
        r'([A-Za-z0-9_-]{40,})" width="1" height="1" alt="" style="display:none">')
    pixels = list(pixel_pattern.finditer(markup))
    if len(pixels) != 1:
        raise EngagementError("Source tracking pixel cannot be uniquely verified")
    source_token_hash = _token_hash(pixels[0].group(1))
    if not conn.execute("""SELECT 1 FROM email_engagement_tokens
         WHERE token_hash=? AND email_id=? AND kind='open'""",
         (source_token_hash, source_email_id)).fetchone():
        raise EngagementError("Source tracking pixel is not owned by failed email")
    markup = pixel_pattern.sub("", markup, count=1)

    click_pattern = re.compile(
        r'''(href\s*=\s*)(["'])(https://(?:track\.lanjingchemical\.com|tracking\.example\.test)/c/([A-Za-z0-9_-]{40,}))\2''',
        re.IGNORECASE)
    def restore_link(match):
        link = conn.execute("""SELECT l.destination_url
              FROM email_engagement_tokens t
              JOIN email_engagement_links l ON l.link_id=t.link_id
             WHERE t.token_hash=? AND t.email_id=? AND t.kind='click'
               AND l.email_id=?""",
             (_token_hash(match.group(4)), source_email_id, source_email_id)).fetchone()
        if not link:
            raise EngagementError("Source tracking link is not owned by failed email")
        return match.group(1)+match.group(2)+html.escape(link[0], quote=True)+match.group(2)
    markup = click_pattern.sub(restore_link, markup)
    if re.search(r"https://(?:track\.lanjingchemical\.com|tracking\.example\.test)/[oc]/",
                 markup):
        raise EngagementError("Unverified inherited tracking decoration remains")
    return markup


def tracking_artifacts_valid(conn: sqlite3.Connection, row: dict,*,repository=None) -> bool:
    """Only CRM-owned, unrevoked tokens may appear in the tracked HTML."""
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not store.available("email_engagement_manifests"):
        return False
    expected=[(item[0],item[1]) for item in store.tracking_tokens(row.get("id"))]
    if not expected:
        return False
    found = re.findall(
        r"https://(?:track\.lanjingchemical\.com|tracking\.example\.test)"
        r"/(o|c)/([A-Za-z0-9_-]{40,100})",
        str(row.get("body_html") or ""),
    )
    if sum(kind == "o" for kind, _ in found) != 1:
        return False
    actual = [
        (_token_hash(raw), "open" if kind == "o" else "click")
        for kind, raw in found
    ]
    return sorted(actual) == sorted(expected)


_INHERITED_OPEN_IMAGE_RE = re.compile(
    r'<img\b[^>]*\bsrc\s*=\s*(["\'])'
    r'(https://(?:track\.lanjingchemical\.com|tracking\.example\.test)'
    r'/o/[A-Za-z0-9_-]{40,100})\1[^>]*>',
    re.IGNORECASE | re.DOTALL,
)


def clean_verified_inbound_quote_pixels(conn: sqlite3.Connection,
                                        draft: dict, markup: str) -> tuple[str, int]:
    """Strip only open pixels proven to originate in this buyer's inbound HTML.

    A reply's quoted previous message can contain OUR prior open pixel. It is
    not a tracking manifest for the new draft, and retaining it would both
    misattribute future opens and make fresh tracking preparation fail. Never
    strip an unverified pixel or a pixel from a different customer/message.
    """
    incoming_id = str(draft.get("reply_to_inbound_id") or "").strip()
    if not incoming_id or not _INHERITED_OPEN_IMAGE_RE.search(markup):
        return markup, 0
    inbound = conn.execute(
        "SELECT customer_id,body_html FROM email_inbound WHERE id=?",
        (incoming_id,),
    ).fetchone()
    if not inbound or inbound[0] != draft.get("customer_id"):
        return markup, 0
    known_urls = {match.group(2) for match in
                  _INHERITED_OPEN_IMAGE_RE.finditer(str(inbound[1] or ""))}
    if not known_urls:
        return markup, 0
    removed = 0

    def remove_known(match: re.Match) -> str:
        nonlocal removed
        if match.group(2) not in known_urls:
            return match.group(0)
        removed += 1
        return ""

    return _INHERITED_OPEN_IMAGE_RE.sub(remove_known, markup), removed


def clean_verified_outbound_quote_pixels(conn: sqlite3.Connection,
                                         draft: dict, markup: str) -> tuple[str, int]:
    """Drop the direct sent parent's OWN open pixel from a quoted follow-up.

    Keep all human-visible quote bytes and RFC thread fields. A pixel must
    belong to a genuinely sent message for this customer, be in that exact
    parent's HTML, and have a matching per-email open-token ledger. Anything
    unknown remains so render_approved_preview fails closed as before.
    """
    if not _INHERITED_OPEN_IMAGE_RE.search(markup):
        return markup, 0
    parent_id = str(draft.get("in_reply_to") or "").strip()
    if not parent_id:
        return markup, 0
    parent = conn.execute(
        """SELECT id,customer_id,body_html FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
             AND (smtp_message_id=? OR email_mcp_msgid=?)
           ORDER BY sent_at DESC,id DESC LIMIT 1""",
        (draft.get("customer_id"),parent_id,parent_id),
    ).fetchone()
    if not parent:
        return markup, 0
    source_urls = {
        match.group(2): match.group(2).rsplit("/",1)[-1]
        for match in _INHERITED_OPEN_IMAGE_RE.finditer(
            str(parent["body_html"] or ""))
    }
    verified = set()
    for url, raw in source_urls.items():
        owned = conn.execute(
            """SELECT 1 FROM email_engagement_tokens
               WHERE email_id=? AND token_hash=? AND kind='open'""",
            (parent["id"],_token_hash(raw)),
        ).fetchone()
        if owned:
            verified.add(url)
    removed = 0

    def remove_proven(match: re.Match) -> str:
        nonlocal removed
        if match.group(2) not in verified:
            return match.group(0)
        removed += 1
        return ""

    return _INHERITED_OPEN_IMAGE_RE.sub(remove_proven,markup),removed


def clean_verified_cancelled_clone_pixels(conn: sqlite3.Connection,
                                          source_email_id: str,
                                          customer_id: str,
                                          markup: str) -> tuple[str, int]:
    """Remove only a tracked cancelled predecessor's proven open pixel.

    A cancelled scheduled email can be cloned to a NEW pending review ID.
    The clone must never inherit the predecessor's tracking identity, even
    if the owner later edits its authored text before tracking preparation.
    Unknown tracking remains untouched and causes normal preparation to fail.
    """
    if not _INHERITED_OPEN_IMAGE_RE.search(markup):
        return markup, 0
    source = conn.execute(
        """SELECT body_html FROM email_outbox
           WHERE id=? AND customer_id=? AND status='cancelled'""",
        (source_email_id,customer_id),
    ).fetchone()
    if not source:
        return markup, 0
    known = set()
    for match in _INHERITED_OPEN_IMAGE_RE.finditer(str(source["body_html"] or "")):
        url = match.group(2)
        raw = url.rsplit("/",1)[-1]
        if conn.execute(
            """SELECT 1 FROM email_engagement_tokens
               WHERE email_id=? AND token_hash=? AND kind='open'""",
            (source_email_id,_token_hash(raw)),
        ).fetchone():
            known.add(url)
    removed = 0
    def strip(match: re.Match) -> str:
        nonlocal removed
        if match.group(2) not in known:
            return match.group(0)
        removed += 1
        return ""
    return _INHERITED_OPEN_IMAGE_RE.sub(strip,markup),removed


def prepare(conn: sqlite3.Connection, email_id: str, actor: str,
            *, base_url="https://track.lanjingchemical.com") -> dict:
    """Modify a human-reviewable, unsent draft; NEVER grant approval."""
    mode = effective_mode(conn)
    if not active_for_tests_or_consent(conn):
        raise EngagementError("Tracking runtime is disabled or edge unavailable")
    _forbid_test_on_formal_db(conn)
    if not schema_ready(conn):
        raise EngagementError("Engagement schema not deployed")
    row = conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone()
    if not row:
        raise EngagementError("Email not found")
    item = dict(row)
    owner = str(item.get("sales_owner_user_id") or "usr_alex")
    if owner != actor:
        raise EngagementError("Email is not owned by this actor")
    if not tracking_switches(conn, item["customer_id"])["effective_enabled"]:
        raise EngagementError("Tracking disabled by global or customer switch")
    if mode == "owner_test" and not (
            _owner_test_matches(
                email=item.get("to_addr"), customer=item.get("customer_id"),
                contact=item.get("contact_id"), owner=owner)):
        raise EngagementError("Owner test is restricted to the approved self mailbox")
    if item["status"] not in {"draft", "awaiting_approval"} or (
            item.get("approval_status") == "approved"):
        raise EngagementError("Only unapproved, unsent drafts can be prepared")
    if item.get("review_held_at"):
        raise EngagementError("Held drafts must be resumed first")
    if mode == "owner_test" or (mode == "live" and not live_switch_explicit(conn)):
        permission = conn.execute(
            """SELECT allowed,revoked_at_utc,expires_at_utc FROM email_engagement_permissions
                 WHERE contact_id=? AND customer_id=? AND policy_version='opt-in-v1'""",
            (item["contact_id"], item["customer_id"]),
        ).fetchone()
        if (not permission or permission[0] != 1 or permission[1]
                or (permission[2] and permission[2] <= utc_now())):
            raise EngagementError("No recorded valid permission for this contact")
    _valid_primary_external_recipient(conn, item)
    old_manifest = conn.execute(
        """SELECT customer_id,contact_id,sender_user_id,rendered_hash,
                  enabled,revoked_at_utc FROM email_engagement_manifests
             WHERE email_id=?""", (email_id,),
    ).fetchone()
    if old_manifest:
        if (tuple(old_manifest[:3]) !=
                (item["customer_id"], item["contact_id"], owner)
                or old_manifest[4] != 1 or old_manifest[5]):
            raise EngagementError("Existing tracking identity was revoked or changed")
        if (item.get("content_hash") != OUTBOX.compute_content_hash(item)
                or any(item.get(key) for key in
                       ("approved_at", "approved_content_hash", "sent_at",
                        "smtp_message_id", "email_mcp_msgid", "scheduled_at"))):
            raise EngagementError("Only intact unapproved, unsent tracking drafts can be repaired")
        if tracking_artifacts_valid(conn, item):
            if old_manifest[3] == item["content_hash"]:
                raise EngagementError("Already prepared; tracking version is current")
            # The exact same owned open/click tokens survived an owner edit.
            # Rebind the reviewed bytes without issuing or deleting tokens.
            conn.execute(
                """UPDATE email_engagement_manifests SET rendered_hash=?
                     WHERE email_id=? AND rendered_hash=?""",
                (item["content_hash"], email_id, old_manifest[3]),
            )
            import services as AUDIT
            AUDIT.log_change(
                conn, "email_engagement_manifests", email_id, "rendered_hash",
                old_manifest[3], item["content_hash"],
                reason="本人重新准备：原追踪令牌完整，仅更新未批准正文快照",
                actor=actor,
            )
            return {"email_id": email_id, "approval_required": True,
                    "hash": item["content_hash"], "tracking_enabled": True,
                    "reprepared": True, "links": conn.execute(
                        """SELECT count(*) FROM email_engagement_tokens
                           WHERE email_id=? AND kind='click'
                             AND revoked_at_utc IS NULL""",
                        (email_id,),
                    ).fetchone()[0], "pixel": True,
                    "render_version": "engagement-v1"}
        if re.search(
                r"https://(?:track\.lanjingchemical\.com|tracking\.example\.test)/[oc]/",
                str(item.get("body_html") or "")):
            raise EngagementError("Unverified tracking token remains in draft HTML")
        if conn.execute(
                "SELECT 1 FROM email_engagement_observations WHERE email_id=?",
                (email_id,)).fetchone():
            raise EngagementError("Observed tracking cannot be replaced")
    original_html = str(item.get("body_html") or "")
    # A failed tracked email may have been cloned byte-for-byte before this
    # repair was deployed. Check the immutable replacement source and its
    # token ledger; the cloned pixel itself is never a new tracking identity.
    try:
        metadata = json.loads(item.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):
        metadata = {}
    parent_id = metadata.get("replacement_of") if isinstance(metadata,dict) else None
    clone_source_id = (metadata.get("supersedes_email_id")
                       if isinstance(metadata,dict) and
                       metadata.get("restored_personal_cancelled_schedule") is True
                       else None)
    cancelled_clone_pixels_removed = 0
    if isinstance(metadata,dict) and metadata.get("restored_4193_presend_for_review") is True:
        import email_4193_presend_review_recovery as RECOVERY
        try:
            original_html = RECOVERY.clean_inherited_tracking(conn,item,original_html)
        except RECOVERY.RecoveryRefused as exc:
            raise EngagementError(str(exc)) from exc
    if isinstance(clone_source_id,str) and clone_source_id:
        original_html, cancelled_clone_pixels_removed = clean_verified_cancelled_clone_pixels(
            conn,clone_source_id,item["customer_id"],original_html)
    if isinstance(parent_id,str) and parent_id:
        parent = conn.execute("SELECT customer_id FROM email_outbox WHERE id=?",
                              (parent_id,)).fetchone()
        if not parent or parent[0] != item["customer_id"]:
            raise EngagementError("Replacement source does not belong to customer")
        original_html = clean_verified_replacement_html(conn,parent_id,original_html)
    original_html, inherited_quote_pixels_removed = clean_verified_inbound_quote_pixels(
        conn, item, original_html)
    original_html, outbound_quote_pixels_removed = clean_verified_outbound_quote_pixels(
        conn, item, original_html)
    markup, tokens, links = render_approved_preview(
        original_html, str(item.get("body_text") or ""), base_url)
    # Route publication precedes approval. A failed edge handshake leaves the
    # original draft untouched, so a customer never receives a dead short link.
    if mode in {"live", "owner_test"}:
        until = int((dt.datetime.now(dt.timezone.utc)
                     + dt.timedelta(days=180)).timestamp())
        by_id = {link["link_id"]: link["destination_url"] for link in links}
        try:
            EDGE.publish([
                {"token": t["raw"], "kind": t["kind"],
                 "destination": by_id[t["link_id"]] if t["link_id"] else None,
                 "collect_until": until}
                for t in tokens
            ])
        except EDGE.EdgePublishError as exc:
            raise EngagementError(str(exc)) from exc
    item["body_html"] = markup
    digest = OUTBOX.compute_content_hash(item)
    now = utc_now()
    expires = (dt.datetime.now(dt.timezone.utc)+dt.timedelta(days=180)).isoformat()
    conn.execute(
        """UPDATE email_outbox SET body_html=?,content_hash=?,
           approved_content_hash=NULL,approval_status='awaiting_approval',
           updated_at=? WHERE id=?""",
        (markup, digest, now[:19].replace("T", " "), email_id),
    )
    if old_manifest:
        # The prior snapshot lost its pixel during a draft-only edit. Keep
        # the previous token rows as revoked audit evidence and issue new
        # tokens for THIS same unsent, explicitly reviewed email.
        conn.execute(
            """UPDATE email_engagement_tokens SET revoked_at_utc=?
                 WHERE email_id=? AND revoked_at_utc IS NULL""",
            (now, email_id),
        )
        conn.execute(
            """UPDATE email_engagement_manifests
                  SET rendered_hash=?,created_at_utc=?
                WHERE email_id=? AND rendered_hash=?""",
            (digest, now, email_id, old_manifest[3]),
        )
        import services as AUDIT
        AUDIT.log_change(
            conn, "email_engagement_manifests", email_id, "rendered_hash",
            old_manifest[3], digest,
            reason="本人重新准备：旧追踪像素已丢失，旧令牌撤销并发布新令牌；仍须人工审批",
            actor=actor,
        )
    else:
        conn.execute(
            """INSERT INTO email_engagement_manifests
              (email_id,customer_id,contact_id,sender_user_id,rendered_hash,
               policy_version,created_at_utc)
               VALUES (?,?,?,?,?,?,?)""",
            (email_id, item["customer_id"], item["contact_id"], owner, digest,
             "opt-in-v1", now),
        )
    for link in links:
        conn.execute(
            """INSERT INTO email_engagement_links
               (link_id,email_id,destination_url,product_category,grade_hint)
               VALUES (?,?,?,?,?)""",
            (link["link_id"], email_id, link["destination_url"],
             link["product_category"], link["grade_hint"]),
        )
    for token in tokens:
        conn.execute(
            """INSERT INTO email_engagement_tokens
               (token_hash,email_id,kind,link_id,expires_at_utc)
               VALUES (?,?,?,?,?)""",
            (token["hash"], email_id, token["kind"], token["link_id"], expires),
        )
    conn.execute(
        """INSERT INTO email_engagement_rollups(email_id,updated_at_utc)
           VALUES(?,?) ON CONFLICT(email_id) DO UPDATE
           SET updated_at_utc=excluded.updated_at_utc""",
        (email_id, now),
    )
    return {"email_id": email_id, "approval_required": True, "hash": digest,
            "tracking_enabled": True, "links": len(links),
            "pixel": True, "reprepared": bool(old_manifest),
            "inherited_quote_pixels_removed": inherited_quote_pixels_removed,
            "outbound_quote_pixels_removed": outbound_quote_pixels_removed,
            "cancelled_clone_pixels_removed": cancelled_clone_pixels_removed,
            "render_version": "engagement-v1"}


def require_consistent(conn: sqlite3.Connection, row: dict,*,repository=None) -> None:
    """Call at approval and at the final transport boundary when tracking exists."""
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not store.available("email_engagement_manifests"):
        return
    manifest=store.tracking_manifest(row.get("id"))
    if not manifest:
        return
    if manifest[1] != 1 or manifest[2]:
        return  # Revoking tracking never revokes a previously approved email.
    if manifest[0] != OUTBOX.compute_content_hash(row):
        raise EngagementError("Approved tracking HTML changed; fresh review required")
    if store.any_tracking_token(row.get("id")) and not tracking_artifacts_valid(conn, row,repository=store):
        raise EngagementError("Tracking pixel or link tokens missing; prepare again")


def _active_manifest(conn, row,*,repository=None):
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not store.available("email_engagement_manifests"):
        return None
    manifest=store.active_tracking_manifest(row.get("id"))
    if not manifest or manifest[4] != 1 or manifest[5]:
        return None
    if tuple(manifest[i] for i in (1, 2, 3)) != (
            row.get("customer_id"), row.get("contact_id"),
            row.get("sales_owner_user_id")):
        raise EngagementError("Tracking owner/contact binding changed")
    return manifest


def _rebind_schedule_hash(conn, row, old_hash, new_hash, actor,*,repository=None):
    if repository is not None:
        repository.rebind_tracking(row,old_hash,new_hash,actor)
        return
    changed = conn.execute(
        """UPDATE email_engagement_manifests SET rendered_hash=?
           WHERE email_id=? AND rendered_hash=? AND enabled=1
             AND revoked_at_utc IS NULL AND customer_id=? AND contact_id=?
             AND sender_user_id=?""",
        (new_hash, row["id"], old_hash, row["customer_id"],
         row["contact_id"], row["sales_owner_user_id"]),
    ).rowcount
    if changed != 1:
        raise EngagementError("Tracking schedule snapshot changed concurrently")
    import services as AUDIT
    AUDIT.log_change(
        conn, "email_engagement_manifests", row["id"], "rendered_hash",
        old_hash, new_hash,
        reason="仅更新发送时间；追踪 HTML/Token 未变，仍需本人重新审批",
        actor=actor)


def rebind_on_schedule_edit(conn, before, after, actor):
    """Atomically rebind a time-only edit; never approve or send."""
    manifest = _active_manifest(conn, before)
    if not manifest:
        return False
    prior = OUTBOX.canonical_content(before)
    current = OUTBOX.canonical_content(after)
    if prior.pop("send_at_beijing") == current.pop("send_at_beijing"):
        return False
    if prior != current or manifest[0] != OUTBOX.compute_content_hash(before):
        return False
    if after.get("content_hash") != OUTBOX.compute_content_hash(after):
        raise EngagementError("Changed time has an invalid content hash")
    _rebind_schedule_hash(conn, before, manifest[0], after["content_hash"], actor)
    return True


def schedule_only_repairable(conn, row,*,repository=None):
    """Read-only proof for a schedule changed by an older draft editor."""
    manifest = _active_manifest(conn, row,repository=repository)
    if not manifest or row.get("status") not in {"draft", "awaiting_approval"}:
        return False
    if (row.get("approved_at") or row.get("sent_at") or
            row.get("smtp_message_id") or row.get("review_held_at") or
            row.get("approved_content_hash") or
            row.get("content_hash") != OUTBOX.compute_content_hash(row)):
        return False
    if manifest[0] == row["content_hash"]:
        return False
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not store.available("change_log"):
        return False
    previous = dict(row)
    current_time = str(row.get("send_at_beijing") or "")
    for audit in store.schedule_edits(row["id"]):
        if str(audit[1] or "") != current_time:
            break
        current_time = str(audit[0] or "")
        previous["send_at_beijing"] = current_time or None
        if OUTBOX.compute_content_hash(previous) == manifest[0]:
            return True
    return False


def repair_verified_schedule_edit(conn, row, actor,*,repository=None):
    """Repair proved legacy time-only edits on explicit human approval."""
    if not schedule_only_repairable(conn, row,repository=repository):
        return False
    manifest = _active_manifest(conn, row,repository=repository)
    _rebind_schedule_hash(conn, row, manifest[0], row["content_hash"], actor,repository=repository)
    return True


def revoke(conn: sqlite3.Connection, email_id: str) -> None:
    _forbid_test_on_formal_db(conn)
    if not schema_ready(conn):
        raise EngagementError("Engagement schema unavailable")
    existing = conn.execute(
        "SELECT body_html FROM email_outbox WHERE id=?", (email_id,),
    ).fetchone()
    if not existing:
        raise EngagementError("Email not found")
    if effective_mode(conn) in {"live", "owner_test"}:
        tokens = re.findall(
            r"https://track\.lanjingchemical\.com/(?:o|c)/([A-Za-z0-9_-]{30,100})",
            existing[0] or "",
        )
        try:
            if tokens:
                EDGE.revoke(list(dict.fromkeys(tokens)))
        except EDGE.EdgePublishError as exc:
            raise EngagementError(str(exc)) from exc
    now = utc_now()
    conn.execute("UPDATE email_engagement_manifests SET enabled=0,"
                 "revoked_at_utc=? WHERE email_id=?", (now, email_id))
    conn.execute("UPDATE email_engagement_tokens SET revoked_at_utc=? "
                 "WHERE email_id=?", (now, email_id))


def revoke_for_bounce(conn: sqlite3.Connection, email_id: str) -> bool:
    """Best-effort revoke of tracking tokens when an email permanently bounces.

    Always revokes local CRM manifest/tokens even if the edge worker is
    temporarily unreachable, and never interrupts bounce ingestion.
    """
    if not email_id or not schema_ready(conn):
        return False
    try:
        revoke(conn, email_id)
        return True
    except Exception:
        try:
            now = utc_now()
            conn.execute(
                "UPDATE email_engagement_manifests SET enabled=0, revoked_at_utc=? "
                "WHERE email_id=? AND revoked_at_utc IS NULL",
                (now, email_id),
            )
            conn.execute(
                "UPDATE email_engagement_tokens SET revoked_at_utc=? "
                "WHERE email_id=? AND revoked_at_utc IS NULL",
                (now, email_id),
            )
            return True
        except Exception:
            return False


def observe(conn: sqlite3.Connection, *, event_id: str, token: str | None = None,
            token_hash: str | None = None, kind: str, observed_at_utc: str, method="GET",
            bot_suspected=False) -> dict:
    """Authenticated ingestion resolves a token or its SHA256 hash within CRM.

    The hash-only path is for durable Cloudflare replay after Mac outages.
    Neither path accepts caller-supplied customer, contact or grade facts.
    """
    if not schema_ready(conn):
        raise EngagementError("Schema not ready")
    _forbid_test_on_formal_db(conn)
    if kind not in {"open", "click"} or bool(token) == bool(token_hash):
        raise EngagementError("Invalid event token")
    if token and not re.fullmatch(r"[A-Za-z0-9_-]{30,100}", token):
        raise EngagementError("Invalid event token")
    if token_hash and not re.fullmatch(r"[a-f0-9]{64}", token_hash):
        raise EngagementError("Invalid event token hash")
    resolved_hash = token_hash or _token_hash(token)
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", event_id):
        raise EngagementError("Invalid event identifier")
    try:
        stamp = dt.datetime.fromisoformat(observed_at_utc.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError()
        stamp = stamp.astimezone(dt.timezone.utc)
    except ValueError as exc:
        raise EngagementError("Invalid timestamp") from exc
    max_age_days = 45 if token_hash else 7
    age_seconds = (dt.datetime.now(dt.timezone.utc)-stamp).total_seconds()
    if age_seconds < -300 or age_seconds > max_age_days*86400:
        raise EngagementError("Event outside allowed time window")
    link = conn.execute(
        """SELECT t.email_id,t.link_id,m.customer_id,m.contact_id,e.sent_at,
                  e.status,t.expires_at_utc,t.revoked_at_utc,m.enabled,
                  e.smtp_message_id,e.to_addr,e.sales_owner_user_id
             FROM email_engagement_tokens t
             JOIN email_engagement_manifests m ON m.email_id=t.email_id
             JOIN email_outbox e ON e.id=m.email_id
            WHERE t.token_hash=? AND t.kind=?""", (resolved_hash, kind),
    ).fetchone()
    if not link or link[7] or link[8] != 1:
        raise EngagementError("Unknown or revoked token")
    try:
        ds_row = conn.execute(
            "SELECT delivery_status FROM email_outbox WHERE id=?", (link[0],)
        ).fetchone()
        if ds_row and str(ds_row[0] or "").strip().lower() == "bounced":
            raise EngagementError("Bounced email cannot record recipient engagement")
    except EngagementError:
        raise
    except Exception:
        pass
    if not tracking_switches(conn, link[2])["effective_enabled"]:
        raise EngagementError("Tracking disabled by global or customer switch")
    if effective_mode(conn) == "owner_test" and not (
            _owner_test_matches(email=link[10], customer=link[2],
                                contact=link[3], owner=link[11])):
        raise EngagementError("Owner test observation outside approved mailbox")
    if (stamp.isoformat() > str(link[6]) or link[5] != "sent"
            or not link[4] or not link[9]):
        raise EngagementError("No accepted sent email associated with token")
    # CRM stores the actual sent time as a Beijing-local naive timestamp in
    # older records; newer senders may already use timezone-qualified UTC.
    try:
        sent=dt.datetime.fromisoformat(str(link[4]).replace("Z","+00:00"))
        if sent.tzinfo is None:
            sent=sent.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        if stamp < sent.astimezone(dt.timezone.utc)-dt.timedelta(minutes=5):
            raise EngagementError("Observation predates accepted SMTP send")
    except ValueError as exc:
        raise EngagementError("Invalid recorded SMTP acceptance time") from exc
    if kind == "click" and not link[1]:
        raise EngagementError("Click has no destination")
    now = utc_now()
    dedup = hashlib.sha256((event_id+":"+resolved_hash).encode()).hexdigest()
    try:
        conn.execute(
            """INSERT INTO email_engagement_observations
               (event_id,email_id,customer_id,contact_id,kind,link_id,
                observed_at_utc,bot_suspected,dedup_key,created_at_utc)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (event_id, link[0], link[2], link[3], kind, link[1],
             stamp.isoformat(), int(bool(bot_suspected or method=="HEAD")),
             dedup, now),
        )
    except sqlite3.IntegrityError:
        return {"accepted": True, "duplicate": True}
    conn.execute(
        """UPDATE email_engagement_rollups SET
           first_open_utc=(SELECT min(observed_at_utc) FROM email_engagement_observations
             WHERE email_id=? AND kind='open'),
           last_open_utc=(SELECT max(observed_at_utc) FROM email_engagement_observations
             WHERE email_id=? AND kind='open'),
           open_requests=(SELECT count(*) FROM email_engagement_observations
             WHERE email_id=? AND kind='open'),
           unique_open_windows=(SELECT count(DISTINCT substr(observed_at_utc,1,16))
             FROM email_engagement_observations
             WHERE email_id=? AND kind='open' AND bot_suspected=0),
           click_requests=(SELECT count(*) FROM email_engagement_observations
             WHERE email_id=? AND kind='click'),
           qualified_clicks=(SELECT count(*) FROM email_engagement_observations
             WHERE email_id=? AND kind='click' AND bot_suspected=0),
           unique_clicked_links=(SELECT count(DISTINCT link_id)
             FROM email_engagement_observations
             WHERE email_id=? AND kind='click' AND bot_suspected=0),
           last_click_utc=(SELECT max(observed_at_utc) FROM email_engagement_observations
             WHERE email_id=? AND kind='click'),updated_at_utc=?
         WHERE email_id=?""",
        (link[0],)*8+(now,link[0]),
    )
    return {"accepted": True, "duplicate": False, "confidence": "low"}


def customer_signals(conn: sqlite3.Connection, customer_id: str,
                     *, actor: str | None = None, limit: int = 30, repository=None) -> list[dict]:
    if repository is not None:
        if repository.conn is not conn:raise ValueError("Engagement connection mismatch")
        return repository.engagement_signals(customer_id,actor,max(1,min(int(limit),100)))
    if not schema_ready(conn):
        return []
    # All personally attributable signals remain visible to their email owner.
    scope = " AND m.sender_user_id=?" if actor else ""
    params: list = [customer_id]
    if actor:
        params.append(actor)
    params.append(max(1, min(int(limit), 100)))
    return [dict(row) for row in conn.execute(
        """SELECT o.event_id,o.email_id,o.contact_id,o.kind,o.observed_at_utc,
                  o.bot_suspected,o.confidence,l.product_category,l.grade_hint,
                  l.destination_url
             FROM email_engagement_observations o
             JOIN email_engagement_manifests m ON m.email_id=o.email_id
             LEFT JOIN email_engagement_links l ON l.link_id=o.link_id
            WHERE o.customer_id=?"""+scope+
        """ ORDER BY o.observed_at_utc DESC,o.event_id DESC LIMIT ?""",
        params,
    )]


def ai_context(conn: sqlite3.Connection, customer_id: str,
               *, actor: str | None = None, limit: int = 5, repository=None) -> dict:
    signals = customer_signals(conn, customer_id, actor=actor, limit=100,repository=repository)
    qualified = [s for s in signals if s["kind"] == "click"
                 and not s["bot_suspected"] and s.get("product_category")]
    return {"is_buyer_statement": False, "buyer_product_interest_confirmed": False,
            "open_signal_count": sum(s["kind"] == "open" for s in signals),
            "link_interest": [
                {"category": s["product_category"], "grade": s["grade_hint"],
                 "confidence": "low", "source": "technical_link_request"}
                for s in qualified[:limit]],
            "buyer_replied": None}
