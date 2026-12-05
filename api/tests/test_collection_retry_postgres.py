"""Collection retry behavior on the runner-owned disposable PostgreSQL cluster."""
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
class CollectionRetryPostgresTests(unittest.TestCase):
    session = support.MixedGLPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.MixedGLPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.MixedGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.MixedGLPostgresTests.setUp(self)
        self.other_bank, self.receivable, self.other_owner = uuid4(), uuid4(), uuid4()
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
            conn.execute(text("""insert into receivables(id,company_id,party_id,amount_due)
                values(:id,:company,:party,100)"""),
                {"id": self.receivable, "company": self.other, "party": self.other_party})

    def payment(self, **changes):
        from app.schemas.collections import ReceivablePaymentCreate
        values = {"amount": Decimal("100"), "account_id": self.other_bank, "payment_mode": "bank",
                  "payment_date": date(2026, 1, 2), "idempotency_key": "collection-retry-test"}
        values.update(changes)
        return ReceivablePaymentCreate(**values)

    def collect(self, payload, receivable=None):
        from app.services.collections_service import CollectionsService
        with self.session(self.other, self.other_owner) as db:
            return CollectionsService(db).collect_receivable(
                str(receivable or self.receivable), str(self.other), payload, commit=False)

    def test_completed_collection_replays_without_a_second_transaction(self):
        first = self.collect(self.payment())
        second = self.collect(self.payment())
        self.assertEqual(first["id"], second["id"])
        with self.session(self.other, self.other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 1)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 1)
            self.assertEqual(db.execute(text("select amount_received from receivables where id=:id"),
                                        {"id": self.receivable}).scalar_one(), Decimal("100"))

    def test_concurrent_identical_submissions_replay(self):
        gate = Barrier(2, timeout=15)
        def submit(_):
            gate.wait()
            return self.collect(self.payment())["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(submit, range(2)))
        self.assertEqual(ids[0], ids[1])

    def test_default_date_retry_preserves_original_date(self):
        payload = self.payment(payment_date=None)
        with patch("app.services.collections_service.date") as clock:
            clock.today.return_value = date(2026, 1, 2)
            first = self.collect(payload)
            clock.today.return_value = date(2026, 1, 3)
            replay = self.collect(payload)
        self.assertEqual(first["id"], replay["id"])
        self.assertEqual(replay["payment_date"], date(2026, 1, 2))
        with self.assertRaises(HTTPException) as error:
            self.collect(self.payment(payment_date=date(2026, 1, 2)))
        self.assertEqual(error.exception.status_code, 409)

    def test_same_key_with_changed_values_or_receivable_conflicts(self):
        self.collect(self.payment())
        for payload in (self.payment(amount=Decimal("10")), self.payment(reference="changed"),
                        self.payment(payment_date=date(2026, 1, 3))):
            with self.subTest(payload=payload), self.assertRaises(HTTPException) as error:
                self.collect(payload)
            self.assertEqual(error.exception.status_code, 409)
        other_receivable = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into receivables(id,company_id,party_id,amount_due)
                values(:id,:company,:party,100)"""),
                {"id": other_receivable, "company": self.other, "party": self.other_party})
        with self.assertRaises(HTTPException) as error:
            self.collect(self.payment(), other_receivable)
        self.assertEqual(error.exception.status_code, 409)

    def test_reversed_collection_is_not_reported_as_active_retry(self):
        from app.schemas.accounts import TransactionReverseCreate
        first = self.collect(self.payment())
        with self.session(self.other, self.other_owner) as db:
            transaction = db.execute(text("""select id from account_transactions
                where company_id=:company and source_type='receivable_payment' and source_id=:payment"""),
                {"company": self.other, "payment": first["id"]}).scalar_one()
            self.AccountsService(db).reverse_transaction(str(transaction), str(self.other),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.assertRaises(HTTPException) as error:
            self.collect(self.payment())
        self.assertEqual(error.exception.status_code, 409)

    def test_retry_rejects_mismatched_original_transaction(self):
        first = self.collect(self.payment())
        with self.engine.begin() as conn:
            conn.execute(text("""update account_transactions set amount=99
                where company_id=:company and source_type='receivable_payment' and source_id=:payment"""),
                {"company": self.other, "payment": first["id"]})
        with self.assertRaises(HTTPException) as error:
            self.collect(self.payment())
        self.assertEqual(error.exception.status_code, 409)

    def test_retry_rejects_changed_payment_reference(self):
        payload = self.payment(reference="bank-reference")
        self.collect(payload)
        with self.engine.begin() as conn:
            conn.execute(text("""update account_transactions set reference='different'
                where company_id=:company and source_type='receivable_payment'"""), {"company": self.other})
        with self.assertRaises(HTTPException) as error:
            self.collect(payload)
        self.assertEqual(error.exception.status_code, 409)

    def test_retry_rejects_changed_payment_mode(self):
        payload = self.payment()
        self.collect(payload)
        with self.engine.begin() as conn:
            conn.execute(text("""update account_transactions set payment_mode='cash'
                where company_id=:company and source_type='receivable_payment'"""), {"company": self.other})
        with self.assertRaises(HTTPException) as error:
            self.collect(payload)
        self.assertEqual(error.exception.status_code, 409)

    def test_failed_retry_record_rolls_back_payment_and_money_movement(self):
        with patch("app.services.collections_service.finish_posting", side_effect=RuntimeError("write failed")):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                self.collect(self.payment())
        with self.session(self.other, self.other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_received from receivables where id=:id"),
                                        {"id": self.receivable}).scalar_one(), Decimal(0))
        self.collect(self.payment())

    def test_same_key_on_different_receivables_cannot_race_into_two_payments(self):
        other_receivable = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into receivables(id,company_id,party_id,amount_due)
                values(:id,:company,:party,100)"""),
                {"id": other_receivable, "company": self.other, "party": self.other_party})
        gate = Barrier(2, timeout=15)
        def submit(receivable):
            gate.wait()
            try:
                self.collect(self.payment(), receivable)
                return 201
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, (self.receivable, other_receivable)))
        self.assertEqual(sorted(results), [201, 409])
        with self.session(self.other, self.other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 1)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 1)
