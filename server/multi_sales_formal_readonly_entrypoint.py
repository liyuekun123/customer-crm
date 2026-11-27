"""M6-25 single-registry formal employee read-only backend, not Alex CRM."""
import os
from multi_sales_live_readonly_app import create_app,LIVE_DB
from multi_sales_formal_readonly_gateway import signing_key


def create_readonly_app():
    if os.environ.get("CRM_EMPLOYEE_UNIFIED_READONLY_ENABLED")!="1":
        raise RuntimeError("Formal read-only employee access disabled")
    if os.environ.get("CRM_GATEWAY_SESSION_SECRET"):
        raise RuntimeError("Production session secret must not be inherited")
    return create_app(identity_db=LIVE_DB,company_db=LIVE_DB,
                      auth_secret=signing_key())
