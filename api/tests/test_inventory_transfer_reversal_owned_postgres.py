"""Unwired stock/valuation reversal tests on the runner-owned disposable cluster."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal
import os
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_purchase_payment_gl_mixed_regression_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryTransferReversalPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        support.Migration084MixedRegressionTests.setUpClass.__func__(cls)
        try:
            import test_inventory_valuation_transfer_postgres as experiment

            cls.experiment = experiment.TransferExperimentPostgresTests
            cls.session = cls.experiment.session
            cls.payload = cls.experiment.payload
            cls.service = cls.experiment.service
            cls.assert_state = cls.experiment.assert_state
            from app.services.inventory_valuation_transfer import reverse_transfer_with_valuation, transfer_with_valuation
            cls.transfer = staticmethod(transfer_with_valuation)
            cls.reverse = staticmethod(reverse_transfer_with_valuation)
        except BaseException:
            support.Migration084MixedRegressionTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.Migration084MixedRegressionTests.tearDownClass.__func__(cls)

    def setUp(self):
        self.experiment.setUp(self)

    def test_exact_reversal_restores_stock_and_original_value(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        with self.session(self.company) as db:
            reversal = self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(reversal["reversal_of_transfer_id"], original["id"])
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 4)
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 422)
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(reversal["id"]), "Reverse reversal")
            self.assertEqual(error.exception.status_code, 422)

    def test_outer_transaction_rollback_restores_unreversed_transfer(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        with self.session(self.company) as db:
            self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 4)
            db.rollback()
        with self.session(self.company) as db:
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)
            self.assertIsNone(self.service(db).transfer_detail(str(original["id"]))["reversed_by_transfer_id"])
            self.reverse(self.service(db), str(original["id"]), "Correct transfer")

    def test_failed_valuation_rolls_back_stock_reversal(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        with self.session(self.company) as db:
            with patch("app.services.inventory_valuation_transfer.valuation.reverse_request",
                       side_effect=RuntimeError("valuation failed")):
                with self.assertRaisesRegex(RuntimeError, "valuation failed"):
                    self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)
            self.assertIsNone(self.service(db).transfer_detail(str(original["id"]))["reversed_by_transfer_id"])
        with self.session(self.company) as db:
            self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 4)

    def test_later_valuation_prevents_reversal_without_partial_stock_change(self):
        from app.services import inventory_valuation_store as valuation

        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
            valuation.post_receipt(db, self.pool_b, valuation.Source("test_receipt", "later", "1"),
                                   date(2026, 1, 3), "1", "5")
            db.execute(text("""update stock_balances set quantity=quantity+1
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.store_b, "product": self.product})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 422)
            self.assert_state(db, (Decimal("2"), Decimal("2")), (Decimal("6.67"), Decimal("8.33")), 2)
            self.assertIsNone(self.service(db).transfer_detail(str(original["id"]))["reversed_by_transfer_id"])

    def test_concurrent_reversal_cannot_reverse_twice(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        started = Event()
        def reverse_again():
            with self.session(self.company) as db:
                started.set()
                return self.reverse(self.service(db), str(original["id"]), "Again")
        with self.session(self.company) as first:
            self.reverse(self.service(first), str(original["id"]), "First reversal")
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(reverse_again)
                try:
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.25)
                finally:
                    first.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session(self.company) as db:
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 4)

    def test_closed_period_and_legacy_transfer_fail_without_reversal(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
            db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 422)
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)

    def test_missing_valuation_evidence_cannot_be_backfilled_by_reversal(self):
        with self.session(self.company) as db:
            original = self.service(db).transfer_stock(self.payload(), commit=False)
            db.execute(text("""update stock_balances set quantity=case when store_id=:source then 3 else 0 end
                where company_id=:company and product_id=:product and store_id in (:source,:target)"""),
                {"company": self.company, "product": self.product, "source": self.store_a, "target": self.store_b})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 409)
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 2)
            self.assertIsNone(self.service(db).transfer_detail(str(original["id"]))["reversed_by_transfer_id"])
            self.assertEqual(db.execute(text("""select count(*) from inventory_valuation_requests
                where company_id=:company and source_type='stock_transfer'"""),
                {"company": self.company}).scalar_one(), 0)

    def test_inconsistent_original_stock_movement_prevents_reversal(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("""update stock_movements set quantity=2
                where company_id=:company and reference_type='stock_transfer'
                  and reference_id=:transfer and movement_type='TRANSFER_OUT'"""),
                {"company": self.company, "transfer": original["id"]})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 409)
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)

    def test_other_tenant_and_restricted_store_cannot_reverse(self):
        from app.services.inventory_service import InventoryService

        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        with self.session(self.other) as db:
            service = object.__new__(InventoryService)
            service.db, service.company_id = db, str(self.company)
            with self.assertRaises(HTTPException) as error:
                self.reverse(service, str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 403)
        with self.session(self.company) as db:
            db.info["tenant_context"].update(role="staff", store_ids=[str(self.store_a)])
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 403)
        with self.session(self.company) as db:
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)

    def test_invalid_transfer_id_is_rejected(self):
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), "not-a-uuid", "Correct transfer")
            self.assertEqual(error.exception.status_code, 422)
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 0)

    def test_transfer_retry_rejects_changed_original_document(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("update stock_transfers set notes='changed' where id=:id"), {"id": original["id"]})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.transfer(self.service(db), self.payload())
            self.assertEqual(error.exception.status_code, 409)

    def test_transfer_retry_rejects_changed_stock_movement(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("""update stock_movements set quantity=2 where company_id=:company
                and reference_type='stock_transfer' and reference_id=:id and movement_type='TRANSFER_OUT'"""),
                {"company": self.company, "id": original["id"]})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.transfer(self.service(db), self.payload())
            self.assertEqual(error.exception.status_code, 409)

    def test_transfer_retry_rejects_current_stock_valuation_mismatch(self):
        with self.session(self.company) as db:
            self.transfer(self.service(db), self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("""update stock_balances set quantity=quantity+1
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.store_b, "product": self.product})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException) as error:
                self.transfer(self.service(db), self.payload())
            self.assertEqual(error.exception.status_code, 409)

    def test_transfer_retry_after_later_valued_activity_returns_original(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
            self.transfer(self.service(db), self.payload(key="transfer-next-key"))
        with self.session(self.company) as db:
            replay = self.transfer(self.service(db), self.payload())
            self.assertEqual(str(replay["id"]), str(original["id"]))
            self.assert_state(db, (Decimal("1"), Decimal("2")), (Decimal("3.33"), Decimal("6.67")), 4)

    def test_transfer_retry_with_default_date_returns_original(self):
        payload = self.payload().model_copy(update={"transfer_date": None})
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), payload)
        with self.session(self.company) as db:
            replay = self.transfer(self.service(db), payload)
            self.assertEqual(str(replay["id"]), str(original["id"]))
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)

    def test_transfer_retry_after_period_close_and_reversal_returns_original(self):
        with self.session(self.company) as db:
            original = self.transfer(self.service(db), self.payload())
            self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
        with self.session(self.company) as db:
            replay = self.transfer(self.service(db), self.payload())
            self.assertEqual(str(replay["id"]), str(original["id"]))
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 4)

    def test_concurrent_transfer_retry_writes_only_once(self):
        self.experiment.test_concurrent_replay_waits_and_writes_only_once(self)

    def test_concurrent_transfer_retry_after_rollback_posts_once(self):
        self.experiment.test_concurrent_retry_after_rollback_posts_once(self)

    def test_multiline_failure_rolls_back_all_reversal_legs(self):
        from app.services import inventory_valuation as math
        from app.services import inventory_valuation_store as valuation

        product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Second item')"""),
                {"id": product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:source,:product,2),(:company,:target,:product,0)"""),
                {"company": self.company, "source": self.store_a, "target": self.store_b, "product": product})
        with self.session(self.company) as db:
            for pool, quantity, value, name in (
                (math.Pool(self.company, self.store_a, product), "2", "8", "second-source"),
                (math.Pool(self.company, self.store_b, product), "0", "0", "second-target"),
            ):
                valuation.post_opening(db, pool, valuation.Source("opening", name, "1"),
                                       date(2026, 1, 1), quantity, value)
            payload = self.payload()
            payload = payload.model_copy(update={"lines": payload.lines + [
                payload.lines[0].model_copy(update={"product_id": product})]})
            original = self.transfer(self.service(db), payload)
        actual_reverse, calls = valuation.reverse_request, 0
        def fail_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("second reversal failed")
            return actual_reverse(*args)
        with self.session(self.company) as db:
            with patch("app.services.inventory_valuation_transfer.valuation.reverse_request", side_effect=fail_second):
                with self.assertRaisesRegex(RuntimeError, "second reversal failed"):
                    self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(calls, 2)
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 4)
            self.assertEqual(db.execute(text("""select count(*) from inventory_valuation_requests
                where company_id=:company and source_type='stock_transfer_reversal'"""),
                {"company": self.company}).scalar_one(), 0)
            self.assertIsNone(self.service(db).transfer_detail(str(original["id"]))["reversed_by_transfer_id"])
            self.assertEqual([valuation.get_balance(db, math.Pool(self.company, store, product))["value"]
                              for store in (self.store_a, self.store_b)], [Decimal("4"), Decimal("4")])
        with self.session(self.company) as db:
            savepoint = db.begin_nested()
            db.execute(text("""update stock_transfers set lines=jsonb_build_array(lines->0)
                where company_id=:company and id=:transfer"""),
                {"company": self.company, "transfer": original["id"]})
            with self.assertRaises(HTTPException) as error:
                self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assertEqual(error.exception.status_code, 409)
            savepoint.rollback()
            self.reverse(self.service(db), str(original["id"]), "Correct transfer")
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 8)
            self.assertEqual([valuation.get_balance(db, math.Pool(self.company, store, product))["value"]
                              for store in (self.store_a, self.store_b)], [Decimal("8"), Decimal("0")])
