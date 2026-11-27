"""Browser-originated attachments for the independent Lanjing CRM mailbox.

Files are staged in a company-scoped directory accessible to the local email
transport. Uploading never attaches them to a draft, approves, or sends mail.
"""
from __future__ import annotations

import os
import re
import tempfile
import uuid
from pathlib import Path
from urllib.parse import unquote

from fastapi import HTTPException, Request

from company_runtime_scope import LANJING_DB, active_company, selected_db


UPLOAD_DIR = LANJING_DB.parent / "lanjing_email_uploads"
MAX_FILE_BYTES = 20 * 1024 * 1024
ALLOWED_SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".jpg", ".jpeg", ".png", ".txt", ".csv", ".zip",
})
MAX_NAME_LENGTH = 140


def validate_name(encoded_name: str) -> str:
    name = unquote(str(encoded_name or "").strip(), encoding="utf-8", errors="strict").strip()
    if (not name or len(name) > MAX_NAME_LENGTH
            or name in {".", ".."} or any(c in name for c in "/\\")
            or re.search(r"[\x00-\x1f\x7f]", name)):
        raise HTTPException(400, "附件文件名不合法，请重新选择文件")
    if Path(name).suffix.lower() not in ALLOWED_SUFFIXES:
        raise HTTPException(400, "不支持此文件类型；请上传 PDF、Office、图片、文本或 ZIP")
    return name


def validate_contents(name: str, beginning: bytes) -> None:
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf" and not beginning.startswith(b"%PDF-"):
        raise HTTPException(400, "PDF 文件内容与扩展名不一致")
    if suffix == ".png" and not beginning.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(400, "PNG 文件内容与扩展名不一致")
    if suffix in {".jpg", ".jpeg"} and not beginning.startswith(b"\xff\xd8\xff"):
        raise HTTPException(400, "JPEG 文件内容与扩展名不一致")
    if suffix in {".docx", ".xlsx", ".pptx", ".zip"} and not beginning.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        raise HTTPException(400, "压缩包/Office 文件内容与扩展名不一致")
    if suffix in {".doc", ".xls", ".ppt"} and not beginning.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise HTTPException(400, "旧版 Office 文件内容与扩展名不一致")


async def receive_attachment(request: Request, encoded_name: str) -> dict:
    if active_company() != "LANJING" or selected_db() != LANJING_DB:
        raise HTTPException(403, "仅允许上传到澜晶独立 CRM 邮件附件库")
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
        raise HTTPException(415, "附件上传必须使用原始二进制文件流")
    name = validate_name(encoded_name)
    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > MAX_FILE_BYTES:
                raise HTTPException(413, "单个附件不得超过 20 MB")
        except ValueError:
            raise HTTPException(400, "附件大小信息错误")
    UPLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".upload-", dir=UPLOAD_DIR)
    # Keep the real filename for the SMTP MIME attachment. Isolate uploads
    # by a random directory instead of adding a random prefix to the name.
    destination_dir = UPLOAD_DIR / uuid.uuid4().hex
    destination = destination_dir / name
    total = 0
    head = b""
    try:
        with os.fdopen(fd, "wb") as dest:
            os.chmod(temporary_name, 0o600)
            async for part in request.stream():
                if not part:
                    continue
                total += len(part)
                if total > MAX_FILE_BYTES:
                    raise HTTPException(413, "单个附件不得超过 20 MB")
                if len(head) < 16:
                    head += part[:16 - len(head)]
                dest.write(part)
        if total == 0:
            raise HTTPException(400, "不能上传空文件")
        validate_contents(name, head)
        destination_dir.mkdir(mode=0o700)
        os.replace(temporary_name, destination)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
    return {"ok": True, "path": str(destination), "name": name,
            "size_bytes": total}
