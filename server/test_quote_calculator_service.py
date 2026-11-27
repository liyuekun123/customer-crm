import unittest
from unittest.mock import patch

import quote_calculator_service as QCS


class QuoteCalculatorServiceTests(unittest.TestCase):
    def test_default_prefers_latest_fob_over_newer_cif(self):
        history = [
            {
                "id": 2, "product": "AO-1010", "quoteMode": "CIF",
                "finalQuote": 3.20, "cifFinalQuote": 3.20,
                "fobFinalQuote": 2.90, "destinationPort": "Genova",
            },
            {
                "id": 1, "product": "AO-1010", "quoteMode": "FOB",
                "finalQuote": 2.95, "fobFinalQuote": 2.95,
            },
        ]
        out = QCS.select_latest(history, ["ao – 1010"])
        self.assertEqual(out["quotes"]["ao – 1010"]["price"], 2.95)
        self.assertEqual(out["quotes"]["ao – 1010"]["quote_mode"], "FOB")

    def test_explicit_cif_prefers_cif_and_keeps_destination(self):
        history = [
            {
                "id": 2, "product": "AO-1010", "quoteMode": "CIF",
                "finalQuote": 3.20, "cifFinalQuote": 3.20,
                "destinationPort": "Genova",
            },
            {
                "id": 1, "product": "AO-1010", "quoteMode": "FOB",
                "finalQuote": 2.95, "fobFinalQuote": 2.95,
            },
        ]
        out = QCS.select_latest(
            history, ["AO-1010"], request_text="Please quote CIF."
        )
        quote = out["quotes"]["AO-1010"]
        self.assertEqual(quote["price"], 3.20)
        self.assertEqual(quote["quote_mode"], "CIF")
        self.assertEqual(quote["destination"], "Genova")

    def test_explicit_cif_does_not_relabel_fob_history(self):
        history = [
            {
                "id": 1, "product": "AO-1010", "quoteMode": "FOB",
                "finalQuote": 2.95, "fobFinalQuote": 2.95,
            },
        ]
        out = QCS.select_latest(
            history, ["AO-1010"], request_text="Please quote CIF Busan."
        )
        self.assertEqual(out["missing_prices"], ["AO-1010"])
        self.assertIsNone(out["quotes"]["AO-1010"]["price"])

    def test_missing_product_is_blank_not_invented(self):
        out = QCS.select_latest([], ["UV-P"])
        self.assertEqual(out["missing_prices"], ["UV-P"])
        self.assertIsNone(out["quotes"]["UV-P"]["price"])

    def test_fetch_failure_degrades_to_blank_prices(self):
        with patch.object(
            QCS, "fetch_history",
            return_value={
                "ok": False, "history": [], "source_url": QCS.HISTORY_URL,
                "error": "temporary failure",
            },
        ):
            out = QCS.lookup_latest(["AO-168"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["missing_prices"], ["AO-168"])
        self.assertIsNone(out["quotes"]["AO-168"]["price"])


if __name__ == "__main__":
    unittest.main()
