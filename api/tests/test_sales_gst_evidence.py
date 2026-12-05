import unittest
from copy import deepcopy
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from app.services.sales_gst_evidence import _summarize


def example_row():
    return {
        "id": UUID(int=1), "invoice_date": date(2026, 1, 1), "status": "POSTED",
        "subtotal": Decimal("100.00"), "gst_total": Decimal("18.00"),
        "total": Decimal("118.00"), "amount_received": Decimal("0"),
        "period_closed": False, "invoice_cash_transaction_present": False,
        "receivable_payment_present": False, "sales_voucher_link_present": False,
        "document_data": {
            "gst_registered": True, "subtotal": "100.00", "gst_total": "18.00", "total": "118.00",
            "lines": [
                {"taxable": "40.00", "cgst": "3.60", "sgst": "3.60", "igst": "0.00", "total": "47.20"},
                {"taxable": "60.00", "cgst": "5.40", "sgst": "5.40", "igst": "0.00", "total": "70.80"},
            ],
        },
    }


class SalesGstEvidenceLineTotalTests(unittest.TestCase):
    def test_exact_line_totals_with_low_decimal_precision(self):
        with localcontext() as context:
            context.prec = 3
            evidence = _summarize(example_row())
        self.assertEqual(evidence.total, Decimal("118.00"))

    def test_rejects_offsetting_line_total_mismatches(self):
        row = example_row()
        row["document_data"]["lines"][0]["total"] = "47.21"
        row["document_data"]["lines"][1]["total"] = "70.79"
        with self.assertRaises(ValueError):
            _summarize(row)

    def test_rejects_missing_or_invalid_line_total(self):
        for value in (None, "NaN", "47.201", 47.2, "-1"):
            row = deepcopy(example_row())
            if value is None:
                del row["document_data"]["lines"][0]["total"]
            else:
                row["document_data"]["lines"][0]["total"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                _summarize(row)


if __name__ == "__main__":
    unittest.main()
