"""Non-activating opening reconciliation on an owned disposable PostgreSQL cluster."""
from datetime import timedelta
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import os
from queue import Queue
import time
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support
import test_089_reviewer_proof_gate_owned_postgres as proof_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryReviewFreshnessTests(unittest.TestCase):
    revision_target = "098_test_purchase_gst_payments"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    insert_session = proof_support.ReviewerGateTests.insert_session
    proof = proof_support.ReviewerGateTests.proof
    set_proof = proof_support.ReviewerGateTests.set_proof

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        self.cookie, _ = self.insert_session()

    @contextmanager
    def session(self, company=None):
        from sqlalchemy.orm import Session

        company = company or self.company
        with Session(self.scoped) as db:
            db.info["tenant_context"] = {"company_id": str(company), "user_id": str(self.owner), "role": "owner"}
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(company), "actor": str(self.owner)})
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def create_review(self, db, amount="0"):
        self.set_proof(db, self.proof(db, self.cookie))
        return db.execute(text("""insert into inventory_transfer_reviews
            (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
            values(:company,:actor,current_date,:account,:amount,'Opening snapshot')
            returning id"""), {"company": self.company, "actor": self.owner,
                               "account": self.asset, "amount": amount}).scalar_one()

    def product(self):
        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Snapshot test')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        return store, product

    def test_explicit_opening_matches_then_direct_stock_writer_invalidates_snapshot(self):
        from app.services import inventory_valuation as math, inventory_valuation_store as valuation
        from app.services.inventory_transfer_review import check_review_snapshot

        store, product = self.product()
        with self.session() as db:
            day = db.execute(text("select current_date")).scalar_one()
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,2)"""),
                {"company": self.company, "store": store, "product": product})
            valuation.post_opening(db, math.Pool(self.company, store, product),
                                   valuation.Source("test", str(product), "opening"), day, "2", "0")
            review = self.create_review(db)
            result = check_review_snapshot(db, self.company, review)
            self.assertTrue(result["matches_snapshot"])
            self.assertFalse(result["activation_available"])
        with self.session() as db:
            db.execute(text("""update stock_balances set quantity=3
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product})
            result = check_review_snapshot(db, self.company, review)
            self.assertFalse(result["matches_snapshot"])
            self.assertIn("stock_opening_mismatch", result["reasons"])

    def test_unlinked_valuation_invalidates_review_even_at_zero_cost(self):
        from app.services import inventory_valuation as math, inventory_valuation_store as valuation
        from app.services.inventory_transfer_review import check_review_snapshot

        store, product = self.product()
        with self.session() as db:
            review = self.create_review(db)
        with self.session() as db:
            day = db.execute(text("select current_date")).scalar_one()
            valuation.post_opening(db, math.Pool(self.company, store, product),
                                   valuation.Source("test", str(product), "opening"), day, "0", "0")
            result = check_review_snapshot(db, self.company, review)
            self.assertIn("valuation_evidence_changed", result["reasons"])
            self.assertFalse(result["activation_available"])

    def test_waiting_recheck_observes_committed_stock_drift(self):
        from app.services.inventory_transfer_review import check_review_snapshot

        store, product = self.product()
        with self.session() as db:
            review = self.create_review(db)
        ready = Queue()

        def recheck():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return check_review_snapshot(db, self.company, review)

        with self.session() as writer:
            writer.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.company, "store": store, "product": product})
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(recheck)
                pid = ready.get(timeout=8)
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("Snapshot recheck did not wait for the stock writer")
                finally:
                    writer.commit()
                result = future.result(timeout=10)
                self.assertIn("stock_opening_mismatch", result["reasons"])

    def test_nonzero_explicit_opening_must_match_ledger(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger, inventory_valuation as math, inventory_valuation_store as valuation
        from app.services.inventory_transfer_review import check_review_snapshot
        from sqlalchemy.exc import DBAPIError

        store, product = self.product()
        with self.session() as db:
            day = db.execute(text("select current_date")).scalar_one()
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,2)"""),
                {"company": self.company, "store": store, "product": product})
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.create_review(db, "10")
            valuation.post_opening(db, math.Pool(self.company, store, product),
                                   valuation.Source("test", str(product), "opening"), day, "2", "10")
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.create_review(db, "10")
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=day, description="Explicit opening", source_type="test",
                source_id=str(uuid4()), lines=[LedgerLine(account_id=self.asset, debit="10"),
                                                LedgerLine(account_id=self.liability, credit="10")]))
            review = self.create_review(db, "10")
            self.assertTrue(check_review_snapshot(db, self.company, review)["matches_snapshot"])

    def test_equal_net_unlinked_postings_and_future_postings_are_detected(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger
        from app.services.inventory_transfer_review import check_review_snapshot

        with self.session() as db:
            review = self.create_review(db)
        with self.session() as db:
            day = db.execute(text("select current_date")).scalar_one()
            for debit, credit in (("1", "0"), ("0", "1")):
                general_ledger.post_voucher(db, self.company, VoucherCreate(
                    voucher_date=day, description="Unlinked posting", source_type="test",
                    source_id=str(uuid4()), lines=[LedgerLine(account_id=self.asset, debit=debit, credit=credit),
                                                    LedgerLine(account_id=self.liability, debit=credit, credit=debit)]))
            result = check_review_snapshot(db, self.company, review)
            self.assertIn("ledger_evidence_changed", result["reasons"])
            self.assertNotIn("ledger_value_changed", result["reasons"])
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=day + timedelta(days=1), description="Future posting", source_type="test",
                source_id=str(uuid4()), lines=[LedgerLine(account_id=self.asset, debit="1"),
                                                LedgerLine(account_id=self.liability, credit="1")]))
            self.assertIn("future_ledger_postings",
                          check_review_snapshot(db, self.company, review)["reasons"])

    def test_other_tenant_and_repeatable_read_fail_closed(self):
        from app.services.inventory_transfer_review import check_review_snapshot
        from sqlalchemy.orm import Session

        with self.session() as db:
            review = self.create_review(db)
        with self.session(self.other) as db:
            with self.assertRaises(HTTPException) as error:
                check_review_snapshot(db, self.other, review)
            self.assertEqual(error.exception.status_code, 404)
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.info["tenant_context"] = {"company_id": str(self.company)}
            with self.assertRaises(HTTPException) as error:
                check_review_snapshot(db, self.company, review)
            self.assertEqual(error.exception.status_code, 422)
