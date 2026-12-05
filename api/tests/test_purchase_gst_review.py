import csv
import hashlib
import json
import os
import unittest
from decimal import Decimal
from datetime import date
from io import StringIO
from unittest.mock import patch
from uuid import UUID

from fastapi import HTTPException
from pydantic import ValidationError

from app.schemas.purchases import PurchaseCreate, PurchasePaymentCreate, PurchaseReceiptConfirm, PurchaseOut
from app.services.commerce_stock import purchase_line_totals
from app.services.posting_service import replay_posting, request_hash
from app.services.purchases_service import PurchasesService, validate_purchase_gst_review

VENDOR = UUID("00000000-0000-0000-0000-000000000001")


def purchase(review=None):
    return PurchaseCreate(vendor_party_id=VENDOR, bill_number="SUP-1001", lines=[
        {"description": "Item", "quantity": "1", "rate": "100", "gst_rate": "18"},
    ], gst_review=review)


class PurchaseGstReviewTests(unittest.TestCase):
    def setUp(self):
        flag = patch.dict(os.environ, {"TENALI_PURCHASE_GST_REVIEW_ENABLED": "true"})
        flag.start()
        self.addCleanup(flag.stop)

    def test_explicit_components_match_calculated_amount_exactly(self):
        for treatment in ("recoverable_input_tax", "nonrecoverable_cost"):
            p = purchase({"treatment": treatment, "cgst": "9.01", "sgst": "8.99", "igst": "0"})
            purchase_line_totals(p)
            validate_purchase_gst_review(p)
            self.assertEqual(p.gst_total, Decimal("18.00"))
            self.assertEqual(p.gst_review.model_dump(mode="json")["cgst"], "9.01")

    def test_disallows_mismatched_unknown_and_invalid_components(self):
        p = purchase({"treatment": "recoverable_input_tax", "cgst": "9", "sgst": "8.99", "igst": "0"})
        purchase_line_totals(p)
        with self.assertRaises(HTTPException) as error:
            validate_purchase_gst_review(p)
        self.assertEqual(error.exception.status_code, 422)
        for review in (
            {"treatment": "unknown", "cgst": "0", "sgst": "0", "igst": "18"},
            {"treatment": "recoverable_input_tax", "cgst": "-1", "sgst": "0", "igst": "19"},
            {"treatment": "recoverable_input_tax", "cgst": "0.001", "sgst": "0", "igst": "18"},
            {"treatment": "recoverable_input_tax", "cgst": "0", "sgst": "0"},
            {"treatment": "recoverable_input_tax", "cgst": "0", "sgst": "0", "igst": "18", "cess": "0"},
        ):
            with self.subTest(review=review), self.assertRaises(ValidationError):
                purchase(review)

    def test_zero_gst_is_not_classified(self):
        p = PurchaseCreate(vendor_party_id=VENDOR, subtotal="100", gst_total="0",
                           gst_review={"treatment": "nonrecoverable_cost", "cgst": "0", "sgst": "0", "igst": "0"})
        with self.assertRaises(HTTPException):
            validate_purchase_gst_review(p)

    def test_unclassified_payload_preserves_legacy_hash(self):
        p = purchase()
        data = p.model_dump(mode="json")
        self.assertNotIn("gst_review", data)
        legacy = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(request_hash(p), hashlib.sha256(legacy.encode()).hexdigest())
        classified = purchase({"treatment": "nonrecoverable_cost", "cgst": "0", "sgst": "0", "igst": "18"})
        self.assertNotEqual(request_hash(p), request_hash(classified))

    def test_retry_replays_same_review_and_rejects_changed_review(self):
        p = purchase({"treatment": "nonrecoverable_cost", "cgst": "0", "sgst": "0", "igst": "18"})
        class Result:
            def mappings(self):
                return self
            def first(self):
                return {"payload_hash": request_hash(p), "response": {"id": "original"}}
        class DB:
            def execute(self, query, params):
                return Result()
        p.idempotency_key = "retry-key"
        self.assertEqual(replay_posting(DB(), "company", "purchase", p), {"id": "original"})
        changed = p.model_copy(deep=True)
        changed.gst_review.treatment = "recoverable_input_tax"
        with self.assertRaises(HTTPException) as error:
            replay_posting(DB(), "company", "purchase", changed)
        self.assertEqual(error.exception.status_code, 409)

    def test_create_persists_exact_review_and_rejects_mismatch_before_insert(self):
        class Result:
            def __init__(self, value):
                self.value = value
            def mappings(self):
                return self
            def first(self):
                return self.value
            def scalar_one_or_none(self):
                return self.value
        class DB:
            def __init__(self):
                self.inserted = None
            def execute(self, query, params):
                sql = str(query)
                if "pg_advisory_xact_lock" in sql or "p.bill_number, chr(32)" in sql:
                    return Result(None)
                if "from parties" in sql and "is_active = true" in sql:
                    return Result({"id": VENDOR, "legal_name": "Vendor", "party_type": "vendor"})
                if "insert into purchases" in sql:
                    self.inserted = params
                    return Result({"id": "purchase", "gst_review": json.loads(params["gst_review"])})
                if "from purchases p" in sql:
                    return Result({"id": "purchase", "gst_review": json.loads(self.inserted["gst_review"])})
                raise AssertionError(sql)
        db = DB()
        service = PurchasesService(db)
        p = PurchaseCreate(vendor_party_id=VENDOR, bill_number="SUP-1001", subtotal="100", gst_total="18", gst_review={
            "treatment": "nonrecoverable_cost", "cgst": "9.01", "sgst": "8.99", "igst": "0",
        })
        with patch.object(service, "_ensure_tables"), patch.object(service, "_sync_purchase_payment_summary"), \
             patch("app.services.purchases_service.replay_posting", return_value=None), \
             patch("app.services.purchases_service.policy_for_purchase", return_value=None), \
             patch("app.services.purchases_service.lock_period_for_write"), \
             patch("app.services.purchases_service.stock_store", return_value={"id": "store", "code": "S"}), \
             patch("app.services.purchases_service.assert_period_open"), \
             patch("app.services.purchases_service.next_document_number", return_value="P1"), \
             patch("app.services.purchases_service.DocumentsService"), \
             patch("app.services.purchases_service.finish_posting"):
            result = service.create_purchase("company", p, commit=False)
            self.assertEqual(result["gst_review"]["cgst"], "9.01")
            self.assertEqual(json.loads(db.inserted["gst_review"])["treatment"], "nonrecoverable_cost")
            db.inserted = None
            p.gst_review.cgst = Decimal("9.00")
            with self.assertRaises(HTTPException):
                service.create_purchase("company", p, commit=False)
            self.assertIsNone(db.inserted)

    def test_register_uses_explicit_components_not_state_guess(self):
        class Result:
            def __init__(self, value):
                self.value = value
            def scalar_one_or_none(self):
                return self.value
            def scalar(self):
                return None
            def mappings(self):
                return self
            def all(self):
                return self.value

        class DB:
            info = {}
            def execute(self, query, params):
                if "select gst_number from companies" in str(query):
                    return Result("33COMPANY")
                return Result([{
                    "bill_number": "B1", "purchase_date": "2026-01-01", "vendor_name": "Vendor",
                    "vendor_gst": "33VENDOR", "subtotal": Decimal("100"), "gst_total": Decimal("18"),
                    "gst_review": {"treatment": "recoverable_input_tax", "cgst": "1.01", "sgst": "2.99", "igst": "14.00"},
                    "total": Decimal("118"), "amount_paid": Decimal("0"), "balance_amount": Decimal("118"),
                    "payment_status": "UNPAID", "reference": None, "status": "CANCELLED", "cancelled_at": "2026-01-02",
                }])

        service = PurchasesService(DB())
        with patch.object(service, "_ensure_tables"):
            rows = list(csv.DictReader(StringIO(service.export_purchase_register_csv("company", all_dates=True))))
        self.assertEqual((rows[0]["cgst"], rows[0]["sgst"], rows[0]["igst"]), ("1.01", "2.99", "14.00"))
        self.assertEqual(rows[0]["supply_type"], "USER_ENTERED_COMPONENTS")
        self.assertEqual(rows[0]["document_status"], "CANCELLED")

        class MixedDB(DB):
            def execute(self, query, params):
                result = super().execute(query, params)
                if "select gst_number from companies" not in str(query):
                    entered = result.value[0]
                    result.value.append({**entered, "bill_number": "B2", "gst_review": None})
                return result

        mixed = PurchasesService(MixedDB())
        with patch.object(mixed, "_ensure_tables"):
            rows = list(csv.DictReader(StringIO(mixed.export_purchase_register_csv(
                "company", all_dates=True, entered_gst_only=True))))
            default_rows = list(csv.DictReader(StringIO(mixed.export_purchase_register_csv("company", all_dates=True))))
        self.assertEqual((rows[0]["cgst"], rows[0]["sgst"], rows[0]["igst"]), ("1.01", "2.99", "14.00"))
        self.assertEqual(rows[0]["gst_treatment"], "recoverable_input_tax")
        self.assertEqual((rows[1]["supply_type"], rows[1]["cgst"], rows[1]["sgst"], rows[1]["igst"]),
                         ("UNCLASSIFIED", "", "", ""))
        self.assertEqual(rows[1]["gst_treatment"], "")
        self.assertNotIn("gst_treatment", default_rows[0])
        self.assertEqual((default_rows[1]["supply_type"], default_rows[1]["cgst"], default_rows[1]["sgst"]),
                         ("INTRA_STATE", "9.00", "9.00"))
        mixed.gst_review_enabled = False
        with patch.object(mixed, "_ensure_tables"), self.assertRaises(HTTPException) as error:
            mixed.export_purchase_register_csv("company", all_dates=True, entered_gst_only=True)
        self.assertEqual(error.exception.status_code, 503)

    def test_register_rejects_bad_stored_review_and_rounds_legacy_odd_paise(self):
        class Result:
            def __init__(self, value):
                self.value = value
            def scalar_one_or_none(self):
                return "33COMPANY"
            def mappings(self):
                return self
            def all(self):
                return [self.value]

        class DB:
            info = {}
            def __init__(self, review, gst):
                self.row = {
                    "bill_number": "B1", "purchase_date": "2026-01-01", "vendor_name": "Vendor",
                    "vendor_gst": "33VENDOR", "subtotal": Decimal("100"), "gst_total": Decimal(gst),
                    "gst_review": review, "total": Decimal("118"), "amount_paid": Decimal("0"),
                    "balance_amount": Decimal("118"), "payment_status": "UNPAID", "reference": None,
                    "status": "POSTED", "cancelled_at": None,
                }
            def execute(self, query, params):
                return Result(self.row)

        reviews = (
            {}, {"treatment": "nonrecoverable_cost", "cgst": "9", "sgst": "8", "igst": "0"},
            {"treatment": "nonrecoverable_cost", "cgst": "-1", "sgst": "19", "igst": "0"},
            {"treatment": "nonrecoverable_cost", "cgst": "NaN", "sgst": "9", "igst": "0"},
        )
        for review in reviews:
            service = PurchasesService(DB(review, "18"))
            with self.subTest(review=review), patch.object(service, "_ensure_tables"):
                with self.assertRaises(HTTPException) as error:
                    service.export_purchase_register_csv("company", all_dates=True)
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn("B1", error.exception.detail)
        service = PurchasesService(DB(None, "0.05"))
        with patch.object(service, "_ensure_tables"):
            [row] = list(csv.DictReader(StringIO(service.export_purchase_register_csv("company", all_dates=True))))
        self.assertEqual((row["cgst"], row["sgst"]), ("0.03", "0.02"))


class PurchaseGstDisabledTests(unittest.TestCase):
    def setUp(self):
        flag = patch.dict(os.environ, {}, clear=True)
        flag.start()
        self.addCleanup(flag.stop)

    def test_default_off_rejects_review_before_database_or_replay(self):
        class DB:
            def execute(self, *args):
                raise AssertionError("Disabled review must be rejected before accessing the database")
        p = purchase({"treatment": "nonrecoverable_cost", "cgst": "0", "sgst": "0", "igst": "18"})
        with self.assertRaises(HTTPException) as error:
            PurchasesService(DB()).create_purchase("company", p)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("disabled", error.exception.detail)

    def test_legacy_paths_never_reference_unmigrated_column(self):
        row = {
            "id": VENDOR, "company_id": VENDOR, "vendor_party_id": VENDOR, "vendor_name": "Vendor",
            "legal_name": "Vendor", "purchase_date": date(2026, 1, 1), "bill_number": "B1",
            "subtotal": Decimal("100"), "gst_total": Decimal("18"), "total": Decimal("118"),
            "amount_paid": Decimal("0"), "balance_amount": Decimal("118"), "payment_status": "UNPAID",
            "receipt_type": "SERVICE", "receipt_status": "PENDING", "status": "POSTED",
            "store_id": VENDOR, "line_items": [], "reference": None, "cancelled_at": None,
            "vendor_gst": "33VENDOR", "created_at": "2026-01-01T00:00:00Z", "due_date": None,
        }
        class Result:
            def __init__(self, value):
                self.value = value
            def mappings(self):
                return self
            def first(self):
                return self.value
            def one(self):
                if self.value is None:
                    raise AssertionError("Expected one row")
                return self.value
            def all(self):
                return [self.value]
            def scalar_one_or_none(self):
                return self.value
            def scalar(self):
                return None
        class DB:
            info = {"tenali_managed_schema": True}
            def __init__(self):
                self.statements = []
            def execute(self, query, params=None):
                sql = str(query)
                self.statements.append(sql)
                assert "gst_review" not in sql, sql
                assert not params or "gst_review" not in params
                assert not any(word in sql.lower() for word in ("alter table", "create table"))
                if "from purchase_payments" in sql and "from purchases p" not in sql:
                    return Result(None)
                if "pg_advisory_xact_lock" in sql or "p.bill_number, chr(32)" in sql:
                    return Result(None)
                if "select gst_number from companies" in sql:
                    return Result("33COMPANY")
                if "from accounts" in sql:
                    return Result(VENDOR)
                return Result(row.copy())
        db = DB()
        service = PurchasesService(db)
        self.assertFalse(service.gst_review_enabled)
        with patch.object(service, "_sync_purchase_payment_summary"), \
             patch("app.services.purchases_service.replay_posting", return_value=None), \
             patch("app.services.purchases_service.policy_for_purchase", return_value=None), \
             patch("app.services.purchases_service.lock_period_for_write"), \
             patch("app.services.purchases_service.stock_store", return_value={"id": VENDOR, "code": "S"}), \
             patch("app.services.purchases_service.assert_period_open"), \
             patch("app.services.purchases_service.next_document_number", return_value="P1"), \
             patch("app.services.purchases_service.DocumentsService"), \
             patch("app.services.purchases_service.finish_posting"), \
             patch("app.services.purchases_service.purchase_payment_totals", return_value=(Decimal("0"), Decimal("0"))):
            created = service.create_purchase(str(VENDOR), PurchaseCreate(vendor_party_id=VENDOR, bill_number="SUP-1001", subtotal="100", gst_total="18"), commit=False)
            self.assertNotIn("gst_review", created)
            self.assertNotIn("gst_review", PurchaseOut(**created).model_dump(mode="json"))
            listed = service.list_purchases(str(VENDOR))
            self.assertNotIn("gst_review", listed["items"][0])
            service.add_purchase_payment(str(VENDOR), str(VENDOR), PurchasePaymentCreate(
                amount="1", account_id=VENDOR, payment_mode="bank", idempotency_key="legacy-key"), commit=False)
            service.confirm_purchase_receipt(str(VENDOR), str(VENDOR), PurchaseReceiptConfirm(), commit=False)
            register = list(csv.DictReader(StringIO(service.export_purchase_register_csv(str(VENDOR), all_dates=True))))
            self.assertEqual((register[0]["cgst"], register[0]["sgst"], register[0]["igst"]), ("9.00", "9.00", "0.00"))
            self.assertEqual(register[0]["supply_type"], "INTRA_STATE")
            service.export_ap_aging_csv(str(VENDOR))
        self.assertTrue(any("insert into purchases" in sql for sql in db.statements))

    def test_only_explicit_true_enables_the_feature(self):
        for value in ("", "false", "1", "True", "true"):
            with patch.dict(os.environ, {"TENALI_PURCHASE_GST_REVIEW_ENABLED": value}):
                self.assertEqual(PurchasesService(None).gst_review_enabled, value == "true")

    def test_unmanaged_legacy_setup_does_not_create_review_column(self):
        class DB:
            def __init__(self):
                self.statements = []
            def execute(self, query):
                self.statements.append(str(query))
        db = DB()
        with patch("app.services.purchases_service.managed_schema", return_value=False):
            PurchasesService(db)._ensure_tables()
        self.assertTrue(db.statements)
        self.assertTrue(all("gst_review" not in sql for sql in db.statements))

    def test_disabled_legacy_retry_preserves_original_request_hash(self):
        p = purchase()
        p.idempotency_key = "legacy-key"
        legacy = p.model_dump(mode="json")
        self.assertNotIn("gst_review", legacy)
        original_hash = hashlib.sha256(json.dumps(legacy, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        class Result:
            def mappings(self):
                return self
            def scalar(self):
                return None
            def first(self):
                return {"payload_hash": original_hash, "response": {"id": "legacy"}}
        class DB:
            info = {"tenali_managed_schema": True}
            def execute(self, query, params=None):
                assert "gst_review" not in str(query)
                return Result()
        with patch("app.services.purchases_service.lock_period_for_write"), \
             patch("app.services.purchases_service.policy_for_purchase", return_value=None):
            self.assertEqual(PurchasesService(DB()).create_purchase("company", p), {"id": "legacy"})


if __name__ == "__main__":
    unittest.main()
