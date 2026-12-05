"""Restricted GST service posting on a runner-owned PostgreSQL cluster."""
import json
import os
from queue import Queue
import time
import unittest
from datetime import date
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_089_reviewer_proof_gate_owned_postgres as proof_support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestGstServicePosting(unittest.TestCase):
    revision_target = "094_test_gst_service"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp
    connection = proof_support.ReviewerGateTests.connection
    insert_session = proof_support.ReviewerGateTests.insert_session
    bind = proof_support.ReviewerGateTests.bind
    proof = proof_support.ReviewerGateTests.proof
    set_proof = proof_support.ReviewerGateTests.set_proof

    def prepare_mapping(self):
        revenue, tax, igst = uuid4(), uuid4(), uuid4()
        cookie, _ = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable GST posting test')"""), {"company": self.company})
            conn.execute(text("update companies set gst_registered=true where id=:company"),
                         {"company": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:revenue,:company,'REV','Revenue','income'),
                      (:tax,:company,'GST2','Output GST','liability'),
                      (:igst,:company,'GST3','Integrated output GST','liability')"""),
                {"company": self.company, "revenue": revenue, "tax": tax, "igst": igst})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            mapping = conn.execute(text("""insert into sales_gst_mapping_reviews
                (company_id,receivable_account_id,revenue_account_id,cgst_account_id,sgst_account_id,igst_account_id,reviewed_by,notes)
                values(:company,:ar,:revenue,:cgst,:sgst,:igst,:reviewer,'Test')
                returning id"""), {"company": self.company, "ar": self.asset, "revenue": revenue,
                                  "cgst": self.liability, "sgst": tax, "igst": igst, "reviewer": self.owner}).scalar_one()
        return cookie, mapping, revenue, tax

    def insert_invoice(self, conn, doc=None):
        invoice = uuid4()
        document = doc or {"gst_registered": True, "subtotal": "100.00", "gst_total": "18.00", "total": "118.00",
                           "lines": [{"taxable": "100.00", "cgst": "9.00", "sgst": "9.00",
                                      "igst": "0.00", "total": "118.00", "product_id": None, "variant_id": None}]}
        conn.execute(text("""insert into invoices(id,company_id,invoice_number,customer_party_id,invoice_date,
            subtotal,gst_total,total,status,collection_status,amount_received,document_data)
            values(:id,:company,:number,:party,'2026-01-01',100,18,118,'POSTED','UNPAID',0,cast(:doc as jsonb))"""),
            {"id": invoice, "company": self.company, "number": str(invoice), "party": self.party,
             "doc": json.dumps(document)})
        conn.execute(text("""insert into receivables(company_id,party_id,invoice_id,amount_due,amount_received,status)
            values(:company,:party,:id,118,0,'UNPAID')"""),
            {"company": self.company, "party": self.party, "id": invoice})
        conn.execute(text("""insert into posting_requests(company_id,operation,request_key,payload_hash,response)
            values(:company,'invoice',:key,:hash,cast(:response as jsonb))"""),
            {"company": self.company, "key": str(uuid4()), "hash": "a" * 64, "response": json.dumps({"id": str(invoice)})})
        return invoice

    def post(self, conn, invoice, mapping):
        return conn.execute(text("""select * from public.test_post_sales_gst_invoice(
            :company,:reviewer,:invoice,:mapping,'POST TEST GST SERVICE ONLY')"""),
            {"company": self.company, "reviewer": self.owner, "invoice": invoice, "mapping": mapping}).one()

    def test_posts_tax_lines_atomically_and_guards_retry_and_mutation(self):
        cookie, mapping, revenue, tax = self.prepare_mapping()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            invoice = self.insert_invoice(conn)
            result = self.post(conn, invoice, mapping)
            self.assertFalse(result.replayed)
            rows = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": result.voucher_id}).all()
            self.assertEqual([(r.account_id, r.debit, r.credit) for r in rows], [
                (self.asset, 118, 0), (revenue, 0, 100), (self.liability, 0, 9), (tax, 0, 9)])
            self.assertTrue(self.post(conn, invoice, mapping).replayed)
            conn.execute(text("set constraints all immediate"))
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.assertTrue(self.post(conn, invoice, mapping).replayed)
            for query in (
                "update invoices set status='CANCELLED' where id=:invoice",
                "update receivables set amount_due=100 where invoice_id=:invoice",
                "delete from posting_requests where response->>'id'=cast(:invoice as text)",
                """insert into account_transactions(company_id,amount,transaction_date,source_type,source_id)
                   values(:company,1,'2026-01-01','invoice',:invoice)""",
            ):
                with self.subTest(query=query), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(query), {"invoice": invoice, "company": self.company})
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("""insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:company,'2026-01-01','Forged','test_sales_gst_invoice',:invoice,:hash)"""),
                    {"company": self.company, "invoice": str(uuid4()), "hash": "a" * 64})
            from app.schemas.general_ledger import VoucherReversal
            from app.services import general_ledger
            with Session(bind=conn) as db:
                db.info["tenant_context"] = {"company_id": str(self.company), "user_id": str(self.owner)}
                for source in ("manual", "test_sales_gst_cancellation"):
                    with self.subTest(source=source), self.assertRaises(DBAPIError), db.begin_nested():
                        general_ledger.reverse_voucher(db, str(self.company), result.voucher_id,
                            VoucherReversal(voucher_date=date(2026, 1, 2), description="Forged reversal",
                                            source_type=source, source_id=str(invoice)))
                        db.execute(text("set constraints all immediate"))
                with self.assertRaises(DBAPIError), db.begin_nested():
                    general_ledger.reverse_voucher(db, str(self.company), result.voucher_id,
                        VoucherReversal(voucher_date=date(2026, 1, 2), description="Incomplete cancellation",
                                        source_type="test_sales_gst_cancellation", source_id=str(invoice)))
                    db.execute(text("""update invoices set status='CANCELLED',cancelled_at='2026-01-02',
                        cancellation_reason='Test' where id=:invoice"""), {"invoice": invoice})
                    db.execute(text("set constraints all immediate"))
        with self.connection() as conn:
            self.bind(conn, company=self.other, actor=self.staff)
            self.assertEqual(conn.execute(text("select count(*) from test_sales_gst_links")).scalar_one(), 0)

    def test_requires_fresh_invoice_verified_reviewer_and_reconciled_components(self):
        cookie, mapping, _, _ = self.prepare_mapping()
        with self.connection() as conn:
            self.bind(conn)
            invoice = self.insert_invoice(conn)
            self.bind(conn, actor=self.staff)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.post(conn, invoice, mapping)
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            conn.execute(text("""update invoices set document_data=jsonb_set(
                document_data,'{lines,0,cgst}','"8.00"'::jsonb) where id=:invoice"""), {"invoice": invoice})
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.post(conn, invoice, mapping)
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.post(conn, invoice, mapping)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from gl_vouchers
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)

    def test_runtime_period_fence_also_affects_unallowlisted_tenants(self):
        for isolation in ("READ COMMITTED", "REPEATABLE READ"):
            for table in ("account_transactions", "receivable_payments", "receivables"):
                with self.subTest(isolation=isolation, table=table), self.scoped.connect() as conn:
                    conn = conn.execution_options(isolation_level=isolation)
                    with conn.begin():
                        conn.execute(text("set local role tenali_runtime"))
                        self.bind(conn, company=self.other, actor=self.staff)
                        statement = text(f"update {table} set company_id=company_id where false")
                        if isolation == "READ COMMITTED":
                            conn.execute(statement)
                        else:
                            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                                conn.execute(statement)
                            self.assertIn("READ COMMITTED", str(error.exception))

    def test_runtime_period_fence_waits_for_same_tenant_only(self):
        started = Queue()

        def update(company):
            with self.connection() as conn:
                self.bind(conn, company=company)
                conn.execute(text("set local statement_timeout='5s'"))
                started.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                conn.execute(text("update receivables set company_id=company_id where false"))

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
                    self.fail("Runtime receivable write did not wait for the tenant period lock")
                independent = pool.submit(update, self.other)
                started.get(timeout=5)
                independent.result(timeout=3)
                closer.commit()
                blocked.result(timeout=5)

    def test_three_tenant_intra_and_inter_state_postings_are_isolated(self):
        tenants = []
        for index in range(3):
            if index:
                fixture.BorrowingGLReviewPostgresTests.setUp(self)
            cookie, mapping, revenue, tax = self.prepare_mapping()
            doc = {"gst_registered": True, "subtotal": "100.00", "gst_total": "18.00", "total": "118.00",
                   "lines": [{"taxable": "100.00", "cgst": "0.00" if index == 1 else "9.00",
                              "sgst": "0.00" if index == 1 else "9.00",
                              "igst": "18.00" if index == 1 else "0.00",
                              "total": "118.00", "product_id": None, "variant_id": None}]}
            with self.connection() as conn:
                self.bind(conn)
                self.set_proof(conn, self.proof(conn, cookie))
                invoice = self.insert_invoice(conn, doc)
                voucher = self.post(conn, invoice, mapping).voucher_id
                output_accounts = conn.execute(text("""select cgst_account_id,sgst_account_id,igst_account_id
                    from sales_gst_mapping_reviews where id=:mapping"""), {"mapping": mapping}).one()
                credits = dict(conn.execute(text("""select account_id,credit from gl_lines
                    where voucher_id=:voucher"""), {"voucher": voucher}).all())
                for account, component in zip(output_accounts, ("cgst", "sgst", "igst")):
                    self.assertEqual(credits.get(account, 0), Decimal(doc["lines"][0][component]))
                conn.execute(text("set constraints all immediate"))
            tenants.append((self.company, self.owner, invoice, voucher, cookie))
        from app.services.general_ledger_interface import test_sales_gst_activity
        for index, (company, owner, invoice, voucher, cookie) in enumerate(tenants):
            with self.connection() as conn:
                self.bind(conn, company=company, actor=owner)
                self.set_proof(conn, self.proof(conn, cookie, company=company, actor=owner))
                rows = conn.execute(text("""select invoice_id,voucher_id from test_sales_gst_links""")).all()
                self.assertEqual([(r.invoice_id, r.voucher_id) for r in rows], [(invoice, voucher)])
                total = conn.execute(text("""select sum(debit),sum(credit) from gl_lines
                    where voucher_id=:voucher"""), {"voucher": voucher}).one()
                self.assertEqual(total, (118, 118))
                with Session(bind=conn) as db:
                    activity = test_sales_gst_activity(db, str(company), date(2026, 1, 1), date(2026, 1, 31))
                    self.assertEqual((activity["invoice_count"], activity["revenue"], activity["cgst"],
                                      activity["sgst"], activity["igst"]),
                                     (1, 100, 0 if index == 1 else 9, 0 if index == 1 else 9,
                                      18 if index == 1 else 0))
                for other_company, _, other_invoice, _, _ in tenants:
                    if other_company != company:
                        self.assertEqual(conn.execute(text("""select count(*) from test_sales_gst_links
                            where invoice_id=:invoice"""), {"invoice": other_invoice}).scalar_one(), 0)

    def test_api_creates_real_invoice_posts_gst_and_replays(self):
        from app.api.routes.general_ledger import get_source_coverage, get_test_sales_gst_activity, post_test_sales_gst_invoice
        from app.schemas.general_ledger_http import TestSalesGstInvoiceInput

        cookie, mapping, _, _ = self.prepare_mapping()
        with self.engine.begin() as conn:
            conn.execute(text("""update companies set gst_registered=true,gst_number='33ABCDE1234F1Z5',
                address='Synthetic seller',prices_include_gst=false where id=:company"""), {"company": self.company})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Synthetic service',18)"""), {"company": self.company})
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        payload = TestSalesGstInvoiceInput.model_validate({
            "mapping_id": str(mapping), "confirmation": "POST TEST GST SERVICE ONLY",
            "invoice": {"idempotency_key": str(uuid4()), "customer_party_id": str(self.party),
                        "invoice_date": "2026-01-01", "billing_address": "Synthetic buyer",
                        "place_of_supply": "33 - Tamil Nadu",
                        "lines": [{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": "100"}]},
        })
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_SALES_GST_ENABLED": "true",
                 "TENALI_TEST_SALES_GST_COMPANY_IDS": str(self.company), "TENALI_SALES_GL_ENABLED": "",
                 "TENALI_GL_RECONCILIATION_ENABLED": "true", "TENALI_SALES_GST_REVIEW_TEST_ENABLED": "true",
                 "TENALI_SALES_GST_REVIEW_TEST_COMPANY_IDS": str(self.company)}

        def call(command):
            with Session(self.scoped) as db:
                db.info.update(tenant_context=identity, tenali_managed_schema=True,
                               reviewer_proof_required=True, reviewer_cookie=cookie)
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(self.company), "actor": str(self.owner)})
                return post_test_sales_gst_invoice(command, request, db)

        with patch.dict(os.environ, flags):
            with self.assertRaises(HTTPException) as error:
                call(payload.model_copy(update={"mapping_id": uuid4()}))
            self.assertEqual(error.exception.status_code, 422)
            with self.engine.connect() as conn:
                self.assertEqual(conn.execute(text("select count(*) from invoices where company_id=:company"),
                                              {"company": self.company}).scalar_one(), 0)
            with ThreadPoolExecutor(max_workers=2) as pool:
                concurrent = list(pool.map(call, (payload, payload)))
            first = next(result for result in concurrent if not result["replayed"])
            replay = next(result for result in concurrent if result["replayed"])
            with self.assertRaises(HTTPException) as error:
                call(payload.model_copy(update={"mapping_id": uuid4()}))
            self.assertEqual(error.exception.status_code, 409)
            with Session(self.scoped) as db:
                db.info.update(tenant_context=identity, tenali_managed_schema=True,
                               reviewer_proof_required=True, reviewer_cookie=cookie)
                activity = get_test_sales_gst_activity(date(2026, 1, 1), date(2026, 1, 31), request, db)
                self.assertEqual((activity["invoice_count"], activity["cgst"], activity["sgst"]), (1, "9.00", "9.00"))
                coverage = get_source_coverage(date(2026, 1, 31), request, db)
                sales = next(item for item in coverage["items"] if item["source"] == "sales_invoices")
                self.assertEqual((sales["total"], sales["linked_to_posted_voucher"]), (1, 1))
        self.assertFalse(first["replayed"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(first["voucher_id"], replay["voucher_id"])
        self.assertEqual(str(first["invoice"]["id"]), str(replay["invoice"]["id"]))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from test_sales_gst_links
                where company_id=:company"""), {"company": self.company}).scalar_one(), 1)
            self.assertEqual(conn.execute(text("""select sum(debit),sum(credit) from gl_lines
                where voucher_id=:id"""), {"id": first["voucher_id"]}).one(), (118, 118))
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.general_ledger_interface import source_coverage, test_sales_gst_activity, trial_balance
        from app.services.collections_service import CollectionsService
        from app.schemas.collections import ReceivablePaymentCreate, ReceivableStatusUpdate
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            with Session(bind=conn) as db:
                db.info["tenant_context"] = identity
                coverage = source_coverage(db, str(self.company), date(2026, 1, 31))
                sales = next(item for item in coverage["items"] if item["source"] == "sales_invoices")
                self.assertEqual((sales["total"], sales["linked_to_posted_voucher"]), (1, 1))
                activity = test_sales_gst_activity(db, str(self.company), date(2026, 1, 1), date(2026, 1, 1))
                self.assertEqual((activity["invoice_count"], activity["voucher_count"], activity["revenue"],
                                  activity["cgst"], activity["sgst"], activity["igst"]), (1, 1, 100, 9, 9, 0))
                with self.assertRaises(HTTPException) as error:
                    test_sales_gst_activity(db, str(self.other), date(2026, 1, 1), date(2026, 1, 31))
                self.assertEqual(error.exception.status_code, 403)
                receivable = db.execute(text("select id from receivables where invoice_id=:invoice"),
                                        {"invoice": first["invoice"]["id"]}).scalar_one()
                collections = CollectionsService(db)
                for operation in (
                    lambda: collections.collect_receivable(str(receivable), str(self.company),
                        ReceivablePaymentCreate(amount=1, account_id=self.asset, payment_mode="cash",
                                                idempotency_key=str(uuid4())), commit=False),
                    lambda: collections.update_receivable_status(str(receivable), str(self.company),
                        ReceivableStatusUpdate(status="UNPAID"), commit=False),
                ):
                    with self.assertRaises(HTTPException) as error:
                        operation()
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn("not supported", error.exception.detail)
                with self.assertRaises(HTTPException) as error:
                    cancel_document(db, str(self.company), "invoice", str(first["invoice"]["id"]),
                                    Cancellation(reason="Early", cancellation_date=date(2025, 12, 31)), commit=False)
                self.assertEqual(error.exception.status_code, 422)
                db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                    values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
                with self.assertRaises(HTTPException) as error:
                    cancel_document(db, str(self.company), "invoice", str(first["invoice"]["id"]),
                                    Cancellation(reason="Closed", cancellation_date=date(2026, 1, 3)), commit=False)
                self.assertEqual(error.exception.status_code, 422)
                self.assertEqual(db.execute(text("""select count(*) from gl_vouchers
                    where company_id=:company and reversal_of=:voucher"""),
                    {"company": self.company, "voucher": first["voucher_id"]}).scalar_one(), 0)
                with patch("app.services.document_cancellation.book_stock", side_effect=RuntimeError("test failure")):
                    with self.assertRaisesRegex(RuntimeError, "test failure"), db.begin_nested():
                        cancel_document(db, str(self.company), "invoice", str(first["invoice"]["id"]),
                                        Cancellation(reason="Test", cancellation_date=date(2026, 1, 2)), commit=False)
                self.assertEqual(db.execute(text("""select count(*) from gl_vouchers
                    where company_id=:company and reversal_of=:voucher"""),
                    {"company": self.company, "voucher": first["voucher_id"]}).scalar_one(), 0)
                db.commit()
        def cancel(_):
            with Session(self.scoped) as db:
                db.info.update(tenant_context=identity, tenali_managed_schema=True)
                return cancel_document(db, str(self.company), "invoice", str(first["invoice"]["id"]),
                                       Cancellation(reason="Test", cancellation_date=date(2026, 1, 2)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(cancel, range(2)))
        self.assertEqual([item["status"] for item in results], ["CANCELLED", "CANCELLED"])
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            with Session(bind=conn) as db:
                db.info["tenant_context"] = identity
                rows = conn.execute(text("""select v.source_type,v.reversal_of,sum(l.debit),sum(l.credit)
                    from gl_vouchers v join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                    where v.company_id=:company and v.reversal_of=:voucher group by v.id"""),
                    {"company": self.company, "voucher": first["voucher_id"]}).one()
                self.assertEqual(tuple(rows), ("test_sales_gst_cancellation", first["voucher_id"], 118, 118))
                report = trial_balance(db, str(self.company), date(2026, 1, 31), all_posted=True)
                self.assertEqual((report["debit_total"], report["credit_total"]), (0, 0))
                activity = test_sales_gst_activity(db, str(self.company), date(2026, 1, 1), date(2026, 1, 2))
                self.assertEqual((activity["invoice_count"], activity["voucher_count"], activity["revenue"],
                                  activity["cgst"], activity["sgst"], activity["igst"]), (1, 2, 0, 0, 0, 0))
                reversal = test_sales_gst_activity(db, str(self.company), date(2026, 1, 2), date(2026, 1, 2))
                self.assertEqual((reversal["invoice_count"], reversal["voucher_count"], reversal["revenue"],
                                  reversal["cgst"], reversal["sgst"], reversal["igst"]), (1, 1, -100, -9, -9, 0))
                with self.assertRaises(HTTPException):
                    test_sales_gst_activity(db, str(self.company), date(2026, 1, 2), date(2026, 1, 1))
                db.commit()
        with self.connection() as conn:
            self.bind(conn)
            with Session(bind=conn) as db:
                db.info["tenant_context"] = identity
                retry = cancel_document(db, str(self.company), "invoice", str(first["invoice"]["id"]),
                                        Cancellation(reason="Test", cancellation_date=date(2026, 1, 2)), commit=False)
                self.assertEqual(retry["status"], "CANCELLED")
                with self.assertRaises(HTTPException) as error:
                    cancel_document(db, str(self.company), "invoice", str(first["invoice"]["id"]),
                                    Cancellation(reason="Changed", cancellation_date=date(2026, 1, 2)), commit=False)
                self.assertEqual(error.exception.status_code, 409)
        with patch.dict(os.environ, {**flags, "TENALI_TEST_SALES_GST_ENABLED": ""}):
            with self.assertRaises(HTTPException) as error:
                call(payload)
            self.assertEqual(error.exception.status_code, 404)

