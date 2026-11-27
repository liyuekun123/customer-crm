"""Verify the existing private Hostinger configuration, without sending or enabling jobs."""
from __future__ import annotations

import imaplib
import json
import smtplib
import socket
import ssl
import stat
from pathlib import Path

from dotenv import dotenv_values

MAIL_ROOT = Path(__file__).resolve().parents[2] / "luoke-email-mcp"
PRIVATE = MAIL_ROOT / ".env.lanjing.private"


def _configuration(path):
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ValueError("private_configuration_permissions")
    cfg = dotenv_values(path)
    if (cfg.get("MAIL_USER") != "alex@lanjingchemical.com" or not cfg.get("MAIL_PASS")
            or cfg.get("IMAP_HOST") != "imap.hostinger.com"
            or cfg.get("SMTP_HOST") != "smtp.hostinger.com"
            or Path(cfg.get("QUEUE_DB") or "").resolve() != (MAIL_ROOT / "lanjing_outbox.db").resolve()):
        raise ValueError("mailbox_or_queue_scope_mismatch")
    return cfg


def _socket(cfg, prefix):
    host = cfg[prefix + "_HOST"]
    port = int(cfg.get(prefix + "_PORT") or (993 if prefix == "IMAP" else 465))
    endpoint = cfg.get(prefix + "_CONNECT_HOST") or host
    endpoint_port = int(cfg.get(prefix + "_CONNECT_PORT") or port)
    raw = socket.create_connection((endpoint, endpoint_port), timeout=10)
    try:
        return ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise


def _imap(cfg):
    class VerifiedIMAP(imaplib.IMAP4_SSL):
        def _create_socket(self, timeout):
            return _socket(cfg, "IMAP")
    return VerifiedIMAP(cfg["IMAP_HOST"], int(cfg.get("IMAP_PORT") or 993), timeout=10)


def _smtp(cfg):
    class VerifiedSMTP(smtplib.SMTP_SSL):
        def _get_socket(self, host, port, timeout):
            return _socket(cfg, "SMTP")
    return VerifiedSMTP(cfg["SMTP_HOST"], int(cfg.get("SMTP_PORT") or 465), timeout=10)


def verify(path=PRIVATE):
    result = {"company_id": "LANJING", "sender": "alex@lanjingchemical.com",
              "configuration_valid": False, "imap_authenticated": False,
              "smtp_authenticated": False, "sent": False, "activation_changed": False}
    try:
        cfg = _configuration(Path(path))
    except Exception as exc:
        result["configuration_error"] = type(exc).__name__
        return result
    result["configuration_valid"] = True
    inbox = None
    try:
        inbox = _imap(cfg)
        inbox.login(cfg["MAIL_USER"], cfg["MAIL_PASS"])
        status, folders = inbox.list()
        if status != "OK":
            raise RuntimeError("folder_listing_failed")
        result.update(imap_authenticated=True, folder_count=len(folders or []))
    except Exception as exc:
        # Protocol exceptions can contain addresses or credentials. Never print
        # the exception body, private config, protocol trace or folder names.
        result["imap_error"] = type(exc).__name__
    finally:
        if inbox:
            try:
                inbox.logout()
            except Exception:
                pass
    smtp = None
    result["smtp_stage"] = "connect"
    try:
        smtp = _smtp(cfg)
        result["smtp_stage"] = "login"
        smtp.login(cfg["MAIL_USER"], cfg["MAIL_PASS"])
        result["smtp_stage"] = "noop"
        status, _ = smtp.noop()
        if status != 250:
            raise RuntimeError("smtp_noop_failed")
        result["smtp_authenticated"] = True
        result["smtp_stage"] = "complete"
    except Exception as exc:
        result["smtp_error"] = type(exc).__name__
    finally:
        if smtp:
            try:
                smtp.quit()
            except Exception:
                smtp.close()
    return result


if __name__ == "__main__":
    print(json.dumps(verify(), ensure_ascii=False, indent=2))
