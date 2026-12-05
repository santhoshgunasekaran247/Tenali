"""Purchase duplicate protection on a disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from queue import Queue
from types import SimpleNamespace
import time
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class PurchaseDuplicateGuardTests(unittest.TestCase):
    revision_target = "090_test_service_policy_approval"
    session = support.BorrowingGLReviewPostgresTests.session
    setUp = support.BorrowingGLReviewPostgresTests.setUp
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            old = SimpleNamespace(engine=cls.engine)
            support.BorrowingGLReviewPostgresTests.setUp(old)
            cls.old_company, cls.old_party = old.company, old.party
            with cls.engine.begin() as conn:
                conn.execute(text("""insert into purchases
                    (company_id,vendor_party_id,purchase_date,total,bill_number)
                    values (:company,:vendor,'2026-01-01',10,' OLD '),
                           (:company,:vendor,'2026-01-01',10,'old'),
                           (:company,:vendor,'2026-01-01',10,null)"""),
                    {"company": old.company, "vendor": old.party})
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
            command.upgrade(cfg, "090_purchase_duplicate_guard")
        except BaseException:
            cls.tearDownClass()
            raise

    def insert(self, db, **values):
        params = {"company": self.company, "vendor": self.party, "day": date(2026, 1, 1),
                  "total": 10, "bill": "INV-1"}
        params.update(values)
        return db.execute(text("""insert into purchases
            (company_id,vendor_party_id,purchase_date,total,bill_number)
            values(:company,:vendor,:day,:total,:bill) returning id"""), params).scalar_one()

    def test_existing_duplicates_remain_and_new_ones_are_rejected(self):
        with self.engine.begin() as conn:
            self.assertEqual(conn.execute(text("select count(*) from purchases where company_id=:c"),
                                          {"c": self.old_company}).scalar_one(), 3)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert(conn, company=self.old_company, vendor=self.old_party, bill="old")
            conn.execute(text("update purchases set notes='historical' where company_id=:c"),
                         {"c": self.old_company})

    def test_direct_sql_requires_number_and_checks_all_dimensions(self):
        with self.session() as db:
            first = self.insert(db)
            for bill in (None, "  ", "\t\n", " \tinv-1\n "):
                with self.subTest(bill=bill), self.assertRaises(DBAPIError), db.begin_nested():
                    self.insert(db, bill=bill)
            self.insert(db, day=date(2026, 1, 2))
            second = self.insert(db, total=11)
            self.insert(db, bill="INV-2")
            other_vendor = uuid4()
            db.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'vendor','Another vendor')"""),
                {"id": other_vendor, "company": self.company})
            self.insert(db, vendor=other_vendor)
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("update purchases set total=10 where id=:id"), {"id": second})
            db.execute(text("update purchases set notes='payment details' where id=:id"), {"id": first})
        other_owner = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.other})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
        with self.session(self.other, actor=other_owner) as db:
            self.insert(db, company=self.other, vendor=self.other_party)

    def test_api_waits_for_direct_sql_and_rejects_duplicate(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        ready = Queue()

        def create():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return PurchasesService(db).create_purchase(
                    str(self.company).upper(), PurchaseCreate(
                        vendor_party_id=self.party, purchase_date=date(2026, 1, 1),
                        bill_number="race-api", subtotal="10", receipt_type="SERVICE"), commit=False)

        with self.session() as db:
            self.insert(db, bill="RACE-API")
            blocker = db.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(create)
                pid = ready.get(timeout=10)
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("API did not wait for the direct SQL insert")
                finally:
                    db.commit()
                with self.assertRaises(HTTPException) as duplicate:
                    pending.result(timeout=15)
                self.assertEqual(duplicate.exception.status_code, 409)

    def test_application_uses_supplier_number_and_purchase_date(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        with self.session() as db:
            service = PurchasesService(db)
            with self.assertRaises(HTTPException) as missing:
                service.create_purchase(str(self.company), PurchaseCreate(
                    vendor_party_id=self.party, purchase_date=date(2026, 1, 1),
                    subtotal="10", receipt_type="SERVICE"), commit=False)
            self.assertEqual(missing.exception.status_code, 422)
            self.insert(db)
            payload = PurchaseCreate(vendor_party_id=self.party, purchase_date=date(2026, 1, 1),
                                     bill_number=" inv-1 ", subtotal="10", receipt_type="SERVICE")
            with self.assertRaises(HTTPException) as duplicate:
                service.create_purchase(str(self.company), payload, commit=False)
            self.assertEqual(duplicate.exception.status_code, 409)
            payload.purchase_date = date(2026, 1, 2)
            result = service.create_purchase(str(self.company), payload, commit=False)
            self.assertEqual(result["purchase_date"], date(2026, 1, 2))

    def test_concurrent_direct_sql_insert_is_serialized(self):
        ready = Queue()

        def insert_competing():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.insert(db, bill=" race ")

        with self.session() as db:
            self.insert(db, bill="RACE")
            blocker = db.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(insert_competing)
                pid = ready.get(timeout=10)
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("Concurrent insert did not wait for the first purchase")
                finally:
                    db.commit()
                with self.assertRaises(DBAPIError) as duplicate:
                    pending.result(timeout=15)
                self.assertEqual(duplicate.exception.orig.sqlstate, "23505")

    def test_repeatable_read_is_rejected(self):
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with self.assertRaises(DBAPIError) as error:
                self.insert(conn)
            self.assertIn("read committed", str(error.exception).lower())
