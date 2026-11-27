"""Only the local standalone live read-only backend, not the main CRM."""
import os
from pathlib import Path
from multi_sales_live_readonly_app import create_app,LIVE_DB
from multi_sales_live_readonly_gateway import signing_key
from multi_sales_pilot_provision import DEFAULT_PATH


def create_readonly_app():
    if os.environ.get("CRM_IRIS_LIVE_READONLY_ENABLED")!="1":
        raise RuntimeError("Live Iris read-only backend disabled")
    if os.environ.get("CRM_GATEWAY_SESSION_SECRET"):
        raise RuntimeError("Production session secret must not be inherited")
    return create_app(identity_db=DEFAULT_PATH,company_db=LIVE_DB,
                      auth_secret=signing_key())
