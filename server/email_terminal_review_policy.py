"""Read-only historical classification for terminal 4193 engineering tests.

A pre-SMTP refusal never sent anything, but its immutable audit row must
remain accessible.  Archive only independently scoped TEST entries, never
a customer's unsent production email or delivery-unknown outcome.
"""
from __future__ import annotations

# Use inside email_outbox e JOIN customers c with an employee ownership
# predicate. Literal SQL is fixed, not built from a user query.
TERMINAL_TEST_SQL = """(
    e.status='failed'
    AND e.delivery_status='blocked_before_smtp'
    AND e.smtp_status='preflight_refused'
    AND e.sent_at IS NULL AND e.smtp_message_id IS NULL
    AND lower(trim(c.name))='test'
    AND e.subject LIKE 'CRM 4193 End-to-End Test%'
)"""

HISTORY_LIMIT = 20


def history(conn,owner_where:str,owner_args:tuple,*,limit:int=HISTORY_LIMIT):
    """Return recent scoped audit and total, without loading old rows as tasks."""
    total=conn.execute(
        """SELECT COUNT(*) FROM email_outbox e
           JOIN customers c ON c.id=e.customer_id
           WHERE """+owner_where+" AND "+TERMINAL_TEST_SQL,
        tuple(owner_args),
    ).fetchone()[0]
    rows=[dict(x) for x in conn.execute(
        """SELECT e.id,e.customer_id,e.subject,e.to_addr,e.send_at_beijing,
                  e.updated_at,e.error,e.delivery_status,e.smtp_status,
                  c.name AS customer_name
           FROM email_outbox e
           JOIN customers c ON c.id=e.customer_id
           WHERE """+owner_where+" AND "+TERMINAL_TEST_SQL+"""
           ORDER BY e.updated_at DESC,e.id DESC LIMIT ?""",
        (*owner_args,max(0,min(int(limit),HISTORY_LIMIT))),
    )]
    return {"total":total,"items":rows}
