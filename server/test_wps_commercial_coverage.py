"""WPS inquiry regression: model understood the request; renderer must not lose it."""
from __future__ import annotations
import json
import sqlite3
import unittest
from unittest.mock import patch

import commercial_request_coverage_service as COVER
import email_ai_service as AIS
import quote_calculator_service as QUOTES

SOURCE = """Hello Alex. thank you for the contact.
I included in cc my colleague of purchasing department.

In this moment, we already have a current and consolidated supplier of AO
(1076, 1010, 168 in powder, and 225 and 1010 in granules). But of course we
can consider a possible alternative.
The crucial point is that all the AO have the REACH (name of OR,
registration of the molecule).

So please, what is your best offer for AO 168, 1010, 1076, powder form
(1010, also in granules), PRICE FOB and CIF Genova, Italy?

Thank you and best regards
Massimiliano Brusa
"""

PRODUCTS=["AO-168","AO-1010","AO-1076"]
AI_REPLY_WPS = (
    "Dear Buyer,\n\n"
    "Thanks for explaining your current supplier arrangement. We can be "
    "considered as an alternative for these grades. We have noted that "
    "REACH eligibility is essential and can coordinate the supporting "
    "registration details for review once the supply source is confirmed.\n\n"
    "Could you confirm the order quantity to finalize the CIF basis?\n\n"
    "Best regards,"
)


class WPSCommercialCoverageTests(unittest.TestCase):
    @staticmethod
    def quote_groups():
        return {
            "FOB": {
                "AO-168":{"price":3.05,"supplier_name":"Supplier X","history_id":64},
                "AO-1010":{"price":2.95,"supplier_name":"Supplier X","history_id":61},
                "AO-1076":{"price":2.90,"supplier_name":"Supplier X","history_id":62},
            },
            "CIF": {
                "AO-168":{"price":3.40,"supplier_name":"Supplier Y","history_id":46,"destination":"Genova"},
                "AO-1010":{"price":3.20,"supplier_name":"Supplier Y","history_id":45,"destination":"Genova"},
                "AO-1076":{"price":3.35,"supplier_name":"Supplier Y","history_id":47,"destination":"Genova"},
            },
        }

    def test_full_request_extracted_without_adding_incumbent_only_grade_225(self):
        r=COVER.request(SOURCE,PRODUCTS)
        self.assertEqual(r["incoterms"],["FOB","CIF"])
        self.assertEqual(r["destination"],"Genova, Italy")
        self.assertEqual(
            {(x["product"],x["form"]) for x in r["variants"]},
            {("AO-168","powder"),("AO-1010","powder"),
             ("AO-1076","powder"),("AO-1010","granules")})
        self.assertTrue(r["reach_required"])
        self.assertTrue(r["or_required"])
        self.assertTrue(r["registration_required"])
        self.assertTrue(r["incumbent"] and r["alternative"])
        self.assertNotIn("AO-225",r["products"])

    def test_quote_ai_business_prose_is_not_replaced_by_a_canned_template(self):
        source=("Please quote HALS-770 1 FCL and HALS-944 3 MT. "
                "Are you manufacturing or just trading? "
                "Please also send the TDS and MSDS.")
        req=COVER.request(source,["HALS-770","HALS-944"])
        self.assertTrue(req["identity_question"])
        self.assertEqual(req["requested_documents"],["TDS","SDS"])
        ai=("Dear Devang,\n\nThanks for outlining the quantities. "
            "Lanjing is a trading company working with manufacturers in China. "
            "We can coordinate the matching TDS and MSDS once verified.\n\n"
            "Could you confirm the delivery port?\n\nBest regards,")
        result=COVER.draft_with_ledger(
            {"body_text":source,"from_name":"Devang"},
            {"reply_body":ai}, {"products":["HALS-770","HALS-944"]}, {})
        body=result["reply_body"]
        self.assertTrue(body.startswith("Dear Devang,\n\nThanks for outlining"))
        self.assertIn("Lanjing is a trading company",body)
        self.assertIn("HALS-770 unspecified | FOB Qingdao: USD ____/kg",body)
        self.assertIn("HALS-944 unspecified | FOB Qingdao: USD ____/kg",body)
        self.assertLess(body.index("Product / physical form"),body.index("Best regards,"))
        self.assertNotIn("long-term working relationship",body)
        self.assertNotIn("reliable long-term cooperation",body)
        self.assertEqual(COVER.cover_errors(req,body),[])
        self.assertEqual(len(COVER.quote_rows_errors(req,body)),2)
        missing_answer=ai.replace(
            "Lanjing is a trading company working with manufacturers in China. ", ""
        ).replace("TDS and MSDS", "documents")
        self.assertTrue(any("企业身份" in x for x in COVER.cover_errors(req,missing_answer)))
        self.assertTrue(any("TDS" in x for x in COVER.cover_errors(req,missing_answer)))
        self.assertTrue(any("SDS" in x for x in COVER.cover_errors(req,missing_answer)))
        self.assertEqual(
            COVER.draft_with_ledger(
                {"body_text":source},{"reply_body":""},
                {"products":["HALS-770","HALS-944"]},{}
            )["reply_body"],""
        )

    def test_unverified_documents_are_not_presented_as_already_attached(self):
        req={"requested_documents":["TDS","SDS"]}
        self.assertEqual(
            len(COVER.requested_document_promise_errors(req,{
                "body_text":"Please find attached the TDS and MSDS.",
                "attachments_json":"[]",
            })),2)
        self.assertEqual(
            COVER.requested_document_promise_errors(req,{
                "body_text":"We can share the TDS and MSDS after verification.",
                "attachments_json":"[]",
            }),[])
        self.assertEqual(
            COVER.requested_document_promise_errors(req,{
                "body_text":"The TDS and MSDS are not attached yet; we will check them.",
                "attachments_json":"[]",
            }),[])

    def test_provider_quote_preparation_reads_two_terms_from_one_lookup(self):
        inbound={"subject":"Re: Polymer additives sourcing",
                 "body_text":SOURCE,"from_name":"Massimiliano Brusa",
                 "id":"INB-TEST"}
        n={"requested_products":PRODUCTS,"requested_actions":["quote"],
           "reply_subject":"Re: Polymer additives sourcing","reply_body":"AI suggested content"}
        groups=self.quote_groups()
        with patch.object(QUOTES,"lookup_modes",return_value={
            "ok":True,"quotes_by_term":groups,"missing_prices":[],
            "source_url":"test://quote-history","error":None}) as lookup, \
             patch.object(QUOTES,"lookup_latest") as legacy:
            # _quote_readiness does not otherwise depend on DB for null opportunity
            conn=sqlite3.connect(":memory:");conn.row_factory=sqlite3.Row
            conn.execute("CREATE TABLE tasks(id TEXT,customer_id TEXT,opportunity_id TEXT)")
            conn.execute("CREATE TABLE email_inbound(id TEXT,customer_id TEXT,task_id TEXT,event_id TEXT)")
            inbound["customer_id"]="CUS-X";inbound["task_id"]=None;inbound["event_id"]=None
            ready=AIS._quote_readiness(conn,inbound,n)
            lookup.assert_called_once_with(PRODUCTS,modes=["FOB","CIF"],destination="Genova, Italy")
            legacy.assert_not_called()
            self.assertEqual(set(ready["quotes_by_term"]),{"FOB","CIF"})
            conn.close()

    def test_source_provenance_mismatch_remains_internal_review_gap(self):
        groups=self.quote_groups()
        ready={"required":True,"products":PRODUCTS,"quotes":groups["FOB"],
               "quotes_by_term":groups,"source_url":"test://quote-history"}
        inbound={"body_text":SOURCE,"from_name":"Massimiliano Brusa",
                 "subject":"Re: Polymer additives sourcing","id":"INB-TEST"}
        normalized={"reply_subject":"Re: Polymer additives sourcing","reply_body":"AI body"}
        out=AIS._quote_draft_normalized(inbound,normalized,ready)
        authored=out["reply_body"]
        self.assertEqual(authored, "")
        self.assertTrue(out["commercial_blocking"])
        self.assertTrue(COVER.quote_blocking_questions({
            **ready,"requirements":COVER.request(SOURCE,PRODUCTS)}))
        internal=COVER.draft_with_ledger(inbound,normalized,ready,groups)
        self.assertTrue(internal["reply_body"].startswith("AI body"))
        self.assertIn("AO-1010 granules | CIF Genova, Italy: USD ____/kg",internal["reply_body"])
        self.assertFalse(internal["commercial_blocking"])
        self.assertTrue(internal["quote_supplier_mismatches"])
        self.assertEqual(len(internal["quote_missing_prices"]),8)
        self.assertTrue(COVER.public_copy_errors(internal["reply_body"]))
        self.assertNotIn("historical calculator references only",internal["reply_body"])

    def test_reach_confirmation_does_not_require_or_documents_in_customer_body(self):
        req=COVER.request(SOURCE,PRODUCTS)
        self.assertTrue(req["or_required"])
        self.assertTrue(req["registration_required"])
        data=COVER.draft_with_ledger(
            {"body_text":SOURCE,"from_name":"Massimiliano Brusa"},
            {"reply_body":AI_REPLY_WPS},{"products":PRODUCTS,"reach_human_attested":True},
            self.quote_groups())
        body=data["reply_body"].replace("USD ____/kg","USD 3.50/kg")
        self.assertEqual(COVER.cover_errors(req,body),[])
        self.assertEqual(COVER.quote_rows_errors(req,body),[])

    def test_old_fob_only_reply_is_rejected_even_when_original_email_is_quoted(self):
        conn=sqlite3.connect(":memory:");conn.row_factory=sqlite3.Row
        conn.executescript("""
        CREATE TABLE email_inbound (id TEXT PRIMARY KEY,body_text TEXT);
        CREATE TABLE email_reply_analysis (inbound_id TEXT,requested_products_json TEXT);
        """)
        conn.execute("INSERT INTO email_inbound VALUES ('INB-X',?)",(SOURCE,))
        conn.execute("INSERT INTO email_reply_analysis VALUES ('INB-X',?)",
                     (json.dumps(PRODUCTS),))
        old=("Dear Massimiliano,\n\nThank you for your inquiry.\n\n"
             "AO-168: USD 3.05/kg FOB Qingdao\n"
             "AO-1010: USD 2.95/kg FOB Qingdao\n"
             "AO-1076: USD 2.90/kg FOB Qingdao\n\n"
             "Best regards,\n"
             "------------------ Original Message ------------------\n"+SOURCE)
        row={"body_text":old,"reply_to_inbound_id":"INB-X",
             "ai_metadata_json":json.dumps({"quote_preparation_policy":"lanjing-review-first-v1"})}
        errors=COVER.approval_errors(conn,row)
        self.assertTrue(any("CIF" in e for e in errors))
        self.assertTrue(any("REACH" in e for e in errors))
        self.assertTrue(any("granules" in e for e in errors))
        self.assertTrue(any("现有供应商" in e for e in errors))
        conn.close()

    def test_partial_quote_is_never_treated_as_complete(self):
        groups=self.quote_groups()
        out=COVER.draft_with_ledger(
            {"body_text":SOURCE,"from_name":"Massimiliano Brusa"},
            {"reply_body":"AI suggests body"},
            {"products":PRODUCTS,"quotes":groups["FOB"]},groups)
        self.assertFalse(out["commercial_blocking"])
        self.assertTrue(out["reply_body"].startswith("AI suggests body"))
        self.assertIn("USD ____/kg",out["reply_body"])
        self.assertEqual(len(out["quote_evidence_candidates"]),8)
        self.assertTrue(out["quote_missing_prices"])
        self.assertTrue(out["quote_supplier_mismatches"])

    def test_blank_prices_can_be_edited_then_pass_commercial_check(self):
        groups=self.quote_groups()
        inbound={"body_text":SOURCE,"from_name":"Massimiliano Brusa"}
        out=COVER.draft_with_ledger(inbound,{"reply_body":AI_REPLY_WPS},
                                    {"products":PRODUCTS,"quotes":groups["FOB"]},groups)
        req=out["commercial_requirements"]
        self.assertEqual(len(COVER.quote_rows_errors(req,out["reply_body"])),8)
        filled=out["reply_body"].replace("USD ____/kg","USD 4.20/kg")
        self.assertEqual(COVER.quote_rows_errors(req,filled),[])
        self.assertEqual(COVER.cover_errors(req,filled),[])
        self.assertFalse(COVER.public_copy_errors(filled))

    def test_manual_fob_heading_with_individual_prices_is_accepted(self):
        """Tecnoprodukt-style editing: one FOB heading, one price per grade."""
        required={"variants":[
            {"product":"AO-B215","form":"unspecified"},
            {"product":"AO-168","form":"unspecified"}],
            "incoterms":["FOB"]}
        reply=("Dear Andrei,\n\n"
               "Please find our latest FOB Qingdao offer below:\n\n"
               "AO-B215: USD 2.90/kg\nAO-168: USD 3.05/kg\n\n"
               "Best regards,\nAlex")
        self.assertEqual(COVER.quote_rows_errors(required,reply),[])
        self.assertEqual(COVER.cover_errors(required,reply),[])

    def test_scoped_quote_does_not_accept_missing_or_zero_prices(self):
        required={"variants":[
            {"product":"AO-B215","form":"unspecified"},
            {"product":"AO-168","form":"unspecified"}],
            "incoterms":["FOB"]}
        heading="FOB Qingdao offer below:\n"
        for missing in ("USD ____/kg","USD 0.00/kg","price to confirm"):
            reply=heading+"AO-B215: USD 2.90/kg\nAO-168: "+missing+"\n"
            self.assertEqual(COVER.quote_rows_errors(required,reply),
                             ["缺少已填写的正式报价：AO-168 unspecified FOB"])
        self.assertEqual(COVER.quote_rows_errors(
            required,"AO-B215: USD 2.90/kg\nAO-168: USD 3.05/kg"),
            ["缺少已填写的正式报价：AO-B215 unspecified FOB",
             "缺少已填写的正式报价：AO-168 unspecified FOB"])

    def test_scoped_quote_rejects_wrong_term_or_a_shared_other_grade_price(self):
        required={"variants":[
            {"product":"AO-B215","form":"unspecified"},
            {"product":"AO-168","form":"unspecified"}],
            "incoterms":["FOB"]}
        wrong_term=("CIF Genova offer below:\n"
                    "AO-B215: USD 2.90/kg\nAO-168: USD 3.05/kg")
        self.assertEqual(len(COVER.quote_rows_errors(required,wrong_term)),2)
        same_line=("FOB Qingdao quotation below:\n"
                   "AO-B215: USD 2.90/kg; AO-168: USD ____/kg")
        self.assertEqual(COVER.quote_rows_errors(required,same_line),
                         ["缺少已填写的正式报价：AO-168 unspecified FOB"])

    def test_priced_grade_after_term_and_before_term_both_supported(self):
        required={"variants":[{"product":"AO-168","form":"powder"}],
                  "incoterms":["FOB"]}
        self.assertEqual(COVER.quote_rows_errors(
            required,"AO-168 powder: FOB Qingdao USD 3.05/kg"),[])
        self.assertEqual(COVER.quote_rows_errors(
            required,"AO-168 powder: USD 3.05/kg FOB Qingdao"),[])

    def test_explicit_mixed_terms_require_independent_prices(self):
        required={"variants":[{"product":"AO-168","form":"powder"}],
                  "incoterms":["FOB","CIF"]}
        complete=("FOB Qingdao quotation:\nAO-168 powder: USD 3.05/kg\n"
                  "CIF Genova quotation:\nAO-168 powder: USD 3.40/kg")
        self.assertEqual(COVER.quote_rows_errors(required,complete),[])
        incomplete=("FOB Qingdao quotation:\nAO-168 powder: USD 3.05/kg\n"
                    "CIF Genova quotation:\nAO-168 powder: USD ____/kg")
        self.assertEqual(COVER.quote_rows_errors(required,incomplete),
                         ["缺少已填写的正式报价：AO-168 powder CIF"])
        inline=("AO-168 powder | FOB Qingdao USD 3.05/kg | "
                "CIF Genova USD 3.40/kg")
        self.assertEqual(COVER.quote_rows_errors(required,inline),[])

    def test_only_reach_blocks_wps_before_price_edit(self):
        req=COVER.request(SOURCE,PRODUCTS)
        questions=COVER.quote_blocking_questions({"required":True,"requirements":req})
        self.assertEqual(len(questions),1)
        self.assertIn("REACH",questions[0]["question"])
        self.assertEqual(COVER.nonblocking_price_questions([{
            "question":"Please confirm FOB and CIF prices for AO-168 powder",
            "why_required":"No current price","answer_type":"text"
        }]),[])
        self.assertTrue(COVER.nonblocking_price_questions([{
            "question":"Confirm REACH and OR registration",
            "why_required":"Required by customer","answer_type":"text"
        }]))

    def test_editable_quote_only_clears_gate_after_all_prices_filled(self):
        req=COVER.request(SOURCE,PRODUCTS)
        draft=COVER.draft_with_ledger(
            {"body_text":SOURCE,"from_name":"Massimiliano Brusa"},
            {"reply_body":AI_REPLY_WPS},{"products":PRODUCTS},self.quote_groups())
        conn=sqlite3.connect(":memory:");conn.row_factory=sqlite3.Row
        conn.executescript("""
            CREATE TABLE email_inbound(id TEXT PRIMARY KEY,body_text TEXT);
            CREATE TABLE email_reply_analysis(inbound_id TEXT,requested_products_json TEXT);
        """)
        conn.execute("INSERT INTO email_inbound VALUES('INB-WPS',?)",(SOURCE,))
        conn.execute("INSERT INTO email_reply_analysis VALUES('INB-WPS',?)",
                     (json.dumps(PRODUCTS),))
        metadata=json.dumps({"quote_preparation_policy":"lanjing-editable-quote-v3",
            "commercial_requirements":req,
            "reach_evidence_confirmed":True,
            "quote_missing_prices":draft["quote_missing_prices"],
            "quote_supplier_mismatches":draft["quote_supplier_mismatches"]})
        row={"reply_to_inbound_id":"INB-WPS","body_text":draft["reply_body"],
             "ai_metadata_json":metadata}
        self.assertTrue(COVER.approval_errors(conn,row))
        row["body_text"]=row["body_text"].replace("USD ____/kg","USD 4.20/kg")
        self.assertEqual(COVER.approval_errors(conn,row),[])
        conn.close()

    def test_human_can_confirm_reach_without_supplying_quote_prices(self):
        req=COVER.request(SOURCE,PRODUCTS)
        answer=("问题：请确认 FOB/CIF 价格；人工回答：不确定；说明：无；"
                "问题：请确认 REACH 与 Only Representative OR 及注册号码；"
                "人工回答：文字说明；说明：manufacturer Example Supplier; "
                "Only Representative OR Example; registration 01-1234-5678-9012")
        self.assertTrue(COVER.human_quote_verified(answer,req,""))
        unknown=answer.replace("文字说明","不确定")
        self.assertFalse(COVER.human_quote_verified(unknown,req,""))

    def test_historical_disclaimer_and_internal_markers_never_approvable(self):
        phrases=[
            "For your review, the following FOB figures are historical calculator references only",
            "AO-168: USD 3.05/kg (form pending verification)",
            "These details are not yet confirmed in this draft.",
            "AO-1010: USD ____/kg CIF Genova",
        ]
        for line in phrases:
            with self.subTest(line=line):
                self.assertTrue(COVER.public_copy_errors("Dear Buyer,\\n"+line))
        self.assertFalse(COVER.public_copy_errors(
            "Dear Buyer, Thank you for considering our sourcing proposal."))

    def test_human_affirmative_reach_business_attestation_without_documents(self):
        requested=COVER.request(SOURCE,PRODUCTS)
        self.assertTrue(COVER.human_quote_verified(
            "问题：确认拟供产品REACH；人工回答：是；说明：REACH confirmed, documents later",requested,
            "Here is our competitive FOB and CIF offer for AO-168, AO-1010, AO-1076."))
        self.assertFalse(COVER.human_quote_verified(
            "人工回答：不确定；说明：供应商暂未提供",requested,
            "Here is the quotation."))

    def test_mode_selection_never_substitutes_fob_or_wrong_cif_destination(self):
        history=[{"product":"AO-168","quoteMode":"FOB","fobFinalQuote":3.05,"id":1},
                 {"product":"AO-168","quoteMode":"CIF","cifFinalQuote":3.50,
                  "destinationPort":"Hamburg","id":2}]
        with patch.object(QUOTES,"fetch_history",return_value={
            "ok":True,"history":history,"source_url":"test://quote-history"}):
            r=QUOTES.lookup_modes(["AO-168"],modes=["FOB","CIF"],
                                  destination="Genova, Italy")
        self.assertEqual(r["quotes_by_term"]["FOB"]["AO-168"]["price"],3.05)
        self.assertIsNone(r["quotes_by_term"]["CIF"]["AO-168"]["price"])
        self.assertEqual(len(r["missing_prices"]),1)


if __name__=="__main__":
    unittest.main()
