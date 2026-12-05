"""Purchase-payment retry tests on a disposable, verified PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import os
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_mixed_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PurchasePaymentRetryPostgresTests(unittest.TestCase):
    session = support.MixedGLPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.MixedGLPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.MixedGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.MixedGLPostgresTests.setUp(self)
        self.other_owner, self.other_bank, self.purchase = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.other})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Test owner','test')"""),
                {"id": self.other_owner, "company": self.other, "email": f"{self.other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": self.other_owner})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": self.other_bank, "company": self.other})
            conn.execute(text("""insert into purchases(id,company_id,vendor_party_id,purchase_date,subtotal,total)
                values(:id,:company,:party,'2026-01-01',100,100)"""),
                {"id": self.purchase, "company": self.other, "party": self.other_party})

    def payload(self, **changes):
        from app.schemas.purchases import PurchasePaymentCreate
        values = {"amount": Decimal("100"), "account_id": self.other_bank, "payment_mode": "bank",
                  "payment_date": date(2026, 1, 2), "idempotency_key": "vendor-payment-retry"}
        values.update(changes)
        return PurchasePaymentCreate(**values)

    def pay(self, payload):
        from app.services.purchases_service import PurchasesService
        with self.session(self.other, self.other_owner) as db:
            return PurchasesService(db).add_purchase_payment(
                str(self.purchase), str(self.other), payload, commit=False)

    def test_completed_and_concurrent_retries_do_not_post_twice(self):
        gate = Barrier(2, timeout=15)
        def submit(_):
            gate.wait()
            return self.pay(self.payload())
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        self.assertEqual(str(results[0]["id"]), str(results[1]["id"]))
        self.assertEqual(Decimal(str(self.pay(self.payload())["amount_paid"])), Decimal("100"))
        with self.session(self.other, self.other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from purchase_payments")).scalar_one(), 1)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 1)

    def test_changed_request_and_reversed_payment_do_not_replay(self):
        from app.schemas.accounts import TransactionReverseCreate
        self.pay(self.payload())
        with self.assertRaises(HTTPException) as error:
            self.pay(self.payload(amount=Decimal("90")))
        self.assertEqual(error.exception.status_code, 409)
        with self.session(self.other, self.other_owner) as db:
            transaction = db.execute(text("select id from account_transactions where source_type='purchase_payment'")).scalar_one()
            self.AccountsService(db).reverse_transaction(str(transaction), str(self.other),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.assertRaises(HTTPException) as error:
            self.pay(self.payload())
        self.assertEqual(error.exception.status_code, 409)

    def test_retry_rejects_inconsistent_cash_movement(self):
        self.pay(self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("""update account_transactions set amount=99
                where company_id=:company and source_type='purchase_payment'"""), {"company": self.other})
        with self.assertRaises(HTTPException) as error:
            self.pay(self.payload())
        self.assertEqual(error.exception.status_code, 409)

    def test_retry_rejects_changed_payment_reference(self):
        payload = self.payload(reference="bank-reference")
        self.pay(payload)
        with self.engine.begin() as conn:
            conn.execute(text("""update account_transactions set reference='different'
                where company_id=:company and source_type='purchase_payment'"""), {"company": self.other})
        with self.assertRaises(HTTPException) as error:
            self.pay(payload)
        self.assertEqual(error.exception.status_code, 409)

    def test_retry_rejects_changed_payment_mode(self):
        payload = self.payload()
        self.pay(payload)
        with self.engine.begin() as conn:
            conn.execute(text("""update account_transactions set payment_mode='cash'
                where company_id=:company and source_type='purchase_payment'"""), {"company": self.other})
        with self.assertRaises(HTTPException) as error:
            self.pay(payload)
        self.assertEqual(error.exception.status_code, 409)

    def test_retry_record_failure_rolls_back_everything(self):
        with patch("app.services.purchases_service.finish_posting", side_effect=RuntimeError("test rollback")):
            with self.assertRaisesRegex(RuntimeError, "test rollback"):
                self.pay(self.payload())
        with self.session(self.other, self.other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from purchase_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase}).scalar_one(), 0)

    def test_default_date_retry_preserves_original_response(self):
        payload = self.payload(amount=Decimal("30"), payment_date=None)
        with patch("app.services.purchases_service.date") as clock:
            clock.today.return_value = date(2026, 1, 2)
            first = self.pay(payload)
            clock.today.return_value = date(2026, 1, 3)
            self.pay(self.payload(amount=Decimal("10"), idempotency_key="second-payment"))
            replay = self.pay(payload)
        self.assertEqual(Decimal(str(first["amount_paid"])), Decimal("30"))
        self.assertEqual(Decimal(str(replay["amount_paid"])), Decimal("30"))
        with self.assertRaises(HTTPException) as error:
            self.pay(self.payload(amount=Decimal("30"), payment_date=date(2026, 1, 2)))
        self.assertEqual(error.exception.status_code, 409)

    def test_legacy_payment_without_retry_record_still_conflicts(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into purchase_payments
                (company_id,purchase_id,account_id,amount,payment_mode,payment_date,idempotency_key)
                values(:company,:purchase,:account,10,'bank','2026-01-02','vendor-payment-retry')"""),
                {"company": self.other, "purchase": self.purchase, "account": self.other_bank})
        with self.assertRaises(HTTPException) as error:
            self.pay(self.payload(amount=Decimal("10")))
        self.assertEqual(error.exception.status_code, 409)

    def test_same_key_on_different_purchases_cannot_post_twice(self):
        from app.services.purchases_service import PurchasesService
        other_purchase = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into purchases(id,company_id,vendor_party_id,purchase_date,subtotal,total)
                values(:id,:company,:party,'2026-01-01',100,100)"""),
                {"id": other_purchase, "company": self.other, "party": self.other_party})
        gate = Barrier(2, timeout=15)
        def submit(purchase):
            gate.wait()
            try:
                with self.session(self.other, self.other_owner) as db:
                    PurchasesService(db).add_purchase_payment(str(purchase), str(self.other), self.payload(), commit=False)
                return 201
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, (self.purchase, other_purchase))), [201, 409])
        with self.session(self.other, self.other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from purchase_payments")).scalar_one(), 1)
