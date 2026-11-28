"""Pure priority decision shared by existing worker and isolated PG runner.

Inputs are previously computed business evidence, not new eligibility rules.
"""
def prospect_priority(*,provider_retry,slots,limit,due_gate_count=0,controller_enabled=False,contacts=0):
    if provider_retry>0:
        if slots<=0:return "provider_cap",0,"P1"
        return "provider_retry",min(limit,provider_retry,slots),"P1"
    if due_gate_count>0:return "existing_gate",0,"P2"
    if controller_enabled:return "daily_acquisition",0,"P3"
    return "prospect",limit,"P2" if contacts>0 else "P3"
