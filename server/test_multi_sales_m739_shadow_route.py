"""M739 two-owner shadow routing & encrypted credential metadata, fake only."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import multi_sales_hub_route_readiness_m739 as ROUTE
import multi_sales_smtp_settings_m736 as SETTINGS
from test_multi_sales_m736_smtp_settings import EncryptedSettingsFixture


class ShadowRoutePairTests(EncryptedSettingsFixture):
    def setUp(self):
        super().setUp()
        accounts=[p for p in self.fx.accounts]
        self.fence={
            "can_execute_cutover":False,
            "observations_stable":True,
            "accounts":{
                aid:{
                    "cutover_blockers":[
                        "legacy_writer_exclusion_fence_not_acquired"],
                    "latest":{
                        "physical_in_flight":7 if index==0 else 0,
                        "physical_sent":284 if index==0 else 0,
                        "history_exact_sent":215 if index==0 else 0,
                    },
                }
                for index,(_owner,aid) in enumerate(accounts)
            },
        }
        p=patch.object(ROUTE.FENCE,"inspect_twice",return_value=self.fence)
        p.start();self.addCleanup(p.stop)

    def inspect(self,*,metadata_only=False,owners=None):
        return ROUTE.inspect_pair(
            self.fx.db,self.fx.root,
            self.fx.accounts if owners is None else owners,
            physical_map=self.fx.queue_map,metadata_only=metadata_only)

    def test_two_encrypted_profiles_route_to_separate_4193_slots_without_send(self):
        for spec in self.specs.values():self.save(spec)
        with patch.object(ROUTE.VAULT,"open_secret",
                          side_effect=AssertionError("no AES read in audit")):
            result=self.inspect()
        self.assertTrue(result["ok"])
        self.assertFalse(result["can_send"])
        self.assertFalse(result["can_switch_transport"])
        self.assertEqual(result["credential_storage"],"crm_encrypted_vault")
        self.assertTrue(result["strict_identity_separation"])
        self.assertEqual(result["smtp_messages_sent"],0)
        self.assertFalse(result["legacy_sender_exclusion_acquired"])
        details=list(result["accounts"].values())
        self.assertEqual(len({i["future_route_slot"] for i in details}),2)
        self.assertEqual(len({i["mailbox"] for i in details}),2)
        self.assertEqual(
            {i["original_physical_port"] for i in details},{4192,4193})
        for row in details:
            self.assertEqual(row["encrypted_profile_metadata"],
                             "encrypted_profile_present")
            self.assertEqual(row["separate_master_key_metadata"],
                             "private_key_file_present")
            self.assertFalse(row["master_key_bytes_read"])
            self.assertFalse(row["smtp_password_read"])
            self.assertFalse(row["smtp_auth_session_proof_persisted"])
            self.assertIn(
                "smtp_auth_owner_revision_attestation_not_durable",
                row["migration_blockers"])
            self.assertFalse(row["can_send"])
        self.assertEqual(result["accounts"][self.fx.accounts[0][1]]
                         ["legacy_physical_in_flight"],7)
        self.assertFalse(result["physical_4192_retired"])

    def test_production_metadata_only_does_not_open_encrypted_blob_or_key(self):
        for spec in self.specs.values():self.save(spec)
        with patch.object(SETTINGS,"_load",
                          side_effect=AssertionError("must not open profile")):
            result=self.inspect(metadata_only=True)
        self.assertFalse(result["profile_blob_opened_for_diagnostic"])
        for row in result["accounts"].values():
            self.assertEqual(row["encrypted_profile_metadata"],
                             "encrypted_file_present_unverified")
            self.assertIn("crm_encrypted_smtp_profile_unverified",
                          row["migration_blockers"])

    def test_unconfigured_profiles_never_marked_ready(self):
        result=self.inspect()
        for row in result["accounts"].values():
            self.assertEqual(row["encrypted_profile_metadata"],
                             "not_configured")
            self.assertEqual(row["separate_master_key_metadata"],"missing")
            self.assertFalse(row["can_send"])

    def test_shadow_sender_must_match_account_owner_sender_and_slot(self):
        owner,aid=self.fx.accounts[0]
        route=ROUTE.bind_readonly(
            self.fx.db,self.fx.root,owner,aid,physical_map=self.fx.queue_map)
        valid=dict(account_id=route.account_id,owner_user_id=route.owner_user_id,
                   sender=route.sender,queue_slot=route.slot)
        self.assertTrue(ROUTE.strict_shadow_sender(route,**valid)
                        ["sender_identity_exact"])
        for key,value in (
            ("account_id",self.fx.accounts[1][1]),
            ("owner_user_id",self.fx.accounts[1][0]),
            ("sender",self.specs[self.fx.accounts[1][1]].sender),
            ("queue_slot",self.specs[self.fx.accounts[1][1]].slot),
        ):
            with self.subTest(key=key):
                wrong={**valid,key:value}
                with self.assertRaises(ROUTE.RouteReadinessRefused):
                    ROUTE.strict_shadow_sender(route,**wrong)
        self.assertFalse(ROUTE.strict_shadow_sender(route,**valid)["can_send"])

    def test_wrong_owner_and_duplicate_owner_binding_denied(self):
        owner,aid=self.fx.accounts[0]
        other=self.fx.accounts[1][0]
        with self.assertRaises(ROUTE.RouteReadinessRefused):
            ROUTE.bind_readonly(
                self.fx.db,self.fx.root,other,aid,physical_map=self.fx.queue_map)
        with self.assertRaises(ROUTE.RouteReadinessRefused):
            self.inspect(owners=((owner,aid),(owner,aid)))

    def test_legacy_cutover_cannot_be_granted_even_by_mock_evidence(self):
        self.fence["can_execute_cutover"]=True
        with self.assertRaises(ROUTE.RouteReadinessRefused):
            self.inspect()

    def test_no_transport_mutation_methods(self):
        with self.assertRaises(ROUTE.RouteReadinessRefused):
            ROUTE.live_send_forbidden("fake")
        for spec in self.specs.values():
            self.assertFalse(spec.queue_path.exists())

    def test_tampered_private_profile_has_blocker_not_send(self):
        spec=self.fx.spec(0)
        self.save(spec)
        profile=SETTINGS._location(self.fx.root,spec)[1]
        original=json.loads(profile.read_text())
        original["account_id"]="other_account"
        profile.write_text(json.dumps(original))
        outcome=self.inspect()
        alex=outcome["accounts"][spec.account_id]
        self.assertEqual(alex["encrypted_profile_metadata"],"unavailable")
        self.assertFalse(alex["can_send"])


if __name__=="__main__":
    unittest.main()
