"""Independent transfer checks against the runner-owned disposable database only."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_purchase_payment_gl_mixed_regression_postgres as migrations


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class AgentStockTransferOwnedPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        migrations.Migration084MixedRegressionTests.setUpClass.__func__(cls)
        try:
            global fixtures, math, valuation, InventoryService
            global reverse_transfer_with_valuation, transfer_with_valuation
            import test_inventory_valuation_transfer_postgres as fixtures
            from app.services import inventory_valuation as math
            from app.services import inventory_valuation_store as valuation
            from app.services.inventory_service import InventoryService
            from app.services.inventory_valuation_transfer import reverse_transfer_with_valuation, transfer_with_valuation
            cls.session = fixtures.TransferExperimentPostgresTests.session
            cls.payload = fixtures.TransferExperimentPostgresTests.payload
            cls.service = fixtures.TransferExperimentPostgresTests.service
        except BaseException:
            migrations.Migration084MixedRegressionTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        migrations.Migration084MixedRegressionTests.tearDownClass.__func__(cls)

    def setUp(self):
        fixtures.TransferExperimentPostgresTests.setUp(self)

    def assert_pool(self, db, product, store, quantity, value):
        stock = db.execute(text("""select quantity from stock_balances
            where company_id=:company and store_id=:store and product_id=:product
            and variant_id is null"""),
            {"company": self.company, "store": store, "product": product}).scalar_one()
        balance = valuation.get_balance(db, math.Pool(self.company, store, product))
        self.assertEqual((stock, balance["quantity"], balance["value"]),
                         (Decimal(quantity), Decimal(quantity), Decimal(value)))

    def add_second_product(self):
        product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Second item')"""),
                {"id": product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:source,:product,2),(:company,:target,:product,0)"""),
                {"company": self.company, "source": self.store_a, "target": self.store_b, "product": product})
        with self.session(self.company) as db:
            for store, qty, value, name in ((self.store_a, "2", "8", "second-a"),
                                             (self.store_b, "0", "0", "second-b")):
                valuation.post_opening(db, math.Pool(self.company, store, product),
                    valuation.Source("opening", name, "1"), date(2026, 1, 1), qty, value)
        return product

    def test_multiline_exact_roundtrip_and_duplicate_reversal(self):
        second = self.add_second_product()
        payload = self.payload()
        payload = payload.model_copy(update={"lines": payload.lines + [
            payload.lines[0].model_copy(update={"product_id": second})]})
        with self.session(self.company) as db:
            transfer = transfer_with_valuation(self.service(db), payload)
            self.assert_pool(db, self.product, self.store_a, "2", "6.67")
            self.assert_pool(db, self.product, self.store_b, "1", "3.33")
            self.assert_pool(db, second, self.store_a, "1", "4")
            self.assert_pool(db, second, self.store_b, "1", "4")
        with self.session(self.company) as db:
            reversal = reverse_transfer_with_valuation(self.service(db), transfer["id"], "Correction")
            self.assertEqual(reversal["reversal_of_transfer_id"], transfer["id"])
            for product, qty, value in ((self.product, "3", "10"), (second, "2", "8")):
                self.assert_pool(db, product, self.store_a, qty, value)
                self.assert_pool(db, product, self.store_b, "0", "0")
            self.assertEqual(db.execute(text("select count(*) from stock_movements where company_id=:company"),
                {"company": self.company}).scalar_one(), 8)
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                reverse_transfer_with_valuation(self.service(db), transfer["id"], "Again")
            self.assertEqual(error.exception.status_code, 422)

    def test_other_tenant_cannot_read_or_reverse(self):
        with self.session(self.company) as db:
            transfer = transfer_with_valuation(self.service(db), self.payload())
        with self.session(self.other) as db:
            self.assertEqual(db.execute(text("select count(*) from stock_transfers")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from stock_movements")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 0)
            with self.assertRaises(HTTPException) as error:
                reverse_transfer_with_valuation(InventoryService(db, str(self.other)), transfer["id"], "No")
            self.assertEqual(error.exception.status_code, 404)
            spoofed = object.__new__(InventoryService)
            spoofed.db, spoofed.company_id = db, str(self.company)
            with self.assertRaises(HTTPException) as error:
                reverse_transfer_with_valuation(spoofed, transfer["id"], "No")
            self.assertEqual(error.exception.status_code, 403)
        with self.session(self.company) as db:
            self.assert_pool(db, self.product, self.store_a, "2", "6.67")
            self.assert_pool(db, self.product, self.store_b, "1", "3.33")

    def test_closed_transfer_period_and_closed_reversal_period(self):
        with self.session(self.company) as db:
            db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
            with self.assertRaises(HTTPException) as error:
                transfer_with_valuation(self.service(db), self.payload())
            self.assertEqual(error.exception.status_code, 422)
            self.assert_pool(db, self.product, self.store_a, "3", "10")
            self.assert_pool(db, self.product, self.store_b, "0", "0")
            db.execute(text("update accounting_period_locks set is_active=false where company_id=:company"),
                       {"company": self.company})
            transfer = transfer_with_valuation(self.service(db), self.payload())
            db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
            with self.assertRaises(HTTPException) as error:
                reverse_transfer_with_valuation(self.service(db), transfer["id"], "Correction")
            self.assertEqual(error.exception.status_code, 422)
            self.assert_pool(db, self.product, self.store_a, "2", "6.67")
            self.assert_pool(db, self.product, self.store_b, "1", "3.33")
            self.assertIsNone(self.service(db).transfer_detail(str(transfer["id"]))["reversed_by_transfer_id"])

    def test_multiline_reversal_failure_is_atomic(self):
        second = self.add_second_product()
        payload = self.payload()
        payload = payload.model_copy(update={"lines": payload.lines + [
            payload.lines[0].model_copy(update={"product_id": second})]})
        with self.session(self.company) as db:
            transfer = transfer_with_valuation(self.service(db), payload)
        actual = valuation.reverse_request
        calls = 0

        def fail_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("injected second line failure")
            return actual(*args)

        with self.session(self.company) as db:
            with patch("app.services.inventory_valuation_transfer.valuation.reverse_request", side_effect=fail_second):
                with self.assertRaisesRegex(RuntimeError, "injected second line failure"):
                    reverse_transfer_with_valuation(self.service(db), transfer["id"], "Correction")
            self.assertEqual(calls, 2)
            for product, source_value, target_value in ((self.product, "6.67", "3.33"), (second, "4", "4")):
                self.assert_pool(db, product, self.store_a, "2" if product == self.product else "1", source_value)
                self.assert_pool(db, product, self.store_b, "1", target_value)
            self.assertEqual(db.execute(text("""select count(*) from inventory_valuation_requests
                where company_id=:company and source_type='stock_transfer_reversal'"""),
                {"company": self.company}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from stock_movements where company_id=:company"),
                {"company": self.company}).scalar_one(), 4)
            self.assertIsNone(self.service(db).transfer_detail(str(transfer["id"]))["reversed_by_transfer_id"])
