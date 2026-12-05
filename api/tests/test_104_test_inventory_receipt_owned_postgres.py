"""Reviewed standalone goods receipts on a disposable owned PostgreSQL cluster."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_102_inventory_transfer_valuation_owned_postgres as support
import test_103_inventory_definer_fence_owned_postgres as fence_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class TestInventoryReceiptOwnedPostgres(support.InventoryTransferValuationOwnedPostgresTests):
    revision_target = "104_test_inventory_receipt"

    def setUp(self):
        super().setUp()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_inventory_receipt_allowlist(company_id,reason)
                values(:company,'Owned test receipt')"""), {"company": self.company})

    def receipt_review(self, db, reference=None, cost="6.00", quantity="2"):
        self.set_proof(db, self.proof(db, self.cookie))
        return db.execute(text("""insert into test_inventory_receipt_reviews
            (company_id,external_reference,store_id,product_id,receipt_date,quantity,total_cost,
             tax_treatment,source_kind,liability_account_id,reviewed_by,notes)
            values(:company,:reference,:store,:product,current_date,:quantity,:cost,
                'non_taxable_no_landed_cost','standalone_no_purchase',:account,:actor,
                'Reviewed exact untaxed cost; no landed costs')
            returning id"""),
            {"company": self.company, "reference": reference or str(uuid4()),
             "store": self.source_store, "product": self.product_id, "quantity": quantity,
             "cost": cost, "account": self.liability, "actor": self.owner}).scalar_one()

    def post(self, db, review):
        self.set_proof(db, self.proof(db, self.cookie))
        return db.execute(text("select * from public.test_inventory_post_receipt(:company,:review)"),
                          {"company": self.company, "review": review}).mappings().one()

    def test_receipt_atomically_posts_stock_valuation_and_balanced_ledger(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with self.session() as db:
            result = self.post(db, review)
            self.assertFalse(result["replayed"])
        self.assertEqual(self._stock(self.source_store), Decimal("5"))
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("5"), Decimal("16")))
            rows = db.execute(text("""select l.account_id,l.debit,l.credit from gl_lines l
                where l.company_id=:company and l.voucher_id=:voucher order by l.line_no"""),
                {"company": self.company, "voucher": result["voucher_id"]}).all()
            self.assertEqual(rows, [(self.asset, Decimal("6"), Decimal("0")),
                                    (self.liability, Decimal("0"), Decimal("6"))])
            again = self.post(db, review)
            self.assertTrue(again["replayed"])
            self.assertEqual(again["voucher_id"], result["voucher_id"])
        self.assertEqual(self._stock(self.source_store), Decimal("5"))

    def test_receipt_review_requires_allowlist_proof_exact_cost_and_active_liability(self):
        with self.engine.begin() as conn:
            conn.execute(text("delete from test_inventory_receipt_allowlist where company_id=:company"),
                         {"company": self.company})
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.receipt_review(db)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_inventory_receipt_allowlist(company_id,reason)
                values(:company,'Owned test receipt')"""), {"company": self.company})
        with self.session() as db:
            for kwargs in ({"cost": "6.001"}, {"quantity": "1.0001"}, {"cost": "0"}):
                with self.subTest(kwargs=kwargs), self.assertRaises(DBAPIError), db.begin_nested():
                    self.receipt_review(db, **kwargs)
            self.set_proof(db, self.proof(db, self.cookie))
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into test_inventory_receipt_reviews
                    (company_id,external_reference,store_id,product_id,receipt_date,quantity,total_cost,
                     tax_treatment,source_kind,liability_account_id,reviewed_by,notes)
                    values(:c,:reference,:s,:p,current_date,1,1,'non_taxable_no_landed_cost',
                        'standalone_no_purchase',:a,:actor,'Bad account')"""),
                    {"c": self.company, "reference": str(uuid4()), "s": self.source_store,
                     "p": self.product_id, "a": self.asset, "actor": self.owner})
        with self.session() as db:
            db.execute(text("select set_config('app.actor_user_id',:actor,true)"), {"actor": str(uuid4())})
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into test_inventory_receipt_reviews
                    (company_id,external_reference,store_id,product_id,receipt_date,quantity,total_cost,
                     tax_treatment,source_kind,liability_account_id,reviewed_by,notes)
                    values(:c,:reference,:s,:p,current_date,1,1,'non_taxable_no_landed_cost',
                        'standalone_no_purchase',:a,:actor,'Other transaction actor')"""),
                    {"c": self.company, "reference": str(uuid4()), "s": self.source_store,
                     "p": self.product_id, "a": self.liability, "actor": self.owner})

    def test_review_immutable_duplicate_and_foreign_tenant_inaccessible(self):
        with self.session() as db:
            review = self.receipt_review(db, reference="test-unique-reference")
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.receipt_review(db, reference="TEST-UNIQUE-REFERENCE")
        with self.engine.begin() as conn:
            for sql in ("update test_inventory_receipt_reviews set total_cost=100 where id=:id",
                        "delete from test_inventory_receipt_reviews where id=:id"):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(sql), {"id": review})
        with self.session(self.other) as db:
            self.set_proof(db, self.proof(db, self.cookie))
            self.assertEqual(db.execute(text("select count(*) from test_inventory_receipt_reviews")).scalar_one(), 0)
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("select * from test_inventory_post_receipt(:company,:review)"),
                           {"company": self.other, "review": review})

    def test_failed_or_rolled_back_receipt_leaves_no_evidence(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with self.session() as db:
            with db.begin_nested() as savepoint:
                self.post(db, review)
                savepoint.rollback()
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from test_inventory_receipt_links
                where company_id=:company and review_id=:review"""),
                {"company": self.company, "review": review}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("""select count(*) from stock_movements
                where company_id=:company and reference_type='test_inventory_receipt' and reference_id=:review"""),
                {"company": self.company, "review": review}).scalar_one(), 0)
        self.assertEqual(self._stock(self.source_store), Decimal("3"))
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("3"), Decimal("10")))
            self.assertFalse(self.post(db, review)["replayed"])

    def test_closed_period_and_stale_account_fail_before_posting(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,current_date,current_date)"""), {"company": self.company})
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.post(db, review)
        self.assertEqual(self._stock(self.source_store), Decimal("3"))

    def test_inactive_mapping_or_stock_drift_prevents_posting(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=false where id=:id"), {"id": self.liability})
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.post(db, review)
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=true where id=:id"), {"id": self.liability})
            conn.execute(text("""update stock_balances set quantity=4 where company_id=:company
                and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.source_store, "product": self.product_id})
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.post(db, review)
        self.assertEqual(self._stock(self.source_store), Decimal("4"))

    def test_repeatable_read_is_rejected(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with Session(self.scoped) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            self.assertIsNone(db.execute(text("select * from public.tenali_reviewer_proof_context()")).first())
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("select * from test_inventory_post_receipt(:company,:review)"),
                           {"company": self.company, "review": review})
            db.rollback()
        self.assertEqual(self._stock(self.source_store), Decimal("3"))

    def test_injected_ledger_failure_rolls_back_stock_and_valuation(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with self.engine.begin() as conn:
            conn.execute(text("""create function public.reject_test_receipt_post() returns trigger
                language plpgsql as $$ begin
                    if NEW.source_type='test_inventory_receipt' and NEW.posted then
                        raise exception 'Injected ledger failure';
                    end if;
                    return NEW;
                end $$;
                create trigger reject_test_receipt_post before update on public.gl_vouchers
                    for each row execute function public.reject_test_receipt_post()"""))

        def cleanup():
            with self.engine.begin() as conn:
                conn.execute(text("drop trigger reject_test_receipt_post on public.gl_vouchers"))
                conn.execute(text("drop function public.reject_test_receipt_post()"))

        self.addCleanup(cleanup)
        with self.session() as db:
            with self.assertRaises(DBAPIError) as error, db.begin_nested():
                self.post(db, review)
            self.assertIn("Injected ledger failure", str(error.exception))
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("3"), Decimal("10")))
        self.assertEqual(self._stock(self.source_store), Decimal("3"))
        with self.engine.connect() as conn:
            for table, clause in (
                ("test_inventory_receipt_links", "review_id=:review"),
                ("inventory_valuation_requests", "source_type='test_inventory_receipt' and source_id=cast(:review as text)"),
                ("gl_vouchers", "source_type='test_inventory_receipt' and source_id=cast(:review as text)"),
            ):
                self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:company and {clause}"),
                    {"company": self.company, "review": review}).scalar_one(), 0)

    def test_concurrent_same_review_posts_once(self):
        with self.session() as db:
            review = self.receipt_review(db)
        barrier = Barrier(2, timeout=15)

        def run():
            with self.session() as db:
                barrier.wait()
                return dict(self.post(db, review))

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(run), pool.submit(run)
            results = (a.result(timeout=30), b.result(timeout=30))
        self.assertEqual({r["replayed"] for r in results}, {True, False})
        self.assertEqual(results[0]["voucher_id"], results[1]["voucher_id"])
        self.assertEqual(self._stock(self.source_store), Decimal("5"))

    def test_receipt_then_transfer_and_exact_reversal_preserve_total_value(self):
        from app.services.inventory_valuation_transfer import reverse_transfer_for_company, transfer_for_company

        with self.session() as db:
            review = self.receipt_review(db)
        with self.session() as db:
            self.post(db, review)
        with self.session() as db:
            transfer = transfer_for_company(self._service(db), self._payload())
        with self.session() as db:
            reverse_transfer_for_company(self._service(db), str(transfer["id"]), "Correction")
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("5"), Decimal("16")))
            self.assertEqual(self._value(db, self.target_store), (Decimal("0"), Decimal("0")))

    def test_private_authorization_and_receipt_reversal_are_fenced(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with self.session() as db:
            result = self.post(db, review)
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into test_inventory_receipt_authorizations(company_id,review_id,transaction_id)
                    values(:company,:review,txid_current())"""), {"company": self.company, "review": review})
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,
                    payload_hash,reversal_of) values(:company,current_date,'Reversal','manual',:source,repeat('a',64),:id)"""),
                    {"company": self.company, "source": str(uuid4()), "id": result["voucher_id"]})
        self.assertEqual(self._stock(self.source_store), Decimal("5"))

    def test_receipt_authorization_cannot_commit_without_complete_evidence(self):
        with self.session() as db:
            review = self.receipt_review(db)
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                conn.execute(text("""insert into test_inventory_receipt_authorizations
                    (company_id,review_id,transaction_id) values(:company,:review,txid_current())"""),
                    {"company": self.company, "review": review})
                conn.execute(text("set constraints test_inventory_receipt_complete immediate"))
            self.assertIn("evidence is incomplete", str(error.exception))

    def test_receipt_http_gates_review_post_and_retry(self):
        from fastapi.encoders import jsonable_encoder
        from app.api.routes.test_inventory_receipts import (
            TestInventoryReceiptReviewInput, _serialize_review, create_review, list_reviews, post_review,
        )

        exact = jsonable_encoder(_serialize_review(
            {"quantity": Decimal("99999999999.999"), "total_cost": Decimal("999999999999.99")}))
        self.assertEqual(exact, {"quantity": "99999999999.999", "total_cost": "999999999999.99"})
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        payload = TestInventoryReceiptReviewInput(external_reference="receipt-api",
            store_id=self.source_store, product_id=self.product_id, receipt_date=self.day,
            quantity="2", total_cost="6.00", liability_account_id=self.liability,
            no_tax_or_landed_cost=True, standalone_unlinked_receipt=True, notes="Verified untaxed goods")
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_INVENTORY_RECEIPTS_ENABLED": "true",
                 "TENALI_TEST_INVENTORY_RECEIPT_COMPANY_IDS": str(self.company)}

        def prepare(db):
            db.info.update(tenant_context=identity, reviewer_proof_required=True, reviewer_cookie=self.cookie)

        with patch.dict(os.environ, flags):
            with self.session() as db:
                prepare(db)
                reviewed = create_review(payload, request, db)
                self.assertEqual((reviewed["quantity"], reviewed["total_cost"]), ("2", "6.00"))
            with self.session() as db:
                prepare(db)
                self.assertTrue(create_review(payload, request, db)["replayed"])
            with self.session() as db:
                prepare(db)
                with self.assertRaises(HTTPException) as error:
                    create_review(payload.model_copy(update={"total_cost": Decimal("7")}), request, db)
                self.assertEqual(error.exception.status_code, 409)
            with self.session() as db:
                prepare(db)
                result = post_review(reviewed["id"], request, db)
                self.assertFalse(result["replayed"])
            with self.session() as db:
                prepare(db)
                self.assertTrue(post_review(reviewed["id"], request, db)["replayed"])
            with self.session() as db:
                prepare(db)
                listed = list_reviews(request, db)["items"]
                self.assertEqual((listed[0]["quantity"], listed[0]["total_cost"]), ("2", "6.00"))
        with patch.dict(os.environ, {**flags, "TENALI_TEST_INVENTORY_RECEIPTS_ENABLED": "false"}):
            with self.session() as db:
                prepare(db)
                with self.assertRaises(HTTPException) as error:
                    create_review(payload, request, db)
                self.assertEqual(error.exception.status_code, 404)


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class NestedFenceAtReceiptHeadTests(fence_support.InventoryNestedDefinerFenceTests):
    revision_target = "104_test_inventory_receipt"


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class WriterFenceAtReceiptHeadTests(fence_support.InventoryFenceAtHardenedHeadTests):
    revision_target = "104_test_inventory_receipt"

    def test_default_off_and_stale_review_cannot_be_fenced(self):
        store, product = self.product()
        review = self.new_review()
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.fence(conn, review)
        with self.session() as db:
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.company, "store": store, "product": product})
        self.allowlist()
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.fence(conn, review)
            self.assertEqual(conn.execute(text("""select count(*) from test_inventory_writer_fences
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("""select count(*) from test_inventory_receipt_allowlist
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)
