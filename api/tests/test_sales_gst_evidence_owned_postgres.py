"""Sales GST inspection tests on the runner-owned restricted PostgreSQL cluster."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import json
import os
from queue import Queue
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

import test_089_reviewer_proof_gate_owned_postgres as proof
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class SalesGstEvidenceTests(unittest.TestCase):
    revision_target = "089_reviewer_proof_gate"
    setUpClass = classmethod(proof.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof.ReviewerGateTests.tearDownClass.__func__)
    insert_session = proof.ReviewerGateTests.insert_session

    def setUp(self):
        fixture.BorrowingGLReviewPostgresTests.setUp(self)
        self.invoice = uuid4()
        self.document = {
            "gst_registered": True, "subtotal": "100.00", "gst_total": "18.00", "total": "118.00",
            "lines": [{"taxable": "100.00", "cgst": "9.00", "sgst": "9.00", "igst": "0.00",
                       "total": "118.00"}],
        }
        with self.engine.begin() as conn:
            conn.execute(text("""insert into invoices
                (id,company_id,invoice_number,customer_party_id,invoice_date,subtotal,gst_total,total,document_data)
                values(:id,:company,:number,:party,'2026-01-01',100,18,118,cast(:doc as jsonb))"""),
                {"id": self.invoice, "company": self.company, "number": str(self.invoice),
                 "party": self.party, "doc": json.dumps(self.document)})

    @contextmanager
    def reviewer(self, cookie, company=None, actor=None, role="owner", proof_required=True):
        with Session(self.scoped) as db:
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("select set_config('app.tenant_id',:company,true),set_config('app.actor_user_id',:actor,true)"),
                       {"company": str(company or self.company), "actor": str(actor or self.owner)})
            db.info.update(tenant_context={"company_id": str(company or self.company),
                                           "user_id": str(actor or self.owner), "role": role},
                           reviewer_proof_required=proof_required, reviewer_cookie=cookie)
            yield db
            db.rollback()

    def test_scoped_reviewer_reads_components_and_period_without_posting(self):
        from app.services.sales_gst_evidence import inspect_invoice

        cookie, _ = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,'2026-01-01','2026-01-31',true)"""), {"company": self.company})
        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true"}), self.reviewer(cookie) as db:
            evidence = inspect_invoice(db, self.invoice)
            self.assertEqual((evidence.subtotal, evidence.cgst, evidence.sgst, evidence.igst, evidence.total),
                             tuple(map(Decimal, ("100", "9", "9", "0", "118"))))
            self.assertEqual(evidence.invoice_date, date(2026, 1, 1))
            self.assertTrue(evidence.period_closed)
            self.assertFalse(evidence.product_lines_present)
            self.assertEqual([(line.taxable, line.cgst, line.sgst, line.igst) for line in evidence.lines],
                             [tuple(map(Decimal, ("100", "9", "9", "0")))])
            self.assertFalse(evidence.invoice_cash_transaction_present)
            self.assertFalse(evidence.receivable_payment_present)
            self.assertFalse(evidence.sales_voucher_link_present)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)
            self.assertIsNone(conn.execute(text("select sales_gl_voucher_id from invoices where id=:invoice"),
                                           {"invoice": self.invoice}).scalar_one())

    def test_company_update_preserves_omitted_gst_registration(self):
        from app.schemas.company import CompanyUpdate
        from app.services.company_service import CompanyService

        slug = f"gst-test-{self.company.hex}"
        with self.engine.begin() as conn:
            conn.execute(text("""update companies set tenant_slug=:slug,gst_registered=false
                where id=:company"""), {"company": self.company, "slug": slug})
            conn.execute(text("""insert into tenant_slug_aliases(company_id,tenant_slug)
                values(:company,:slug)"""), {"company": self.company, "slug": slug})
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            result = CompanyService(db).update(CompanyUpdate(company_name="Updated tenant"), str(self.company))
            self.assertFalse(result["gst_registered"])
            result = CompanyService(db).update(
                CompanyUpdate(company_name="Updated tenant", gst_registered=True), str(self.company))
            self.assertTrue(result["gst_registered"])
            result = CompanyService(db).update(
                CompanyUpdate(company_name="Updated tenant", gst_registered=False), str(self.company))
            self.assertFalse(result["gst_registered"])

    def test_receipt_history_is_visible_even_when_header_is_unpaid_and_payment_reversed(self):
        from app.services.sales_gst_evidence import inspect_invoice

        cookie, _ = self.insert_session()
        receivable, account = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": account, "company": self.company})
            conn.execute(text("""insert into receivables(id,company_id,party_id,invoice_id,amount_due)
                values(:id,:company,:party,:invoice,118)"""),
                {"id": receivable, "company": self.company, "party": self.party, "invoice": self.invoice})
            conn.execute(text("""insert into receivable_payments
                (company_id,receivable_id,amount,payment_mode,reversed_at)
                values(:company,:receivable,10,'bank',now())"""),
                {"company": self.company, "receivable": receivable})
            conn.execute(text("""insert into account_transactions
                (company_id,to_account_id,amount,transaction_date,source_type,source_id)
                values(:company,:account,10,'2026-01-01','invoice',:invoice)"""),
                {"company": self.company, "account": account, "invoice": self.invoice})
        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true"}), self.reviewer(cookie) as db:
            evidence = inspect_invoice(db, self.invoice)
            self.assertEqual(evidence.amount_received, Decimal(0))
            self.assertTrue(evidence.invoice_cash_transaction_present)
            self.assertTrue(evidence.receivable_payment_present)
            self.assertFalse(evidence.sales_voucher_link_present)

    def test_foreign_payment_does_not_appear_as_tenant_evidence(self):
        from app.services.sales_gst_evidence import inspect_invoice

        cookie, _ = self.insert_session()
        receivable, other_invoice = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.other})
            conn.execute(text("""insert into invoices
                (id,company_id,invoice_number,customer_party_id,invoice_date,subtotal,gst_total,total,document_data)
                values(:id,:company,:number,:party,'2026-01-01',100,18,118,cast(:doc as jsonb))"""),
                {"id": other_invoice, "company": self.other, "number": str(other_invoice),
                 "party": self.other_party, "doc": json.dumps(self.document)})
            conn.execute(text("""insert into receivables(id,company_id,party_id,invoice_id,amount_due)
                values(:id,:company,:party,:invoice,118)"""),
                {"id": receivable, "company": self.other, "party": self.other_party, "invoice": other_invoice})
            conn.execute(text("""insert into receivable_payments
                (company_id,receivable_id,amount,payment_mode)
                values(:company,:receivable,10,'bank')"""),
                {"company": self.other, "receivable": receivable})
        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true"}), self.reviewer(cookie) as db:
            self.assertFalse(inspect_invoice(db, self.invoice).receivable_payment_present)

    def test_preserves_each_line_component_and_product_indicator(self):
        from app.services.sales_gst_evidence import inspect_invoice

        cookie, _ = self.insert_session()
        doc = json.loads(json.dumps(self.document))
        doc["lines"] = [
            {"taxable": "40.00", "cgst": "3.60", "sgst": "3.60", "igst": "0.00", "total": "47.20"},
            {"taxable": "60.00", "cgst": "5.40", "sgst": "5.40", "igst": "0.00",
             "total": "70.80", "variant_id": str(uuid4())},
        ]
        with self.engine.begin() as conn:
            conn.execute(text("update invoices set document_data=cast(:doc as jsonb) where id=:id"),
                         {"doc": json.dumps(doc), "id": self.invoice})
        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true"}), self.reviewer(cookie) as db:
            evidence = inspect_invoice(db, self.invoice)
            self.assertEqual([(line.taxable, line.cgst, line.sgst, line.product_or_variant_present)
                              for line in evidence.lines],
                             [(Decimal("40"), Decimal("3.60"), Decimal("3.60"), False),
                              (Decimal("60"), Decimal("5.40"), Decimal("5.40"), True)])
            self.assertTrue(evidence.product_lines_present)

    def test_disabled_forged_and_cross_tenant_reviewer_are_rejected(self):
        from app.services.sales_gst_evidence import inspect_invoice

        cookie, _ = self.insert_session()
        other_invoice = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.other})
            conn.execute(text("""insert into invoices
                (id,company_id,invoice_number,customer_party_id,invoice_date,subtotal,gst_total,total,document_data)
                values(:id,:company,:number,:party,'2026-01-01',100,18,118,cast(:doc as jsonb))"""),
                {"id": other_invoice, "company": self.other, "number": str(other_invoice),
                 "party": self.other_party, "doc": json.dumps(self.document)})
        with self.reviewer(cookie) as db, patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": ""}):
            with self.assertRaises(HTTPException) as error:
                inspect_invoice(db, self.invoice)
            self.assertEqual(error.exception.status_code, 404)
        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true"}):
            for bad_cookie, company, actor, role, required, status in (
                (cookie, None, None, "staff", True, 403),
                (cookie, None, None, "owner", False, 403),
                (cookie, self.other, None, "owner", True, 403),
                (cookie, None, self.staff, "owner", True, 403),
            ):
                with self.subTest(status=status, company=company, actor=actor), \
                     self.reviewer(bad_cookie, company, actor, role, required) as db:
                    with self.assertRaises(HTTPException) as error:
                        inspect_invoice(db, self.invoice)
                    self.assertEqual(error.exception.status_code, status)
            with self.reviewer(cookie) as db:
                with self.assertRaises(HTTPException) as error:
                    inspect_invoice(db, other_invoice)
                self.assertEqual(error.exception.status_code, 404)

    def test_reads_real_intra_and_interstate_invoice_documents(self):
        from app.schemas.billing import InvoiceCreate
        from app.services.billing_service import BillingService
        from app.services.sales_gst_evidence import inspect_invoice

        with self.engine.begin() as conn:
            conn.execute(text("""update companies set gst_registered=true,gst_number='33ABCDE1234F1Z5',
                address='Synthetic seller',prices_include_gst=false where id=:company"""), {"company": self.company})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Synthetic service',18)"""), {"company": self.company})
        cookie, _ = self.insert_session()
        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true", "TENALI_SALES_GL_ENABLED": ""}):
            for place, expected in (("33 - Tamil Nadu", ("9", "9", "0")),
                                    ("29 - Karnataka", ("0", "0", "18"))):
                with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                    invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                        customer_party_id=self.party, invoice_date=date(2026, 1, 1), billing_address="Buyer",
                        place_of_supply=place, idempotency_key=str(uuid4()),
                        lines=[{"description": "Service", "hsn": "9983", "quantity": "1", "rate": "100"}]),
                        commit=False)
                with self.reviewer(cookie) as db:
                    evidence = inspect_invoice(db, invoice["id"])
                    self.assertEqual((evidence.cgst, evidence.sgst, evidence.igst), tuple(map(Decimal, expected)))

    def test_rejects_bad_snapshot_totals_and_identifies_product_lines(self):
        from app.services.sales_gst_evidence import inspect_invoice

        cookie, _ = self.insert_session()
        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true"}):
            for key, value in (("cgst", "8.00"), ("sgst", "NaN"), ("igst", 0.1), ("total", "117.99")):
                doc = json.loads(json.dumps(self.document))
                doc["lines"][0][key] = value
                with self.engine.begin() as conn:
                    conn.execute(text("update invoices set document_data=cast(:doc as jsonb) where id=:id"),
                                 {"doc": json.dumps(doc), "id": self.invoice})
                with self.reviewer(cookie) as db, self.assertRaises(HTTPException) as error:
                    inspect_invoice(db, self.invoice)
                self.assertEqual(error.exception.status_code, 422)
            doc = json.loads(json.dumps(self.document))
            doc["lines"][0]["product_id"] = str(uuid4())
            with self.engine.begin() as conn:
                conn.execute(text("update invoices set document_data=cast(:doc as jsonb) where id=:id"),
                             {"doc": json.dumps(doc), "id": self.invoice})
            with self.reviewer(cookie) as db:
                self.assertTrue(inspect_invoice(db, self.invoice).product_lines_present)

    def test_inspection_waits_for_period_close(self):
        from app.services.sales_gst_evidence import inspect_invoice

        cookie, _ = self.insert_session()
        pids = Queue()

        def inspect():
            with self.reviewer(cookie) as db:
                pids.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return inspect_invoice(db, self.invoice)

        with patch.dict(os.environ, {"TENALI_SALES_GST_EVIDENCE_ENABLED": "true"}), \
             ThreadPoolExecutor(max_workers=1) as pool, self.engine.connect() as conn:
            transaction = conn.begin()
            blocker = conn.execute(text("select pg_backend_pid()")).scalar_one()
            conn.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
                         {"key": f"gl-period:{self.company}"})
            future = pool.submit(inspect)
            pid = pids.get(timeout=5)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                with self.engine.connect() as observer:
                    if blocker in observer.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one():
                        break
                time.sleep(0.02)
            else:
                self.fail("Inspection did not wait for the period lock")
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,'2026-01-01','2026-01-31',true)"""), {"company": self.company})
            transaction.commit()
            self.assertTrue(future.result(timeout=10).period_closed)
