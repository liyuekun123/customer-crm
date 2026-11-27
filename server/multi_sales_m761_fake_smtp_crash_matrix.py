"""M761 fake SMTP crash matrix. No network, no production queue."""
from multi_sales_m753_durable_intent_ledger import Ledger
from multi_sales_m760_synthetic_phase_evidence import PhaseJournal
ID="m761-intent@example.test"
ACCOUNT="alex@example.test"
MID="<m761-message@example.test>"
HASH="b"*64
KEY=b"m"*32
SCENARIOS=("pre_smtp_crash","smtp_accepted_ack_lost","db_commit_failed",
           "archive_failed","smtp_exception","success")
class FakeSMTP:
    def __init__(self):self.calls=0;self.accepted=0
    def send(self,mode):
        self.calls+=1
        if mode in ("smtp_accepted_ack_lost","db_commit_failed","archive_failed","success"):
            self.accepted+=1
        if mode=="smtp_accepted_ack_lost":raise ConnectionError("fictional ACK lost")
        if mode=="smtp_exception":raise ConnectionError("fictional SMTP exception")
class Simulation:
    def __init__(self,ledger_path,phase_path,mode,smtp=None):
        if mode not in SCENARIOS:raise ValueError("Unsupported fake scenario")
        self.ledger=Ledger(ledger_path)
        self.phases=PhaseJournal(phase_path,KEY)
        self.smtp=smtp if smtp is not None else FakeSMTP()
        self.mode=mode
    def run(self):
        reserved=self.ledger.reserve(ID,HASH)
        if not reserved["may_start"]:
            return self.recover()
        self.phases.append(ID,ACCOUNT,MID,HASH,"reserved")
        if not self.ledger.begin_smtp(ID):raise RuntimeError("Reservation lost")
        if self.mode=="pre_smtp_crash":return self.recover()
        self.phases.append(ID,ACCOUNT,MID,HASH,"smtp_call_entered")
        try:self.smtp.send(self.mode)
        except ConnectionError:
            self.phases.append(ID,ACCOUNT,MID,HASH,"smtp_exception")
            self.ledger.settle(ID,accepted=False)
            return self.recover()
        self.phases.append(ID,ACCOUNT,MID,HASH,"smtp_returned")
        if self.mode=="db_commit_failed":return self.recover()
        self.ledger.settle(ID,accepted=True)
        if self.mode=="archive_failed":return self.recover()
        self.phases.append(ID,ACCOUNT,MID,HASH,"archive_confirmed")
        return self.recover()
    def recover(self):
        self.ledger.recover()
        state=self.ledger.state(ID)
        return {"scenario":self.mode,"intent_state":state["state"],
                "attempt":state["attempt"],"fake_smtp_calls":self.smtp.calls,
                "fake_smtp_accepted":self.smtp.accepted,
                "may_auto_retry":False,"requires_manual_reconciliation":
                    state["state"]=="uncertain",
                "smtp_acceptance_independently_proven":False}
