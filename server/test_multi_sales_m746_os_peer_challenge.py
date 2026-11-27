"""M746 OS-kernel peer PID attestation, isolated processes and Unix sockets."""
import multiprocessing as mp
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import multi_sales_m746_os_peer_challenge as M

def child(path,key,boot,writer,mailbox,kwargs):
    try:
        M.respond_fixture(path=path,key=key,boot_id=boot,writer=writer,
                          mailbox=mailbox,**kwargs)
    except (M.PeerRejected,ConnectionError,OSError):
        # Negative tests intentionally close the socket before challenge.
        pass

class PeerChallengeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m746_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.key=b"X"*32
        self.boot="fictional-process-boot-001"
        self.sock=self.root/"control.sock"
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_case(self,kwargs=None,expected_pid=None,expected_boot=None,
                 key=None,writer="old-alex",mailbox="alex@example.test",
                 expected_writer=None):
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
            server.bind(str(self.sock))
            server.listen(1)
            proc=mp.Process(target=child,args=(str(self.sock),self.key,
                            self.boot,writer,mailbox,kwargs or {}))
            proc.start()
            try:
                result=M.verify_process(
                    root=self.root,server_socket=server,
                    challenge="fictional-challenge-for-one-process-00001",
                    key=self.key if key is None else key,
                    expected_pid=proc.pid if expected_pid is None else expected_pid,
                    expected_boot_id=self.boot if expected_boot is None else expected_boot,
                    expected_epoch=7,expected_writer=expected_writer or writer,
                    expected_mailbox=mailbox)
                return result
            finally:
                proc.join(4)
                if proc.is_alive():
                    proc.kill()
                    proc.join()
                self.sock.unlink(missing_ok=True)

    def test_real_os_peer_identity_but_not_production_authority(self):
        result=self.run_case()
        self.assertTrue(result["os_peer_pid_checked"])
        self.assertFalse(result["os_peer_uid_checked"])  # Darwin lacks portable kernel UID API
        self.assertFalse(result["can_send"])
        self.assertFalse(result["can_stop_4192"])
        self.assertFalse(result["production_all_writer_coverage_proven"])

    def test_wrong_expected_pid_denied(self):
        with self.assertRaises(M.PeerRejected):
            self.run_case(expected_pid=99999999)

    def test_wrong_signed_pid_denied(self):
        with self.assertRaises(M.PeerRejected):
            self.run_case(kwargs={"override_pid":99999999})

    def test_wrong_boot_id_denied(self):
        with self.assertRaises(M.PeerRejected):
            self.run_case(expected_boot="stale-process-boot-001")

    def test_wrong_signature_denied(self):
        with self.assertRaises(M.PeerRejected):
            self.run_case(key=b"Z"*32)

    def test_active_smtp_pending_or_uncertain_denied(self):
        for key in ("active_smtp","pending","delivery_unknown"):
            with self.subTest(key=key),self.assertRaises(M.PeerRejected):
                self.run_case(kwargs={key:1})

    def test_wrong_phase_denied(self):
        with self.assertRaises(M.PeerRejected):
            self.run_case(kwargs={"phase":"legacy"})

    def test_other_mock_writer_supported(self):
        result=self.run_case(writer="old-iris",mailbox="iris@example.test")
        self.assertTrue(result["ok"])
        self.assertFalse(result["can_send"])

    def test_production_mode_rejected(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.PeerRejected):
                M.verify_process(root=self.root,server_socket=None,
                                 challenge="x",key=self.key,
                                 expected_pid=1,expected_boot_id=self.boot,
                                 expected_epoch=1,expected_writer="old-alex",
                                 expected_mailbox="alex@example.test")

if __name__=="__main__":
    unittest.main()
