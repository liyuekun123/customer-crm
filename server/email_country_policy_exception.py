"""Explicit, per-email human exception to Lanjing's *commercial* country list.

This is not a contact opt-out or an export-controls clearance. It NEVER
changes customer exclusion state, recipient restrictions, or email approval.
"""
from __future__ import annotations

import sqlite3

from db import now_str
from lanjing_country_only_policy import (
    EXCLUDED_COUNTRY_REASON, country_blocked,
)

VERSION = "email-country-commercial-exception-v1"


def eligibility(customer: dict | None) -> bool:
    """Only country-list-only exclusions; explicit other stops stay blocked."""
    if not customer or not country_blocked(customer.get("country")):
        return False
    if customer.get("merged_into") or customer.get("status") in {
        "暂停", "不再开发", "无效联系人",
    }:
        return False
    return not customer.get("excluded") or (
        customer.get("exclude_reason") == EXCLUDED_COUNTRY_REASON
    )


def valid(conn, row: dict, customer: dict | None = None) -> bool:
    if customer is None:
        raw = conn.execute(
            "SELECT * FROM customers WHERE id=?", (row.get("customer_id"),)
        ).fetchone()
        customer = dict(raw) if raw else None
    if not eligibility(customer):
        return False
    try:
        existing = conn.execute(
            """SELECT 1 FROM email_country_policy_exceptions
               WHERE email_id=? AND customer_id=? AND country=?
                 AND content_hash=? AND policy_version=? LIMIT 1""",
            (row.get("id"),row.get("customer_id"),customer["country"],
             row.get("content_hash"),VERSION),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise
    return existing is not None


def record(conn, row: dict, customer: dict, *, actor: str) -> None:
    if not eligibility(customer):
        raise ValueError("该客户不能通过国家销售偏好确认例外；其他禁联限制仍需处理")
    if not row.get("id") or not row.get("content_hash"):
        raise ValueError("缺少具体待审批邮件和版本哈希")
    if not str(actor or "").strip():
        raise ValueError("缺少人工确认身份")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS email_country_policy_exceptions(
             email_id TEXT PRIMARY KEY,
             customer_id TEXT NOT NULL,
             country TEXT NOT NULL,
             content_hash TEXT NOT NULL,
             policy_version TEXT NOT NULL,
             approved_by TEXT NOT NULL,
             confirmed_at TEXT NOT NULL
           )"""
    )
    conn.execute(
        """INSERT INTO email_country_policy_exceptions(
             email_id,customer_id,country,content_hash,policy_version,
             approved_by,confirmed_at)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(email_id) DO UPDATE SET
             customer_id=excluded.customer_id,
             country=excluded.country,
             content_hash=excluded.content_hash,
             policy_version=excluded.policy_version,
             approved_by=excluded.approved_by,
             confirmed_at=excluded.confirmed_at""",
        (row["id"],row["customer_id"],customer["country"],
         row["content_hash"],VERSION,actor,now_str()),
    )
