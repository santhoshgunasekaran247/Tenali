"""Restricted purchase GST posting on a runner-owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from queue import Queue
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_089_reviewer_proof_gate_owned_postgres as proof_support
import test_095_test_gst_collections_owned_postgres as collections_support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestPurchaseGst(unittest.TestCase):
    revision_target = "096_test_purchase_gst"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp
    connection = proof_support.ReviewerGateTests.connection
    insert_session = proof_support.ReviewerGateTests.insert_session
    bind = proof_support.ReviewerGateTests.bind
    proof = proof_support.ReviewerGateTests.proof
    set_proof = proof_support.ReviewerGateTests.set_proof

    def prepare(self):
        self.expense, self.tax2 = uuid4(), uuid4()
        self.cookie, _ = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable purchase GST test')"""), {"company": self.company})
            conn.execute(text("update companies set gst_registered=true where id=:company"), {"company": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:expense,:company,'EXP','Expense','expense'),(:tax,:company,'GST2','Input GST','asset')"""),
                {"company": self.company, "expense": self.expense, "tax": self.tax2})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Synthetic service',18)"""), {"company": self.company})
        self.identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        self.request = Request({"type": "http", "headers": []})
        self.request.state.tenant = self.identity
        flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_PURCHASE_GST_ENABLED": "true",
            "TENALI_TEST_PURCHASE_GST_COMPANY_IDS": str(self.company), "TENALI_PURCHASE_GL_ENABLED": "",
            "TENALI_PURCHASE_GST_REVIEW_ENABLED": "true",
        })
        flags.start()
        self.addCleanup(flags.stop)

    def payload(self, treatment="recoverable_input_tax"):
        from app.schemas.general_ledger_http import TestPurchaseGstInput
        return TestPurchaseGstInput.model_validate({
            "payable_account_id": self.liability, "expense_account_id": self.expense,
            "cgst_account_id": self.asset, "sgst_account_id": self.tax2,
            "confirmation": "POST TEST GST PURCHASE ONLY",
            "purchase": {
                "idempotency_key": str(uuid4()), "vendor_party_id": str(self.party),
                "purchase_date": "2026-01-01", "bill_number": str(uuid4()), "receipt_type": "SERVICE",
                "gst_review": {"treatment": treatment, "cgst": "9", "sgst": "9", "igst": "0"},
                "lines": [{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": "100"}],
            },
        })

    def call(self, payload):
        from app.api.routes.general_ledger import post_test_purchase_gst
        with Session(self.scoped) as db:
            db.info.update(tenant_context=self.identity, tenali_managed_schema=True,
                           reviewer_proof_required=True, reviewer_cookie=self.cookie)
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(getattr(self, "transaction_actor", self.owner))})
            return post_test_purchase_gst(payload, self.request, db)

    def test_api_posts_and_replays_balanced_gst_purchase(self):
        self.prepare()
        payload = self.payload()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.call, (payload, payload)))
        first = next(result for result in results if not result["replayed"])
        replay = next(result for result in results if result["replayed"])
        self.assertEqual(first["voucher_id"], replay["voucher_id"])
        with self.engine.connect() as conn:
            rows = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": first["voucher_id"]}).all()
            self.assertEqual(rows, [(self.expense, 100, 0), (self.liability, 0, 118),
                                    (self.asset, 9, 0), (self.tax2, 9, 0)])
        with self.assertRaises(HTTPException) as error:
            self.call(payload.model_copy(update={"expense_account_id": uuid4()}))
        self.assertEqual(error.exception.status_code, 409)
        purchase = first["purchase"]["id"]
        with self.connection() as conn:
            self.bind(conn)
            for sql in (
                "update purchases set status='CANCELLED' where id=:purchase",
                "delete from posting_requests where response->>'id'=cast(:purchase as text)",
                """insert into purchase_payments(company_id,purchase_id,account_id,amount,payment_mode,payment_date)
                   values(:company,:purchase,:account,10,'bank','2026-01-02')""",
            ):
                with self.subTest(sql=sql), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(sql), {"company": self.company, "purchase": purchase, "account": self.asset})
            from app.schemas.purchases import PurchaseListResponse, PurchasePaymentCreate, PurchaseReceiptConfirm
            from app.services.general_ledger_interface import source_coverage
            from app.services.purchases_service import PurchasesService
            with Session(bind=conn) as db:
                db.info.update(tenant_context=self.identity, tenali_managed_schema=True)
                coverage = source_coverage(db, str(self.company), date(2026, 1, 31))
                purchases = next(item for item in coverage["items"] if item["source"] == "purchases")
                self.assertEqual((purchases["total"], purchases["linked_to_posted_voucher"]), (1, 1))
                service = PurchasesService(db)
                listed = service.list_purchases(str(self.company))["items"]
                self.assertEqual(len(listed), 1)
                self.assertEqual(str(listed[0]["test_purchase_gst_voucher_id"]), str(first["voucher_id"]))
                response = PurchaseListResponse.model_validate({"items": listed}).model_dump(mode="json")
                self.assertEqual(response["items"][0]["test_purchase_gst_voucher_id"], str(first["voucher_id"]))
                for action in (
                    lambda: service.add_purchase_payment(str(purchase), str(self.company),
                        PurchasePaymentCreate(amount="1", account_id=self.asset, payment_mode="bank",
                                              idempotency_key="test-payment-key"), commit=False),
                    lambda: service.confirm_purchase_receipt(str(purchase), str(self.company),
                        PurchaseReceiptConfirm(), commit=False),
                ):
                    with self.assertRaises(HTTPException) as error:
                        action()
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn("unsupported for test GST purchases", error.exception.detail)

    def test_nonrecoverable_tax_is_expensed_and_invalid_accounts_roll_back(self):
        self.prepare()
        payload = self.payload("nonrecoverable_cost")
        with self.assertRaises(HTTPException) as error:
            self.call(payload.model_copy(update={"payable_account_id": self.asset}))
        self.assertEqual(error.exception.status_code, 422)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from purchases where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)
        result = self.call(payload)
        with self.engine.connect() as conn:
            rows = conn.execute(text("""select account_id,debit,credit from gl_lines
                where voucher_id=:voucher order by line_no"""), {"voucher": result["voucher_id"]}).all()
            self.assertEqual(rows, [(self.expense, 118, 0), (self.liability, 0, 118)])

    def test_requires_flags_registration_and_open_period(self):
        self.prepare()
        payload = self.payload()
        for flag in ("TENALI_GENERAL_LEDGER_ENABLED", "TENALI_TEST_PURCHASE_GST_ENABLED",
                     "TENALI_PURCHASE_GST_REVIEW_ENABLED"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "false"}):
                with self.assertRaises(HTTPException):
                    self.call(payload)
        with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_COMPANY_IDS": str(self.other)}):
            with self.assertRaises(HTTPException) as error:
                self.call(payload)
            self.assertEqual(error.exception.status_code, 403)
        with self.engine.begin() as conn:
            conn.execute(text("update companies set gst_registered=false where id=:company"), {"company": self.company})
        with self.assertRaises(HTTPException) as error:
            self.call(payload)
        self.assertEqual(error.exception.status_code, 422)
        with self.engine.begin() as conn:
            conn.execute(text("update companies set gst_registered=true where id=:company"), {"company": self.company})
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-01','2026-01-31')"""), {"company": self.company})
        with self.assertRaises(HTTPException):
            self.call(payload)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from purchases where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)

    def test_mismatched_transaction_actor_cannot_create_a_purchase(self):
        self.prepare()
        self.transaction_actor = self.staff
        with self.assertRaises(HTTPException) as error:
            self.call(self.payload())
        self.assertEqual(error.exception.status_code, 401)
        with self.connection() as conn:
            self.bind(conn, actor=self.staff)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("""select public.test_post_purchase_gst(
                    :company,:reviewer,:purchase,:payable,:expense,:cgst,:sgst,null,
                    'POST TEST GST PURCHASE ONLY')"""),
                    {"company": self.company, "reviewer": self.owner, "purchase": uuid4(),
                     "payable": self.liability, "expense": self.expense,
                     "cgst": self.asset, "sgst": self.tax2})
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from purchases where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)

    def test_voucher_and_link_are_protected_from_direct_sql(self):
        self.prepare()
        result = self.call(self.payload())
        with self.connection() as conn:
            self.bind(conn)
            for statement in (
                "delete from test_purchase_gst_links",
                """insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:company,'2026-01-01','Forged','test_purchase_gst',:source,:hash)""",
            ):
                with self.subTest(statement=statement), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(statement), {"company": self.company, "source": str(uuid4()), "hash": "a" * 64})
            from app.schemas.general_ledger import VoucherReversal
            from app.services import general_ledger
            with Session(bind=conn) as db:
                db.info["tenant_context"] = self.identity
                with self.assertRaises(DBAPIError), db.begin_nested():
                    general_ledger.reverse_voucher(db, str(self.company), result["voucher_id"], VoucherReversal(
                        voucher_date=date(2026, 1, 2), description="Forbidden",
                        source_type="manual", source_id=str(uuid4())))
                    db.execute(text("set constraints all immediate"))
        with self.connection() as conn:
            self.bind(conn, company=self.other, actor=self.staff)
            self.assertEqual(conn.execute(text("select count(*) from test_purchase_gst_links")).scalar_one(), 0)

    def test_cancellation_reverses_exact_voucher_and_replays(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        self.prepare()
        original_payload = self.payload()
        result = self.call(original_payload)
        purchase = str(result["purchase"]["id"])
        payload = Cancellation(reason="Test cancellation", cancellation_date=date(2026, 1, 2))
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            cancelled = cancel_document(db, str(self.company), "purchase", purchase, payload, commit=False)
            self.assertEqual(cancelled["status"], "CANCELLED")
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            cancelled = cancel_document(db, str(self.company), "purchase", purchase, payload, commit=False)
            self.assertEqual(cancelled["status"], "CANCELLED")
            with self.assertRaises(HTTPException) as error:
                cancel_document(db, str(self.company), "purchase", purchase,
                    Cancellation(reason="Changed", cancellation_date=date(2026, 1, 2)), commit=False)
            self.assertEqual(error.exception.status_code, 409)
            rows = db.execute(text("""select l.account_id,l.debit,l.credit from gl_vouchers v join gl_lines l
                on l.company_id=v.company_id and l.voucher_id=v.id where v.company_id=:company
                and v.reversal_of=:voucher and v.source_type='test_purchase_gst_cancellation' order by l.line_no"""),
                {"company": self.company, "voucher": result["voucher_id"]}).all()
            self.assertEqual(rows, [(self.expense, 0, 100), (self.liability, 118, 0),
                                    (self.asset, 0, 9), (self.tax2, 0, 9)])
        with self.assertRaises(HTTPException) as error:
            self.call(original_payload)
        self.assertEqual(error.exception.status_code, 409)

    def test_purchase_write_fence_is_tenant_scoped(self):
        started = Queue()

        def update(company):
            with self.connection() as conn:
                self.bind(conn, company=company)
                conn.execute(text("set local statement_timeout='5s'"))
                started.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                conn.execute(text("update purchase_payments set company_id=company_id where false"))

        with self.connection() as closer:
            self.bind(closer)
            closer.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
                           {"key": f"gl-period:{self.company}"})
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=2) as pool:
                blocked = pool.submit(update, self.company)
                pid = started.get(timeout=5)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                       {"pid": pid}).scalar_one():
                            break
                    time.sleep(0.02)
                else:
                    self.fail("Purchase payment write did not wait for the tenant lock")
                independent = pool.submit(update, self.other)
                started.get(timeout=5)
                independent.result(timeout=3)
                closer.commit()
                blocked.result(timeout=3)

    def test_concurrent_cancellations_create_only_one_reversal(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        self.prepare()
        result = self.call(self.payload())
        purchase = str(result["purchase"]["id"])
        barrier = Barrier(2, timeout=10)

        def cancel(reason):
            barrier.wait()
            try:
                with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                    cancel_document(db, str(self.company), "purchase", purchase,
                        Cancellation(reason=reason, cancellation_date=date(2026, 1, 2)), commit=False)
                return 200
            except HTTPException as error:
                return error.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(cancel, ("First request", "Different request")))
        self.assertEqual(sorted(outcomes), [200, 409])
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from gl_vouchers
                where company_id=:company and reversal_of=:voucher and posted"""),
                {"company": self.company, "voucher": result["voucher_id"]}).scalar_one(), 1)

    def test_purchase_gst_activity_reports_voucher_dates_and_reversals(self):
        from app.api.routes.general_ledger import get_test_purchase_gst_activity
        from app.services.document_cancellation import Cancellation, cancel_document

        self.prepare()
        recoverable = self.call(self.payload())
        self.call(self.payload("nonrecoverable_cost"))

        def report(start, end):
            with Session(self.scoped) as db:
                db.info.update(tenant_context=self.identity, tenali_managed_schema=True,
                               reviewer_proof_required=True, reviewer_cookie=self.cookie)
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(self.company), "actor": str(getattr(self, "transaction_actor", self.owner))})
                return get_test_purchase_gst_activity(start, end, self.request, db)

        with patch.dict(os.environ, {"TENALI_GL_RECONCILIATION_ENABLED": "true"}):
            before = report(date(2026, 1, 1), date(2026, 1, 1))
            self.assertEqual((before["purchase_count"], before["voucher_count"]), (2, 2))
            self.assertEqual(tuple(before[key] for key in ("expense", "payable", "cgst", "sgst", "igst")),
                             ("218.00", "236.00", "9.00", "9.00", "0"))
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                cancel_document(db, str(self.company), "purchase", str(recoverable["purchase"]["id"]),
                    Cancellation(reason="Test", cancellation_date=date(2026, 1, 2)), commit=False)
            combined = report(date(2026, 1, 1), date(2026, 1, 2))
            self.assertEqual((combined["purchase_count"], combined["voucher_count"]), (2, 3))
            self.assertEqual(tuple(combined[key] for key in ("expense", "payable", "cgst", "sgst")),
                             ("118.00", "118.00", "0.00", "0.00"))
            reversal = report(date(2026, 1, 2), date(2026, 1, 2))
            self.assertEqual(tuple(reversal[key] for key in ("expense", "payable", "cgst", "sgst")),
                             ("-100.00", "-118.00", "-9.00", "-9.00"))
            with self.assertRaises(HTTPException) as error:
                report(date(2026, 1, 2), date(2026, 1, 1))
            self.assertEqual(error.exception.status_code, 422)
            with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_ENABLED": "false"}):
                with self.assertRaises(HTTPException) as error:
                    report(date(2026, 1, 1), date(2026, 1, 2))
                self.assertEqual(error.exception.status_code, 404)
            self.transaction_actor = self.staff
            with self.assertRaises(HTTPException) as error:
                report(date(2026, 1, 1), date(2026, 1, 2))
            self.assertEqual(error.exception.status_code, 401)

    def test_three_tenant_postings_and_cancellations_are_isolated(self):
        from app.api.routes.general_ledger import get_test_purchase_gst_activity
        from app.services.document_cancellation import Cancellation, cancel_document

        tenants = [self]
        self.prepare()
        for _ in range(2):
            tenant = TestPurchaseGst("runTest")
            tenant.setUp()
            self.addCleanup(tenant.doCleanups)
            tenant.prepare()
            tenants.append(tenant)
        with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_COMPANY_IDS":
                                     ",".join(str(tenant.company) for tenant in tenants),
                                     "TENALI_GL_RECONCILIATION_ENABLED": "true"}):
            for index, tenant in enumerate(tenants):
                result = tenant.call(tenant.payload("recoverable_input_tax" if index != 1 else "nonrecoverable_cost"))
                tenant.purchase = result["purchase"]["id"]
                tenant.voucher = result["voucher_id"]
            for index, tenant in enumerate(tenants):
                with Session(tenant.scoped) as db:
                    db.info.update(tenant_context=tenant.identity, tenali_managed_schema=True,
                                   reviewer_proof_required=True, reviewer_cookie=tenant.cookie)
                    db.execute(text("set local role tenali_runtime"))
                    db.execute(text("""select set_config('app.tenant_id',:company,true),
                        set_config('app.actor_user_id',:actor,true)"""),
                        {"company": str(tenant.company), "actor": str(tenant.owner)})
                    report = get_test_purchase_gst_activity(date(2026, 1, 1), date(2026, 1, 1), tenant.request, db)
                    self.assertEqual((report["purchase_count"], report["voucher_count"]), (1, 1))
                    self.assertEqual(report["expense"], "118.00" if index == 1 else "100.00")
                    self.assertEqual(report["cgst"], "0" if index == 1 else "9.00")
            for tenant in tenants:
                with fixture.BorrowingGLReviewPostgresTests.session(tenant) as db:
                    self.assertEqual(db.execute(text("select count(*) from test_purchase_gst_links")).scalar_one(), 1)
                    for other in tenants:
                        if tenant is not other:
                            self.assertIsNone(db.execute(text("select voucher_id from test_purchase_gst_links where purchase_id=:id"),
                                                         {"id": other.purchase}).scalar_one_or_none())
                            with self.assertRaises(HTTPException) as error:
                                cancel_document(db, str(tenant.company), "purchase", str(other.purchase),
                                    Cancellation(reason="Wrong tenant"), commit=False)
                            self.assertEqual(error.exception.status_code, 404)
                    cancel_document(db, str(tenant.company), "purchase", str(tenant.purchase),
                        Cancellation(reason="Test", cancellation_date=date(2026, 1, 2)), commit=False)
            for tenant in tenants:
                with fixture.BorrowingGLReviewPostgresTests.session(tenant) as db:
                    self.assertEqual(db.execute(text("""select count(*) from gl_vouchers
                        where reversal_of=:voucher and source_type='test_purchase_gst_cancellation'"""),
                        {"voucher": tenant.voucher}).scalar_one(), 1)


class TestGstCollectionsAtPurchaseRevision(collections_support.TestGstCollections):
    revision_target = "096_test_purchase_gst"
