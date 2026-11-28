"""Private PG rehearsal: archive expired approval tickets, retain replay keys.

No production scheduler or retention authorization. Signed fingerprints are
never deleted here, so even a backward clock jump cannot resurrect a replay.
"""
from postgres_p3_approval_schema import require_private_admin,digest
import postgres_p3_approval_replay as V3

VERSION=4
NAME="expired-approval-ticket-archive"
DDL="""CREATE TABLE approval_ticket_archive(
 token_hash text PRIMARY KEY CHECK(token_hash ~ '^[a-f0-9]{64}$'),
 actor text NOT NULL,email_id text NOT NULL,expected_digest text NOT NULL,
 expires_at timestamptz NOT NULL,bound_xid bigint,consumed_at timestamptz,
 rebound_digest text,archived_at timestamptz NOT NULL DEFAULT clock_timestamp())"""


def parent(c):
    require_private_admin(c)
    row=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=3").fetchone()
    if not row or V3.source_digest()!=V3.PIN or tuple(row)!=(V3.NAME,V3.PIN,V3.catalog(c)):
        raise RuntimeError("Existing replay schema required")


def catalog(c):
    for role in ("p3_approval_writer","p3_approval_authorizer","p3_evidence_reader","p3_approval_guard"):
        for privilege in ("SELECT","INSERT","UPDATE","DELETE","TRUNCATE"):
            if c.execute("SELECT has_table_privilege(%s,'p3_evidence.approval_ticket_archive',%s)",(role,privilege)).fetchone()[0]:
                raise RuntimeError("Approval archive privilege drift")
        if c.execute("SELECT has_any_column_privilege(%s,'p3_evidence.approval_ticket_archive','SELECT,INSERT,UPDATE,REFERENCES')",(role,)).fetchone()[0]:
            raise RuntimeError("Approval archive column privilege drift")
    cols=c.execute("""SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attacl::text,
        pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE a.attrelid='p3_evidence.approval_ticket_archive'::regclass
        AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""").fetchall()
    constraints=c.execute("""SELECT conname,pg_get_constraintdef(oid),convalidated FROM pg_constraint
        WHERE conrelid='p3_evidence.approval_ticket_archive'::regclass ORDER BY conname""").fetchall()
    acl=c.execute("""SELECT relacl::text,pg_get_userbyid(relowner) FROM pg_class
        WHERE oid='p3_evidence.approval_ticket_archive'::regclass""").fetchall()
    return digest([[tuple(r) for r in rows] for rows in (cols,constraints,acl)])


def check(c):
    parent(c)
    row=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=4").fetchone()
    if not row or tuple(row)!=(NAME,digest([VERSION,NAME,DDL]),catalog(c)):
        raise RuntimeError("Approval archive schema drift")


def install(c):
    parent(c)
    if c.execute("SELECT 1 FROM approval_schema_versions WHERE version=4").fetchone():
        check(c)
        return False
    if c.execute("SELECT to_regclass('p3_evidence.approval_ticket_archive') IS NOT NULL").fetchone()[0]:
        raise RuntimeError("Unversioned approval archive")
    c.execute(DDL)
    c.execute("INSERT INTO approval_schema_versions(version,name,source_sha256,catalog_sha256) VALUES(%s,%s,%s,%s)",
              (VERSION,NAME,digest([VERSION,NAME,DDL]),catalog(c)))
    check(c)
    return True


def archive_expired(c, *, limit=500):
    """One bounded atomic batch, using database time, not caller timestamps.

    Seven-day rehearsal buffer; preserve actor/digest/consumption metadata,
    never archive a live ticket, never touch drafts or signed fingerprints.
    Caller owns commit; no retries or external side effects.
    """
    if type(limit) is not int or not 1<=limit<=1000:
        raise ValueError("Invalid archive batch limit")
    check(c)
    # Same ordering as bind/apply: acquire evidence fence before ticket locks.
    c.execute("SELECT lock_approval_evidence()")
    return c.execute("""WITH victims AS (
        SELECT token FROM approval_request_authorizations
        WHERE expires_at < statement_timestamp()-interval '7 days'
          AND (consumed_at IS NULL OR consumed_at < statement_timestamp()-interval '7 days')
        ORDER BY expires_at,token LIMIT %s FOR UPDATE SKIP LOCKED
    ), moved AS (
        DELETE FROM approval_request_authorizations a USING victims v
        WHERE a.token=v.token
        RETURNING a.*
    ), archived AS (
        INSERT INTO approval_ticket_archive
          (token_hash,actor,email_id,expected_digest,expires_at,bound_xid,consumed_at,rebound_digest)
        SELECT encode(sha256(convert_to(token::text,'UTF8')),'hex'),
          actor,email_id,expected_digest,expires_at,bound_xid,consumed_at,rebound_digest
        FROM moved RETURNING 1
    ) SELECT count(*) FROM archived""",(limit,)).fetchone()[0]
