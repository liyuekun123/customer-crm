"""Self-service CRM Tools: single address technical check, read-only."""
from fastapi import APIRouter
from pydantic import BaseModel, Field

import email_address_basic_check as BASIC
from db import get_conn

router=APIRouter(prefix="/api",tags=["email-utilities"])


class EmailAddressBasicCheckIn(BaseModel):
    email: str = Field(min_length=1,max_length=254)


@router.post("/tools/email-address-check")
def email_address_check(payload: EmailAddressBasicCheckIn):
    conn=get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        report=BASIC.inspect(conn,payload.email)
        return {"ok":True,"report":report}
    finally:
        conn.close()
