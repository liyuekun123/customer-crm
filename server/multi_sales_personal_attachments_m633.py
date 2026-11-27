"""Original CRM attachment picker, but with employee-private staging.

Upload never sends; draft assignment rechecks ownership of every file path.
The sole output is a real local path scoped to the signed employee, NOT a
user-controlled absolute path, customer attachment, or a shared storage key.
"""
from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path

from fastapi import HTTPException,Request
from fastapi.responses import FileResponse

import email_upload_service as EU


ROOT=Path(__file__).resolve().parents[1]/"server/data/lanjing_email_uploads/employees"


def _employee_dir(uid:str) -> Path:
    # CRM ID is obtained from the signed session, not caller-supplied data.
    if not uid or len(uid)>90 or any(ch not in
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in uid):
        raise HTTPException(403,"无效的登录员工身份")
    return ROOT/uid


def authorize_attachment(uid:str,raw:str) -> Path:
    """Path is accepted only under the owner's physically private root.

    resolve() rejects symbolic link traversal; exact size, extension and magic
    are rechecked at draft save so an uploaded file can't be replaced by a
    symlink or a different binary before it becomes an email attachment.
    """
    raw=str(raw or "")
    if not raw or len(raw)>1024:raise HTTPException(422,"附件路径不合法")
    original=Path(raw)
    if not original.is_absolute() or original.is_symlink():
        raise HTTPException(403,"附件必须来自本人当前 CRM 上传")
    safe_root=_employee_dir(uid).resolve()
    item=original.resolve()
    if not item.is_relative_to(safe_root) or len(item.relative_to(safe_root).parts)!=2:
        # Before personal 4193 routing was fixed, the legacy Alex upload
        # endpoint staged files in the company-wide root. Never silently
        # adopt them: no owner identity was recorded with those uploads.
        # Give the operator a precise, recoverable action instead of a
        # misleading cross-employee/local-file permission error.
        legacy_root=EU.UPLOAD_DIR.resolve()
        if (item.is_relative_to(legacy_root) and
                len(item.relative_to(legacy_root).parts)==2):
            raise HTTPException(409,
                f"附件「{item.name}」仍是旧版上传记录，请在编辑窗口移除后重新添加")
        raise HTTPException(403,"不能引用其他员工或任意本机文件")
    try:
        if not item.is_file() or item.stat().st_size not in range(1,EU.MAX_FILE_BYTES+1):
            raise HTTPException(422,"附件不存在或大小不符合要求")
        EU.validate_name(item.name)
        with item.open('rb') as source:head=source.read(16)
        EU.validate_contents(item.name,head)
    except OSError as exc:
        raise HTTPException(422,"附件无法读取") from exc
    return item


async def upload(request:Request,uid:str):
    if (request.headers.get("content-type","").split(";",1)[0].strip()!=
            "application/octet-stream"):
        raise HTTPException(415,"请使用原版附件选择器上传二进制文件")
    name=EU.validate_name(request.headers.get("X-Filename", ""))
    length=request.headers.get("content-length")
    if length:
        try:size=int(length)
        except ValueError as exc:raise HTTPException(400,"附件大小无效") from exc
        if size>EU.MAX_FILE_BYTES:raise HTTPException(413,"附件不得超过 20MB")
    folder=_employee_dir(uid)
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    sub=folder/uuid.uuid4().hex
    sub.mkdir(mode=0o700)
    destination=sub/name
    fd,temporary=tempfile.mkstemp(prefix=".private-",dir=sub)
    n=0;head=b""
    try:
        with os.fdopen(fd,'wb') as out:
            os.chmod(temporary,0o600)
            async for part in request.stream():
                if not part:continue
                n+=len(part)
                if n>EU.MAX_FILE_BYTES:raise HTTPException(413,"附件不得超过 20MB")
                if len(head)<16:head+=part[:16-len(head)]
                out.write(part)
        if not n:raise HTTPException(400,"不能上传空文件")
        EU.validate_contents(name,head)
        os.replace(temporary,destination)
        os.chmod(destination,0o600)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)
        if not destination.is_file():
            try:sub.rmdir()
            except OSError:pass
    return {"ok":True,"path":str(destination.resolve()),"name":name,
            "size_bytes":n,"email_sent":False,"employee_private":True}


def preview(uid:str,raw:str):
    """Inline-view *safe media only*; preserve the exact staged file bytes.

    Office documents, text, CSV and ZIP remain downloads. Never render
    arbitrary text/HTML inline on the authenticated CRM origin.
    """
    item=authorize_attachment(uid,raw)
    types={".pdf":"application/pdf",".png":"image/png",
           ".jpg":"image/jpeg",".jpeg":"image/jpeg"}
    media=types.get(item.suffix.lower())
    headers={"Cache-Control":"private,no-store",
             "X-Content-Type-Options":"nosniff",
             "Content-Security-Policy":"sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"}
    return FileResponse(item,media_type=media or "application/octet-stream",
        filename=item.name,content_disposition_type="inline" if media else "attachment",
        headers=headers)
