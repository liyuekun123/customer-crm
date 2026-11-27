"""Validate a complete IMAP UID batch before any business write or cursor move."""
import company_runtime_scope as SCOPE
import email_mcp_client as EMC


def checked_records(scan, *, after_uid, expected_validity):
    strict = SCOPE.active_company() == "LANJING"
    validity = str(scan.get("uidvalidity") or "")
    if strict and (not validity or not str(expected_validity or "")):
        raise EMC.EmailMCPError("IMAP 批次缺少 UIDVALIDITY，游标保持不变")
    if validity and expected_validity and validity != str(expected_validity):
        raise EMC.EmailMCPError("IMAP 邮箱世代在扫描期间再次变化，游标保持不变")
    if scan.get("partial") or scan.get("parser_error") or scan.get("ok") is False:
        raise EMC.EmailMCPError("IMAP 返回不完整批次，游标保持不变")
    records = scan.get("records") or []
    if not isinstance(records, list):
        raise EMC.EmailMCPError("IMAP 批次结构无效，游标保持不变")
    seen = set()
    for item in records:
        raw = str(item.get("uid") or "") if isinstance(item, dict) else ""
        if not raw.isdigit() or int(raw) <= int(after_uid) or int(raw) in seen:
            raise EMC.EmailMCPError("IMAP 批次包含无效、重复或倒退 UID，游标保持不变")
        seen.add(int(raw))
    # Servers/adapters may return newest first. An earlier failing UID must be
    # handled before a later UID can be committed, otherwise it is lost forever.
    return sorted(records, key=lambda item: int(item["uid"]))
