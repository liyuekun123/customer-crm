"""Isolated semantic advice vs objective proof contract; no real sends."""
import unittest
import lanjing_unified_mail_gate as GATE
import lanjing_initial_outreach_service as FIRST
import lanjing_development_followup_service as FOLLOW
import first_touch_subject_policy as SUBJECT

class UnifiedGateContractTests(unittest.TestCase):
    def test_all_eight_domains_have_explicit_names(self):
        self.assertEqual(set(GATE.DOMAINS),{
            'G01','G02','G03','G04','G05','G06','G07','G08'})

    def test_draft_style_is_never_a_hard_stop(self):
        samples=[
            ('D7','We are Lanjing Chemical again.','Hi, we can share TDS.'),
            ('first_touch','AO-168 supply','Do you use AO-168?'),
            ('first_touch','Hello','We supply HALS-944.'),
        ]
        for stage,subject,body in samples:
            with self.subTest(stage=stage,body=body):
                rows=GATE.writing_advisories(stage=stage,subject=subject,
                    body=body,risk_flags=['unconfirmed buyer demand'],
                    confidence=0.31,first_touch_opening=True,
                    repeated_referral=True)
                self.assertFalse(any(x.decision=='hard_stop' for x in rows))
                self.assertTrue(any(x.decision=='advisory' for x in rows))
        self.assertEqual(FIRST.copy_errors('AO-168 supply',
            'Our previous customer may be interested in AO-168.'),[])
        self.assertEqual(FOLLOW.same_contact_followup_copy_errors(
            "I am Alex, following up with a supply idea."),[])
        self.assertEqual(SUBJECT.cold_supplier_body_errors(
            "We'd like to purchase some AO-168."),[])

    def test_false_thread_remains_a_structural_error(self):
        self.assertTrue(FIRST.copy_errors('Re: AO-168 supply','We supply AO-168.'))

    def test_hard_fact_requires_independent_evidence_and_recovery(self):
        with self.assertRaises(ValueError):
            GATE.hard_fact('G04-GRADE','approve','Unknown grade',
                           evidence_ref='',recovery='Review product master')
        row=GATE.hard_fact('G04-GRADE','approve','Unknown grade',
                           evidence_ref='product-master:v1',
                           recovery='Confirm valid product or remove grade')
        self.assertEqual(row.decision,'hard_stop')
        self.assertEqual(GATE.serialize([row])[0]['version'],GATE.VERSION)

    def test_unregistered_rule_is_refused(self):
        with self.assertRaises(ValueError):
            GATE.Finding('X99-WRONG','approve','hard_stop','Unexpected')
