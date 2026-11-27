"""M735 employee-independent future Keychain enrollment, synthetic-only."""
from __future__ import annotations

import subprocess
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import multi_sales_mail_hub_owner_enrollment_m735 as ENROLL
import multi_sales_mail_hub_auth_readiness_m674 as META
import scripts.m735_future_mailbox_keychain_enrollment as CLI
from test_multi_sales_m728_smtp_contract import FutureSMTPIdentityTests


class M735FuturePrivateKeychainTests(unittest.TestCase):
    def setUp(self):
        test_env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        test_env.start()
        self.addCleanup(test_env.stop)
        fixture=FutureSMTPIdentityTests(
            "test_pair_contract_does_not_change_queues_or_formal_db")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.specs={}
        self.owner_map={}
        for i,(uid,account) in enumerate(self.fx.accounts):
            self.specs[account]=ENROLL.resolve_future_spec(
                self.fx.db,self.fx.root,uid,account,
                physical_map=self.fx.queue_map)
            self.owner_map[account]=uid
        self.metadata_accounts=set()
        self.ran=[]
        self.metadata_reader=META.KeychainMetadataReader(
            runner=self._metadata,platform="darwin")

    def _metadata(self,args,**kwargs):
        self.assertEqual(args[:2],[
            "/usr/bin/security","find-generic-password"])
        self.assertNotIn("-w",args)
        self.assertNotIn("-g",args)
        self.ran.append(("metadata",tuple(args)))
        return SimpleNamespace(returncode=0 if args[-1] in self.metadata_accounts else 44)

    def _cli_fixture(self):
        def formal(which):
            uid,account=self.fx.accounts[0 if which=="alex" else 1]
            return self.fx.db,uid,account,self.specs[account]
        original=ENROLL.require_fresh_same_owner
        def reverify(db,root,actor,account,spec):
            return original(db,self.fx.root,actor,account,spec,
                            physical_map=self.fx.queue_map)
        p1=patch.object(CLI,"_formal_spec",side_effect=formal)
        p2=patch.object(ENROLL,"require_fresh_same_owner",side_effect=reverify)
        p1.start();p2.start()
        self.addCleanup(p1.stop);self.addCleanup(p2.stop)

    def test_alex_legacy_4192_and_iris_4193_have_separate_future_slots(self):
        alex,iris=(self.specs[a] for _,a in self.fx.accounts)
        self.assertEqual(alex.sender,"alex@example.test")
        self.assertEqual(iris.sender,"iris@example.test")
        self.assertNotEqual(alex.keychain_service,iris.keychain_service)
        self.assertNotEqual(alex.queue_path,iris.queue_path)
        self.assertEqual(alex.keychain_account,alex.sender)
        self.assertNotIn("4192",alex.keychain_service)
        for spec in (alex,iris):
            args=ENROLL.safe_native_prompt_args(spec)
            self.assertEqual(args[:2],[
                "/usr/bin/security","add-generic-password"])
            self.assertEqual(args[-1],"-w")
            self.assertEqual(args.count("-w"),1)
            for forbidden in ("-U","-A","-p","-g","-X"):
                self.assertNotIn(forbidden,args)
            self.assertEqual(args[args.index("-T")+1],"")
            self.assertEqual(args[args.index("-s")+1],spec.keychain_service)
            self.assertEqual(args[args.index("-a")+1],spec.sender)

    def test_no_keys_no_send_plan_for_both_real_source_ports(self):
        for owner,account in self.fx.accounts:
            planned=ENROLL.planned_enrollment(
                self.fx.db,self.fx.root,owner,account,
                physical_map=self.fx.queue_map)
            self.assertTrue(planned["ok"])
            self.assertEqual(planned["keychain_password_state"],"not_checked")
            self.assertFalse(planned["can_send"])
            self.assertFalse(planned["keychain_write_attempted"])
            self.assertFalse(planned["real_smtp_auth_tested"])

    def test_wrong_owner_and_changed_formal_binding_rejected(self):
        uid,account=self.fx.accounts[0]
        with self.assertRaises(ENROLL.FutureEnrollmentRefused):
            ENROLL.resolve_future_spec(
                self.fx.db,self.fx.root,self.fx.accounts[1][0],
                account,physical_map=self.fx.queue_map)
        orig=self.specs[account]
        self.fx.fixture.conn.execute(
            "UPDATE user_channel_bindings SET active=0 WHERE account_id=?",
            (account,))
        self.fx.fixture.conn.commit()
        with self.assertRaises(ENROLL.FutureEnrollmentRefused):
            ENROLL.require_fresh_same_owner(
                self.fx.db,self.fx.root,uid,account,orig,
                physical_map=self.fx.queue_map)

    def test_noninteractive_never_resolves_account_or_contacts_keychain(self):
        with patch.object(CLI,"_formal_spec") as selector:
            with self.assertRaises(CLI.M735.FutureEnrollmentRefused):
                CLI.enroll_interactive(
                    "alex",tty_check=lambda:False,
                    platform="darwin",
                    reader=self.metadata_reader,
                    runner=lambda *a,**kw:self.fail("Unexpected native Keychain call"))
        selector.assert_not_called()
        self.assertEqual(self.ran,[])

    def test_existing_item_never_overwritten(self):
        self._cli_fixture()
        self.metadata_accounts.add("alex@example.test")
        with self.assertRaises(ENROLL.FutureEnrollmentRefused):
            CLI.enroll_interactive(
                "alex",tty_check=lambda:True,platform="darwin",
                reader=self.metadata_reader,
                confirm=lambda prompt:self.fail("No confirmation on existing item"),
                runner=lambda *a,**kw:self.fail("Must not overwrite existing item"))
        self.assertEqual(len(self.ran),1)

    def test_human_confirmation_required_before_any_write(self):
        self._cli_fixture()
        with self.assertRaises(ENROLL.FutureEnrollmentRefused):
            CLI.enroll_interactive(
                "alex",tty_check=lambda:True,platform="darwin",
                reader=self.metadata_reader,
                confirm=lambda prompt:"ENROLL iris@example.test",
                runner=lambda *a,**kw:self.fail("No approval"))
        self.assertEqual(len(self.ran),1)

    def test_identity_rechecked_and_second_metadata_guard_prevents_race(self):
        self._cli_fixture()
        counts=[0]
        original=self.metadata_reader.exists
        def racing(spec):
            counts[0]+=1
            if counts[0]==2:
                self.metadata_accounts.add(spec.sender)
            return original(spec)
        with patch.object(self.metadata_reader,"exists",side_effect=racing):
            with self.assertRaises(ENROLL.FutureEnrollmentRefused):
                CLI.enroll_interactive(
                    "alex",tty_check=lambda:True,platform="darwin",
                    reader=self.metadata_reader,
                    confirm=lambda prompt:"ENROLL alex@example.test",
                    runner=lambda *a,**kw:self.fail("Race must refuse write"))
        self.assertEqual(counts[0],2)

    def test_successful_mock_approval_never_authenticates_or_sends(self):
        self._cli_fixture()
        result_count=[0]
        def runner(args,**kwargs):
            self.assertEqual(args[-1],"-w")
            self.assertNotIn("-U",args)
            self.assertIs(kwargs["stdout"],subprocess.DEVNULL)
            self.assertIsNone(kwargs["stderr"])
            self.assertIsNone(kwargs["stdin"])
            self.assertFalse(kwargs["check"])
            self.assertNotIn("input",kwargs)
            self.assertNotIn("MAIL_PASS",kwargs["env"])
            self.assertNotIn("SMTP_PASSWORD",kwargs["env"])
            self.assertNotIn("QUEUE_DB",kwargs["env"])
            self.assertEqual(kwargs["env"]["PATH"],"/usr/bin:/bin")
            self.metadata_accounts.add(args[args.index("-a")+1])
            result_count[0]+=1
            return SimpleNamespace(returncode=0)
        for account in ("alex","iris"):
            result=CLI.enroll_interactive(
                account,tty_check=lambda:True,platform="darwin",
                reader=self.metadata_reader,
                confirm=lambda prompt: "ENROLL "+
                    ("alex@example.test" if account=="alex" else "iris@example.test"),
                runner=runner)
            self.assertTrue(result["ok"])
            self.assertFalse(result["can_send"])
            self.assertFalse(result["smtp_authenticated"])
            self.assertFalse(result["password_ever_read_by_python"])
            self.assertFalse(result["crm_enabled_state_changed"])
            self.assertFalse(result["old_4192_or_4193_credential_copied"])
        self.assertEqual(result_count[0],2)

    def test_failed_native_command_never_claims_credential_present(self):
        self._cli_fixture()
        with self.assertRaises(ENROLL.FutureEnrollmentRefused):
            CLI.enroll_interactive(
                "iris",tty_check=lambda:True,platform="darwin",
                reader=self.metadata_reader,
                confirm=lambda prompt:"ENROLL iris@example.test",
                runner=lambda args,**kwargs:SimpleNamespace(returncode=1))

    def test_real_smtp_and_account_mutation_are_unavailable(self):
        with self.assertRaises(ENROLL.FutureEnrollmentRefused):
            ENROLL.forbid_future_send(
                "email_id","fake@example.test")
        self.assertEqual(self.fx.fixture.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id='mail_alex_lanjing'"
        ).fetchone()[0],0)

    def test_injected_terminal_is_disallowed_outside_synthetic_mode(self):
        with patch.dict("os.environ",{"CRM_TEST_MODE":"0"}):
            with patch.object(CLI,"_formal_spec") as formal:
                with self.assertRaises(ENROLL.FutureEnrollmentRefused):
                    CLI.enroll_interactive(
                        "alex",tty_check=lambda:True,platform="darwin",
                        confirm=lambda prompt:"ENROLL alex@example.test",
                        reader=self.metadata_reader)
            formal.assert_not_called()


if __name__=="__main__":
    unittest.main()
