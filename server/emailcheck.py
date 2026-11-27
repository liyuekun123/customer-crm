"""UP-05 · 邮箱核验：语法 / 域名 / MX / 公共域判定。

只做「技术可达性」核验，不做 SMTP 探活（容易被判为垃圾邮件行为）。
MX 查询用系统 dig / nslookup，避免引入 dnspython 依赖。
"""
import re
import shutil
import subprocess
from typing import Optional

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})$")

# 免费/公共邮箱域：可以发，但不能作为客户身份归并键
PUBLIC_MAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.jp", "yahoo.co.in",
    "hotmail.com", "outlook.com", "live.com", "msn.com", "aol.com",
    "naver.com", "daum.net", "hanmail.net", "nate.com", "kakao.com",
    "qq.com", "163.com", "126.com", "sina.com", "sohu.com", "foxmail.com",
    "mail.ru", "yandex.ru", "yandex.com", "rambler.ru",
    "rediffmail.com", "ymail.com", "icloud.com", "me.com", "gmx.net",
    "web.de", "libero.it", "virgilio.it", "tiscali.it", "alice.it",
    "seznam.cz", "wp.pl", "o2.pl", "interia.pl", "protonmail.com",
}

PLACEHOLDER_DOMAINS = {
    "none", "null", "n a", "na", "n", "-", "www", "无", "website",
    "http", "https", "unknown", "n/a", "nil", "tbd",
    # RFC/IANA reserved example domains are valid DNS names but never real customer mailboxes.
    "example.com", "example.net", "example.org",
}


def split_addr(email: Optional[str]):
    """返回 (local, domain)。非法返回 (None, None)。"""
    if not email:
        return None, None
    e = str(email).strip().strip("<>").lower()
    m = EMAIL_RE.match(e)
    if not m:
        return None, None
    return e.split("@")[0], m.group(1)


def is_public_domain(domain: Optional[str]) -> bool:
    return bool(domain) and domain.lower() in PUBLIC_MAIL


def is_placeholder_domain(domain: Optional[str]) -> bool:
    return bool(domain) and domain.lower() in PLACEHOLDER_DOMAINS


def mx_records(domain: Optional[str], timeout: int = 6):
    """返回 (状态, 记录列表)。状态：ok / none / error。"""
    if not domain:
        return "none", []
    tool = shutil.which("dig") or shutil.which("nslookup")
    if not tool:
        return "error", ["系统无 dig / nslookup，无法查询 MX"]
    try:
        if tool.endswith("dig"):
            # +short cannot distinguish NXDOMAIN from a resolver timeout,
            # SERVFAIL, REFUSED or a CNAME-only answer. An empty stdout must
            # NOT permanently suppress a potentially valid company mailbox.
            result = subprocess.run(
                [tool, "+time=2", "+tries=1", "+noall", "+answer",
                 "+comments", domain, "MX"],
                capture_output=True, text=True, timeout=timeout)
            output = result.stdout or ""
            if result.returncode or "status:" not in output:
                return "error", ["MX DNS query failed or had no response header"]
            status_match = re.search(r"\bstatus:\s*([A-Z]+)\b", output)
            status = status_match.group(1) if status_match else ""
            if status not in ("NOERROR", "NXDOMAIN"):
                return "error", ["MX DNS server response: " + (status or "unknown")]
            records = []
            for line in output.splitlines():
                if line.lstrip().startswith(";"):
                    continue
                match = re.search(r"\sIN\s+MX\s+(\d+)\s+(\S+)\s*$", line, re.I)
                if match:
                    target = match.group(2).strip().rstrip(".").lower()
                    # RFC 7505 null MX ("0 .") explicitly rejects incoming
                    # mail; it must never be interpreted as a usable mailbox.
                    if target:
                        records.append(target)
                    else:
                        return "none", ["explicit_null_mx"]
            if records:
                return "ok", records[:5]
            return "none", []
        result = subprocess.run(
            [tool, "-type=MX", domain],
            capture_output=True, text=True, timeout=timeout)
        text = (result.stdout or "")+"\n"+(result.stderr or "")
        if result.returncode and not re.search(r"NXDOMAIN|non-existent domain",text,re.I):
            return "error", ["MX DNS resolver failed"]
        if re.search(r"servfail|timed out|refused|no response",text,re.I):
            return "error", ["MX DNS resolver unavailable"]
        recs = []
        for line in text.splitlines():
            match = re.search(r"mail exchanger\s*=\s*(.+)$",line,re.I)
            if match:
                target = match.group(1).strip().rstrip(".").lower()
                if target:
                    recs.append(target)
                else:
                    return "none", ["explicit_null_mx"]
        return ("ok" if recs else "none"), recs
    except Exception as exc:
        return "error", [type(exc).__name__]


def check(email: Optional[str], check_mx: bool = True) -> dict:
    """完整核验一个地址。"""
    local, domain = split_addr(email)
    out = {
        "email": email, "local": local, "domain": domain,
        "syntax_ok": bool(local),
        "is_public": is_public_domain(domain),
        "is_placeholder": is_placeholder_domain(domain),
        "mx_status": None, "mx_records": [],
        "result": None, "note": None,
    }
    if not local:
        out["result"] = "语法非法"
        out["note"] = "地址格式不合法"
        return out
    if out["is_placeholder"]:
        out["result"] = "语法非法"
        out["note"] = "域名是占位符，不是真实邮箱"
        return out
    if check_mx:
        st, recs = mx_records(domain)
        out["mx_status"], out["mx_records"] = st, recs[:5]
        if st == "none":
            out["result"] = "无MX"
            out["note"] = f"{domain} 没有 MX 记录，邮件不可达"
            return out
        if st == "error":
            out["result"] = "待核验"
            out["note"] = f"MX 查询失败：{recs[:1]}"
            return out
    else:
        # 没查 MX 就只能是「语法没问题」，绝不能记成「通过」——
        # SOP §7 要求对外发送前必须核验 MX，标「通过」会让人误以为已经查过。
        out["result"] = "待核验"
        out["note"] = "仅校验了格式，未查 MX（SOP 要求发送前补验）"
        return out
    out["result"] = "通过"
    out["note"] = ("公共邮箱域，可发送但不可用于客户身份归并"
                   if out["is_public"] else "MX 可达")
    return out
