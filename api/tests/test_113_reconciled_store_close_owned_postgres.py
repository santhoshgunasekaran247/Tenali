"""Source-derived store closes on a disposable PostgreSQL cluster."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date, timedelta
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_111_accountant_store_day_close_owned_postgres as support
import test_108_test_goods_sale_owned_postgres as goods_support
from app.schemas.general_ledger_http import StoreDailyCloseInput, StoreDailyClosePrepareInput, StoreDailyCloseReversalInput
from app.services import store_daily_closing


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ReconciledStoreCloseTests(unittest.TestCase):
    revision_target = "113_reconciled_store_close"
    setUpClass = classmethod(support.AccountantStoreDailyCloseTests.setUpClass.__func__)
    tearDownClass = classmethod(support.AccountantStoreDailyCloseTests.tearDownClass.__func__)
    setUp = support.AccountantStoreDailyCloseTests.setUp
    session = support.AccountantStoreDailyCloseTests.session
    enabled = support.AccountantStoreDailyCloseTests.enabled

    def invoice(self, db, *, tax=True, goods=False):
        identity = uuid4()
        db.execute(text("""insert into invoices(id,company_id,store_id,invoice_number,customer_party_id,
            invoice_date,subtotal,gst_total,total,document_data)
            values(:id,:company,:store,:number,:customer,current_date,100,:gst,:total,cast(:data as jsonb))"""),
            {"id": identity, "company": self.company, "store": self.store, "number": str(identity),
             "customer": self.customer, "gst": 18 if tax else 0, "total": 118 if tax else 100,
             "data": json.dumps({"lines": [{"description": "Service", "cgst": "9" if tax else "0",
                 "sgst": "9" if tax else "0", "igst": "0", **({"product_id": str(uuid4())} if goods else {})}]})})
        return identity

    def inputs(self):
        return StoreDailyClosePrepareInput(store_id=self.store, business_date=date.today(),
            receivable_account_id=self.asset, revenue_account_id=self.income,
            cgst_account_id=self.liability, sgst_account_id=self.liability)

    def close(self, db, preview):
        return store_daily_closing.create(db, self.company, StoreDailyCloseInput(
            **self.inputs().model_dump(), source_hash=preview["source_hash"], confirmation="CLOSE STORE DAY"))

    def tender(self, db, invoice, *, day=None, account=None):
        if account is None:
            account = uuid4()
            db.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Store till','cash')"""), {"id": account, "company": self.company})
            db.execute(text("""insert into cash_gl_mappings(company_id,account_id,ledger_account_id)
                values(:company,:account,:ledger)"""),
                {"company": self.company, "account": account, "ledger": self.bank})
        db.execute(text("""insert into account_transactions(company_id,store_id,to_account_id,amount,
            payment_mode,transaction_date,source_type,source_id)
            values(:company,:store,:account,50,'cash',:day,'invoice',:invoice)"""),
            {"company": self.company, "store": None, "account": account,
             "day": day or date.today(), "invoice": invoice})
        return account

    def add_bank(self, db):
        self.bank = uuid4()
        db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
            values(:id,:company,'CASH','Store cash','asset')"""), {"id": self.bank, "company": self.company})

    def test_exact_tax_and_receipt_journal_replay_freeze_and_reversal(self):
        with self.enabled(), self.session(role="accountant") as db:
            self.add_bank(db)
            invoice = self.invoice(db)
            account = self.tender(db, invoice)
            preview = store_daily_closing.prepare(db, self.company, self.inputs())
            self.assertEqual(preview["totals"]["sales"], "118.00")
            self.assertEqual(preview["totals"]["cgst"], "9.00")
            posted = self.close(db, preview)
            self.assertTrue(self.close(db, preview)["replayed"])
            lines = db.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:id"""),
                {"company": self.company, "id": posted["voucher_id"]}).all()
            self.assertCountEqual([tuple(row) for row in lines],
                [(self.asset, 68, 0), (self.bank, 50, 0), (self.income, 0, 100), (self.liability, 0, 18)])
            for sql in ("update invoices set total=119 where id=:invoice",
                        "update store_daily_closes set source_snapshot='{}' where id=:close",
                        "update account_transactions set amount=51 where source_id=:invoice"):
                with self.assertRaises(DBAPIError), db.begin_nested():
                    db.execute(text(sql), {"invoice": invoice, "close": posted["id"]})
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into invoices(company_id,invoice_number,customer_party_id)
                    values(:company,'NO-EXPLICIT-STORE',:customer)"""),
                    {"company": self.company, "customer": self.customer})
            db.execute(text("update invoices set amount_received=50 where id=:id"), {"id": invoice})
            self.tender(db, invoice, day=date.today() + timedelta(days=1), account=account)
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.tender(db, invoice, account=account)
            reversal = store_daily_closing.reverse(db, self.company, posted["id"],
                StoreDailyCloseReversalInput(voucher_date=date.today(), reason="Correct source records"))
            self.assertIsNotNone(reversal["reversal_voucher_id"])
            db.execute(text("update invoices set total=118 where id=:id"), {"id": invoice})

    def test_empty_day_has_no_fabricated_voucher_and_can_reopen(self):
        with self.enabled(), self.session(role="accountant") as db:
            preview = store_daily_closing.prepare(db, self.company, self.inputs())
            self.assertFalse(preview["posting_required"])
            result = self.close(db, preview)
            self.assertIsNone(result["voucher_id"])
            self.assertTrue(self.close(db, preview)["replayed"])
            reopened = store_daily_closing.reverse(db, self.company, result["id"],
                StoreDailyCloseReversalInput(voucher_date=date.today(), reason="Reopen empty day"))
            self.assertIsNone(reopened["reversal_voucher_id"])
            self.invoice(db, tax=False)

    def test_changed_sources_manual_totals_and_unvalued_goods_are_rejected(self):
        with self.enabled(), self.session(role="accountant") as db:
            preview = store_daily_closing.prepare(db, self.company, self.inputs())
            self.invoice(db, tax=False)
            with self.assertRaises(HTTPException) as stale:
                self.close(db, preview)
            self.assertEqual(stale.exception.status_code, 409)
            with self.assertRaises(HTTPException) as manual:
                store_daily_closing.create(db, self.company,
                    support.AccountantStoreDailyCloseTests.payload(self))
            self.assertEqual(manual.exception.status_code, 422)
            self.invoice(db, tax=False, goods=True)
            with self.assertRaises(HTTPException) as goods:
                store_daily_closing.prepare(db, self.company, self.inputs())
            self.assertIn("COGS", goods.exception.detail)

    def test_cannot_commit_required_close_without_its_voucher(self):
        with self.enabled(), self.session(role="accountant") as db:
            self.invoice(db, tax=False)
            preview = store_daily_closing.prepare(db, self.company, self.inputs())
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into store_daily_closes(company_id,store_id,business_date,
                    attempt,payload_hash,created_by,source_snapshot)
                    values(:company,:store,current_date,1,:hash,:actor,cast(:snapshot as jsonb))"""),
                    {"company": self.company, "store": self.store, "hash": preview["source_hash"],
                     "actor": self.owner, "snapshot": json.dumps(preview)})
                db.execute(text("set constraints store_close_complete immediate"))

    def test_waiting_invoice_writer_rechecks_committed_close(self):
        closed, release, writing = Event(), Event(), Event()
        with self.session(role="accountant") as db:
            invoice = self.invoice(db, tax=False)

        def closing():
            with self.enabled(), self.session(role="accountant") as db:
                self.close(db, store_daily_closing.prepare(db, self.company, self.inputs()))
                closed.set()
                if not release.wait(5):
                    raise AssertionError("Close test release timed out")

        def changing():
            with self.session(role="accountant") as db:
                writing.set()
                db.execute(text("update invoices set total=101 where id=:id"), {"id": invoice})

        with ThreadPoolExecutor(max_workers=2) as workers:
            closer = workers.submit(closing)
            self.assertTrue(closed.wait(5))
            writer = workers.submit(changing)
            try:
                self.assertTrue(writing.wait(5))
                with self.assertRaises(FutureTimeout):
                    writer.result(timeout=0.15)
            finally:
                release.set()
            closer.result(timeout=5)
            with self.assertRaises(DBAPIError):
                writer.result(timeout=5)


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PostedGoodsCloseTests(unittest.TestCase):
    revision_target = "113_reconciled_store_close"
    setUpClass = classmethod(goods_support.TestGoodsSaleOwnedPostgres.setUpClass.__func__)
    tearDownClass = classmethod(goods_support.TestGoodsSaleOwnedPostgres.tearDownClass.__func__)
    setUp = goods_support.TestGoodsSaleOwnedPostgres.setUp
    session = goods_support.TestGoodsSaleOwnedPostgres.session
    product = goods_support.TestGoodsSaleOwnedPostgres.product
    create_review = goods_support.TestGoodsSaleOwnedPostgres.create_review
    insert_session = goods_support.TestGoodsSaleOwnedPostgres.insert_session
    proof = goods_support.TestGoodsSaleOwnedPostgres.proof
    set_proof = goods_support.TestGoodsSaleOwnedPostgres.set_proof
    allowlist = goods_support.TestGoodsSaleOwnedPostgres.allowlist
    fence = goods_support.TestGoodsSaleOwnedPostgres.fence
    _opening_voucher = goods_support.TestGoodsSaleOwnedPostgres._opening_voucher
    _api_context = goods_support.TestGoodsSaleOwnedPostgres._api_context
    insert_mapping = goods_support.TestGoodsSaleOwnedPostgres.insert_mapping
    permit = goods_support.TestGoodsSaleOwnedPostgres.permit
    payload = goods_support.TestGoodsSaleOwnedPostgres.payload
    post = goods_support.TestGoodsSaleOwnedPostgres.post

    def test_linked_goods_sale_and_cogs_are_not_posted_twice(self):
        with patch.dict(os.environ, self.flags):
            self.post()
        with patch.dict(os.environ, {"TENALI_STORE_DAILY_CLOSE_ENABLED": "true",
             "TENALI_STORE_DAILY_CLOSE_COMPANY_IDS": str(self.company)}), self.session() as db:
            payload = StoreDailyClosePrepareInput(store_id=self.source_store, business_date=self.day)
            preview = store_daily_closing.prepare(db, self.company, payload)
            self.assertEqual(preview["totals"]["already_posted_sales"], "10.00")
            self.assertEqual(preview["totals"]["new_sales"], "0.00")
            from app.services.general_ledger_interface import source_coverage
            coverage = source_coverage(db, str(self.company), self.day)
            sales = next(row for row in coverage["items"] if row["source"] == "sales_invoices")
            self.assertEqual((sales["total"], sales["linked_to_posted_voucher"]), (1, 1))
            before = db.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                {"company": self.company}).scalar_one()
            closed = store_daily_closing.create(db, self.company, StoreDailyCloseInput(
                **payload.model_dump(), source_hash=preview["source_hash"], confirmation="CLOSE STORE DAY"))
            self.assertIsNone(closed["voucher_id"])
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                       {"company": self.company}).scalar_one(), before)
