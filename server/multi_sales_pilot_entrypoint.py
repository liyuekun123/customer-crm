"""Factory entrypoint for separately authorized M6-14 pilot only.

Example for later operator-approved staging:
  CRM_MULTI_PILOT_ENABLED=1 CRM_MULTI_PILOT_DB=/private/staging.sqlite \
  uvicorn multi_sales_pilot_entrypoint:create_app --factory \
  --host 127.0.0.1 --port 4280

Never start it inside the production CRM process or bind it to a public NIC.
Existing gateway requires its own distinct HTTPS routing and per-employee
credential activation. This module never provisions a second employee.
"""
from __future__ import annotations

import os

import sales_auth_context as AUTH
from multi_sales_pilot_app import create_pilot_app


def create_app():
    db=os.environ.get("CRM_MULTI_PILOT_DB")
    if not db:
        raise RuntimeError("Explicit isolated staging DB must be configured")
    if os.environ.get("CRM_MULTI_PILOT_ENABLED")!="1":
        raise RuntimeError("Isolated read-only pilot is disabled")
    # Never inherit the live Alex gateway's default signing key: the trial
    # operates on a separate database, URL, session cookie and Keychain scope.
    if os.environ.get("CRM_GATEWAY_SESSION_KEYCHAIN_SERVICE")!="com.lanjing.crm.pilot.session":
        raise RuntimeError("Pilot requires its own session-signing Keychain service")
    if os.environ.get("CRM_GATEWAY_SESSION_SECRET"):
        raise RuntimeError("Pilot secret must come from its dedicated macOS Keychain")
    return create_pilot_app(db_path=db,auth_secret=AUTH.shared_secret())
