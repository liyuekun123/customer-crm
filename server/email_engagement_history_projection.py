"""Optional sent-history tracking fields for legacy and personal CRM views.

Older isolated database fixtures may not have the engagement schema yet.
Only read per-email rollups if the matching employee owns the manifest.
"""


def sql_parts(conn):
    ready = all(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone() for name in (
        "email_engagement_manifests", "email_engagement_rollups"))
    if not ready:
        return ("""
            NULL AS tracking_enabled,
            0 AS open_requests,0 AS unique_open_windows,
            NULL AS first_open_utc,NULL AS last_open_utc,
            0 AS click_requests,0 AS qualified_clicks,
            NULL AS last_click_utc""", "")
    return ("""
        m.enabled AS tracking_enabled,
        COALESCE(r.open_requests,0) AS open_requests,
        COALESCE(r.unique_open_windows,0) AS unique_open_windows,
        r.first_open_utc,r.last_open_utc,
        COALESCE(r.click_requests,0) AS click_requests,
        COALESCE(r.qualified_clicks,0) AS qualified_clicks,
        r.last_click_utc""",
        """ LEFT JOIN email_engagement_manifests m
                  ON m.email_id=e.id AND m.sender_user_id=e.sales_owner_user_id
            LEFT JOIN email_engagement_rollups r
                  ON r.email_id=m.email_id""")
