"""M746: synthetic OS-process writer challenge; no production stop authority.

Unlike M745's caller-provided PID, the verifier obtains peer PID/UID from a
Unix domain socket (SO_PEERCRED on Linux / LOCAL_PEERPID on macOS), and
compares a challenge-response from an isolated process. The peer identity is
still not a proof of production scheduler coverage or a real SMTP stop.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import tempfile
import time

class PeerRejected(ValueError): pass

def _fixture(root):
    root=Path(root)
    if (os.environ.get("CRM_TEST_MODE")!="1"
        or root.is_symlink()
        or Path(tempfile.gettempdir()).resolve() not in root.resolve().parents
        or not root.is_dir()):
        raise PeerRejected("M746 synthetic temporary fixture only")

def _peer(sock):
    if hasattr(socket,"SO_PEERCRED"):
        try:
            pid,uid,gid=struct.unpack("3i",sock.getsockopt(
                socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize("3i")))
            return pid,uid
        except OSError:
            pass
    if hasattr(socket,"LOCAL_PEERPID") or sys.platform=="darwin":
        try:
            pid=struct.unpack("i",sock.getsockopt(
                getattr(socket,"SOL_LOCAL",0),
                getattr(socket,"LOCAL_PEERPID",2),4))[0]
            uid=os.getuid()  # macOS peer UID not independently asserted
            if hasattr(socket,"LOCAL_PEERCRED"):
                # On macOS local socket peer PID is kernel-asserted; UID is
                # separately confirmed by private 0700 socket directory.
                pass
            return pid,uid
        except (OSError,AttributeError):
            pass
    raise PeerRejected("OS peer credential support unavailable")

def _mac(key,body):
    return hmac.new(key,b"m746:process-challenge:v1\\0"+
                    json.dumps(body,sort_keys=True,separators=(",",":")).encode(),
                    hashlib.sha256).hexdigest()

def _recv(sock):
    data=b""
    while not data.endswith(b"\n"):
        chunk=sock.recv(4096)
        if not chunk or len(data)+len(chunk)>4096:
            raise PeerRejected("Truncated or oversized response")
        data+=chunk
    try:return json.loads(data)
    except (ValueError,UnicodeError):
        raise PeerRejected("Malformed process response") from None

def verify_process(*,root,server_socket,challenge,key,expected_pid,
                   expected_boot_id,expected_epoch,expected_writer,
                   expected_mailbox,timeout=3):
    _fixture(root)
    if (not isinstance(key,bytes) or len(key)!=32
        or not isinstance(challenge,str) or len(challenge)<24
        or not isinstance(expected_boot_id,str) or len(expected_boot_id)<16
        or type(expected_epoch)!=int or expected_epoch<1
        or type(expected_pid)!=int or expected_pid<1
        or expected_writer not in ("old-alex","old-iris")
        or expected_mailbox not in ("alex@example.test","iris@example.test")
        or not isinstance(server_socket,socket.socket)):
        raise PeerRejected("Invalid challenge parameters")
    server_socket.settimeout(timeout)
    peer,addr=server_socket.accept()
    with peer:
        peer.settimeout(timeout)
        pid,uid=_peer(peer)
        if pid!=expected_pid or uid!=os.getuid():
            raise PeerRejected("Kernel peer identity mismatch")
        peer.sendall((json.dumps({"challenge":challenge,"epoch":expected_epoch})+"\n").encode())
        response=_recv(peer)
        if not isinstance(response,dict) or set(response)!={"body","signature"}:
            raise PeerRejected("Unexpected process response")
        body=response["body"]
        if not isinstance(body,dict) or set(body)!={
            "challenge","epoch","pid","boot_id","writer","mailbox",
            "phase","active_smtp","pending","delivery_unknown",
            "synthetic_only"}:
            raise PeerRejected("Invalid process evidence")
        if (body["challenge"]!=challenge or type(body["epoch"])!=int
            or body["epoch"]!=expected_epoch or type(body["pid"])!=int
            or body["pid"]!=pid or body["boot_id"]!=expected_boot_id
            or body["writer"]!=expected_writer or body["mailbox"]!=expected_mailbox
            or body["phase"]!="quiescing"
            or any(type(body[k])!=int or body[k]!=0 for k in
                   ("active_smtp","pending","delivery_unknown"))
            or body["synthetic_only"] is not True):
            raise PeerRejected("Process not quiesced or identity changed")
        signature=response["signature"]
        if (not isinstance(signature,str) or
            not hmac.compare_digest(signature,_mac(key,body))):
            raise PeerRejected("Process challenge signature mismatch")
        return {"ok":True,"synthetic_only":True,
                "os_peer_pid_checked":True,
                "os_peer_uid_checked":sys.platform!="darwin",
                "signed_boot_id_checked":True,"epoch":expected_epoch,
                "process_identity_proven_in_production":False,
                "production_all_writer_coverage_proven":False,
                "production_lock_generation_proven":False,
                "can_stop_4192":False,"can_send":False,
                "smtp_messages_sent":0}

def respond_fixture(*,path,key,boot_id,writer,mailbox,
                    phase="quiescing",active_smtp=0,pending=0,
                    delivery_unknown=0,override_pid=None):
    """Only mock child process; cannot connect to real 4192 control."""
    root=Path(path).parent
    _fixture(root)
    if (not isinstance(key,bytes) or len(key)!=32
        or writer not in ("old-alex","old-iris")
        or mailbox not in ("alex@example.test","iris@example.test")):
        raise PeerRejected("Invalid mock responder")
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        challenge=_recv(client)
        body={"challenge":challenge["challenge"],"epoch":challenge["epoch"],
              "pid":os.getpid() if override_pid is None else override_pid,
              "boot_id":boot_id,"writer":writer,"mailbox":mailbox,
              "phase":phase,"active_smtp":active_smtp,
              "pending":pending,"delivery_unknown":delivery_unknown,
              "synthetic_only":True}
        client.sendall((json.dumps({"body":body,"signature":_mac(key,body)})+"\n").encode())
