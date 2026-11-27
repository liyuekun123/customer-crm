"""M749: bounded runtime-module attestation, synthetic only.

Import-time captured source hashes are not cryptographic proof of Python
bytecode, deployment identity, or complete writer coverage. This module is
a rehearsal and cannot grant production cutover.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time

class AttestationRefused(ValueError):pass

def _test_root(root):
    root=Path(root).resolve()
    if (os.environ.get("CRM_TEST_MODE")!="1"
        or root==Path(tempfile.gettempdir()).resolve()
        or Path(tempfile.gettempdir()).resolve() not in root.parents
        or not root.is_dir() or root.is_symlink()):
        raise AttestationRefused("Synthetic-only private temporary root")
    return root

def _fingerprint(path,root):
    path=Path(path)
    if (path.is_symlink() or not path.is_file()
        or path.parent.resolve()!=root
        or path.stat().st_size>2_000_000):
        raise AttestationRefused("Untrusted module path")
    st=path.stat()
    if stat.S_IMODE(st.st_mode)&0o022:
        raise AttestationRefused("Writable module file")
    data=path.read_bytes()
    if path.stat().st_mtime_ns!=st.st_mtime_ns or len(data)!=st.st_size:
        raise AttestationRefused("Module changed during capture")
    return hashlib.sha256(data).hexdigest()

class FictionalRuntime:
    def __init__(self,*,root,writer,mailbox,modules,boot_id,epoch):
        self.root=_test_root(root)
        if (writer,mailbox) not in (
            ("old-alex","alex@example.test"),("old-iris","iris@example.test")
        ) or type(epoch)!=int or epoch<1 or not isinstance(boot_id,str) or len(boot_id)<16:
            raise AttestationRefused("Invalid fictional identity")
        if not isinstance(modules,dict) or set(modules)!={"scheduler","smtp","gate"}:
            raise AttestationRefused("Incomplete fictional entrypoint inventory")
        self.writer=writer
        self.mailbox=mailbox
        self.boot_id=boot_id
        self.epoch=epoch
        self.pid=os.getpid()
        self.start_monotonic_ns=time.monotonic_ns()
        self.fingerprints={name:_fingerprint(path,self.root)
                           for name,path in modules.items()}

    def attest(self,*,challenge,key,phase,active_smtp,pending,delivery_unknown):
        if (not isinstance(key,bytes) or len(key)!=32
            or not isinstance(challenge,str) or len(challenge)<24):
            raise AttestationRefused("Invalid attestation challenge")
        if phase!="quiescing" or any(type(v)!=int or v!=0 for v in (
            active_smtp,pending,delivery_unknown)):
            raise AttestationRefused("Not quiesced")
        # Fail if source changed after import-time capture. This is still
        # not proof of the loaded Python function objects or native extensions.
        for name,digest in self.fingerprints.items():
            if _fingerprint(self.root/(name+".py"),self.root)!=digest:
                raise AttestationRefused("Source changed since runtime capture")
        body={"version":1,"synthetic_only":True,"writer":self.writer,
              "mailbox":self.mailbox,"boot_id":self.boot_id,
              "pid":self.pid,"epoch":self.epoch,
              "process_start_monotonic_ns":self.start_monotonic_ns,
              "challenge":challenge,"phase":phase,
              "active_smtp":active_smtp,"pending":pending,
              "delivery_unknown":delivery_unknown,
              "module_sha256":self.fingerprints}
        signature=hmac.new(key,b"m749:synthetic:runtime:v1\0"+
            json.dumps(body,sort_keys=True,separators=(",",":")).encode(),
            hashlib.sha256).hexdigest()
        return {"body":body,"signature":signature}

def verify_fixture(*,attestation,key,challenge,expected_pid,expected_boot,
                   expected_epoch,expected_writer,expected_mailbox,
                   expected_hashes):
    if not isinstance(attestation,dict) or set(attestation)!={"body","signature"}:
        raise AttestationRefused("Malformed attestation")
    body=attestation["body"]
    if (not isinstance(body,dict)
        or body.get("synthetic_only") is not True
        or body.get("challenge")!=challenge
        or type(body.get("pid"))!=int or body["pid"]!=expected_pid
        or body.get("boot_id")!=expected_boot
        or type(body.get("epoch"))!=int or body["epoch"]!=expected_epoch
        or body.get("writer")!=expected_writer
        or body.get("mailbox")!=expected_mailbox
        or body.get("phase")!="quiescing"
        or body.get("module_sha256")!=expected_hashes
        or any(type(body.get(k))!=int or body[k]!=0 for k in
               ("active_smtp","pending","delivery_unknown"))
        or not isinstance(key,bytes) or len(key)!=32):
        raise AttestationRefused("Wrong process, source, epoch or quiescence")
    mac=hmac.new(key,b"m749:synthetic:runtime:v1\0"+
        json.dumps(body,sort_keys=True,separators=(",",":")).encode(),
        hashlib.sha256).hexdigest()
    if not isinstance(attestation["signature"],str) or not hmac.compare_digest(
        mac,attestation["signature"]):
        raise AttestationRefused("Signature mismatch")
    return {"ok":True,"synthetic_only":True,
            "process_report_consistent":True,
            "os_peer_pid_verified":False,
            "runtime_loaded_bytecode_proven":False,
            "all_production_writers_covered":False,
            "production_switch_ready":False,"can_stop_4192":False,
            "can_send":False,"smtp_messages_sent":0}
