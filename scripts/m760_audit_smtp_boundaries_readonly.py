"""M760 static old-writer SMTP boundary inspection, read-only."""
import ast,json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1].parent/"luoke-email-mcp"
def inspect(smtp_path=ROOT/"mailsmtp.py",scheduler_path=ROOT/"scheduler.py"):
    smtp=ast.parse(Path(smtp_path).read_text())
    sched=ast.parse(Path(scheduler_path).read_text())
    def fn(tree,name):
        return next((n for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name==name),None)
    send=fn(smtp,"send_message");fire=fn(sched,"fire")
    if send is None or fire is None:raise ValueError("SMTP functions missing")
    calls=lambda n:{(x.func.attr if isinstance(x.func,ast.Attribute) else x.func.id) for x in ast.walk(n) if isinstance(x,ast.Call) and isinstance(x.func,(ast.Attribute,ast.Name))}
    sc=calls(send);fc=calls(fire)
    return {"smtp_sendmail_call_present":"sendmail" in sc,
            "smtp_sent_archive_call_present":"append_sent_copy" in sc,
            "scheduler_send_message_call_present":"send_message" in fc,
            "scheduler_persists_state":"execute" in fc,
            "runtime_loaded_code_proven":False,
            "smtp_data_acceptance_independently_proven":False,
            "pre_smtp_failure_independently_proven":False,
            "durable_phase_receipts_in_live_writer":False,
            "can_send":False,"production_switch_ready":False,
            "blockers":["smtp_sendmail_exception_can_be_post_acceptance",
                        "state_update_after_smtp_is_separate_transaction",
                        "archive_after_smtp_can_fail",
                        "live_runtime_and_all_writer_paths_unattested"]}
if __name__=="__main__":print(json.dumps(inspect(),sort_keys=True))
