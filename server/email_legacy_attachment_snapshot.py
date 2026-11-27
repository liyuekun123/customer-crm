"""Write-once file snapshots for Alex's legacy Email MCP attachments.

The approved content hash normally binds *paths*, not file bytes. The 4192
durable scheduler reads file paths again when dispatching later. Freeze the
exact bytes in private, read-only per-approval files before authorizing a
legacy send; this is part of the mail payload, NOT a database backup.

Iris/account-bound mail already has a signed, SHA-256 approval receipt checked
at its physical SMTP boundary and never enters this compatibility path.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from fastapi import HTTPException
import email_outbox_service as EOS
import email_upload_service as UPLOAD


ROOT=Path(__file__).resolve().parent/"data/lanjing_email_approved_attachments"
KEY="legacy_frozen_attachments_v1"
MAX_TOTAL=10*UPLOAD.MAX_FILE_BYTES


class FrozenAttachmentError(ValueError):
    pass


def _items(row):
    try:values=json.loads(row.get("attachments_json") or "[]")
    except (ValueError,TypeError) as exc:
        raise FrozenAttachmentError("邮件附件列表无法解析") from exc
    if (not isinstance(values,list) or len(values)>10
            or not all(isinstance(value,str) and value for value in values)
            or len(set(values))!=len(values)):
        raise FrozenAttachmentError("邮件附件列表包含空值、重复或超额文件")
    return values


def _read(src:Path):
    """Single no-follow descriptor; validate file bytes before snapshotting."""
    if src.is_symlink() or src.suffix.lower() not in UPLOAD.ALLOWED_SUFFIXES:
        raise FrozenAttachmentError("附件必须为非软链接的受支持文件")
    try:
        fd=os.open(src,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0))
        try:
            info=os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode)
                    or not 0<info.st_size<=UPLOAD.MAX_FILE_BYTES):
                raise FrozenAttachmentError("附件不存在或超出 20 MB 限制")
            with os.fdopen(fd,"rb",closefd=False) as f:
                content=f.read(UPLOAD.MAX_FILE_BYTES+1)
            if len(content)!=info.st_size:
                raise FrozenAttachmentError("附件在读取时发生变化")
        finally:os.close(fd)
        try:
            UPLOAD.validate_name(src.name)
            UPLOAD.validate_contents(src.name,content[:16])
        except HTTPException as exc:
            raise FrozenAttachmentError("附件文件名、类型或文件头不符合审批要求") from exc
        return content
    except OSError as exc:
        raise FrozenAttachmentError("无法安全读取用于邮件审批的附件") from exc


def _frozen_copy(email_id:str,index:int,name:str,content:bytes,sha:str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,90}",str(email_id)):
        raise FrozenAttachmentError("非法邮件编号")
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    folder=ROOT/email_id/sha[:20]/str(index)
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    target=folder/name
    if target.exists() or target.is_symlink():
        if target.is_symlink() or hashlib.sha256(_read(target)).hexdigest()!=sha:
            raise FrozenAttachmentError("已经冻结的附件版本与内容不一致，禁止覆盖")
        return target.resolve()
    fd,temporary=tempfile.mkstemp(prefix=".freezing-",dir=folder)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporary,0o444)
        try:os.link(temporary,target)  # create exclusively; NEVER overwrite
        except FileExistsError:
            if target.is_symlink() or hashlib.sha256(_read(target)).hexdigest()!=sha:
                raise FrozenAttachmentError("并发创建的冻结附件与预期不一致")
        return target.resolve()
    finally:
        if os.path.exists(temporary):os.unlink(temporary)


def freeze(row:dict):
    """Return updated candidate row plus versioned SHA-256 manifest metadata.

    Do not alter an already approved row in place. The outer approval writer
    persists this candidate atomically with the new approved_content_hash.
    """
    if row.get("mailbox_account_id"):
        raise FrozenAttachmentError("个人邮件必须使用独立附件签名回执机制")
    paths=_items(row)
    if not paths:return dict(row)
    for raw in paths:
        original=Path(raw).expanduser()
        possible=([original] if original.is_absolute() else
                  [EOS._PROJECT_ROOT/original,
                   EOS._PROJECT_ROOT/"customer-crm"/original])
        if any(path.is_symlink() for path in possible):
            raise FrozenAttachmentError("邮件审批附件不能通过软链接引用")
    resolved=EOS.resolve_attachments(row)
    total=0
    manifest=[]
    frozen=[]
    for index,raw in enumerate(resolved):
        src=Path(raw)
        content=_read(src)
        total+=len(content)
        if total>MAX_TOTAL:raise FrozenAttachmentError("附件总大小超限")
        sha=hashlib.sha256(content).hexdigest()
        destination=_frozen_copy(row["id"],index,src.name,content,sha)
        frozen.append(str(destination))
        manifest.append({"path":str(destination),"name":src.name,
                         "size":len(content),"sha256":sha})
    candidate={**row,"attachments_json":json.dumps(frozen,ensure_ascii=False)}
    candidate["content_hash"]=EOS.compute_content_hash(candidate)
    try:metadata=json.loads(candidate.get("ai_metadata_json") or "{}")
    except (ValueError,TypeError):metadata={}
    if not isinstance(metadata,dict):metadata={}
    metadata[KEY]={"content_hash":candidate["content_hash"],"items":manifest}
    candidate["ai_metadata_json"]=json.dumps(metadata,ensure_ascii=False)
    return candidate


def verify(row:dict):
    """Fail closed on missing/mismatched approval receipts or changed bytes."""
    if row.get("mailbox_account_id"):
        raise FrozenAttachmentError("个人邮箱附件必须使用独立回执")
    paths=_items(row)
    if not paths:return True
    try:
        metadata=json.loads(row.get("ai_metadata_json") or "{}")
        receipt=metadata[KEY]
        details=receipt["items"]
    except (ValueError,TypeError,KeyError) as exc:
        raise FrozenAttachmentError("旧版邮件缺少附件二进制审批快照，请重新审核新版本") from exc
    digest=EOS.compute_content_hash(row)
    if (row.get("approved_content_hash")!=digest
            or row.get("content_hash")!=digest
            or receipt.get("content_hash")!=digest
            or not isinstance(details,list) or len(details)!=len(paths)):
        raise FrozenAttachmentError("邮件附件审批内容版本已经失效")
    for raw,record in zip(paths,details):
        if raw!=record.get("path"):
            raise FrozenAttachmentError("批准附件路径发生变化")
        try:
            src=Path(raw)
            if (not src.resolve().is_relative_to((ROOT/row["id"]).resolve())
                    or src.is_symlink()):
                raise FrozenAttachmentError("批准附件不在本邮件的私有冻结区域")
            content=_read(src)
        except (OSError,ValueError,TypeError) as exc:
            raise FrozenAttachmentError("批准附件已不可验证") from exc
        if (len(content)!=record.get("size")
                or src.name!=record.get("name")
                or hashlib.sha256(content).hexdigest()!=record.get("sha256")):
            raise FrozenAttachmentError("批准后的附件二进制内容已变化，禁止发信")
    return True
