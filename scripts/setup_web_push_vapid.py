#!/usr/bin/env python3
"""Create the Luoke CRM VAPID private key in macOS Keychain if missing."""
from __future__ import annotations

import base64
import subprocess

from cryptography.hazmat.primitives.asymmetric import ec

SERVICE = "com.luoke.crm.webpush.vapid"
ACCOUNT = "vapid"


def existing() -> str:
    p = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    return p.stdout.strip() if p.returncode == 0 else ""


def main() -> None:
    if existing():
        print("Web Push VAPID key already exists in macOS Keychain.")
        return
    key = ec.generate_private_key(ec.SECP256R1())
    scalar = key.private_numbers().private_value.to_bytes(32, "big")
    raw = base64.urlsafe_b64encode(scalar).decode("ascii").rstrip("=")
    subprocess.run(
        [
            "/usr/bin/security",
            "add-generic-password",
            "-U",
            "-s",
            SERVICE,
            "-a",
            ACCOUNT,
            "-w",
            raw,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    print("Web Push VAPID key created in macOS Keychain.")


if __name__ == "__main__":
    main()
