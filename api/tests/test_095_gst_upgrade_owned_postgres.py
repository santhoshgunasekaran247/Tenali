"""Verify revision 095 upgrades previously posted test GST invoices."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text

import test_094_test_gst_service_owned_postgres as gst
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class GstCollectionUpgradeTests(unittest.TestCase):
    revision_target = "094_test_gst_service"
    setUpClass = classmethod(gst.TestGstServicePosting.setUpClass.__func__)
    tearDownClass = classmethod(gst.TestGstServicePosting.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp
    session = fixture.BorrowingGLReviewPostgresTests.session
    connection = gst.TestGstServicePosting.connection
    insert_session = gst.TestGstServicePosting.insert_session
    bind = gst.TestGstServicePosting.bind
    proof = gst.TestGstServicePosting.proof
    set_proof = gst.TestGstServicePosting.set_proof
    prepare_mapping = gst.TestGstServicePosting.prepare_mapping
    insert_invoice = gst.TestGstServicePosting.insert_invoice
    post = gst.TestGstServicePosting.post

    def test_existing_gst_invoice_supports_collection_after_upgrade(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.accounts_service import AccountsService
        from app.services.collections_service import CollectionsService

        cookie, mapping, _, _ = self.prepare_mapping()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            invoice = self.insert_invoice(conn)
            conn.execute(text("""update invoices set store_id=(
                select id from stores where company_id=:company and is_default) where id=:invoice"""),
                {"company": self.company, "invoice": invoice})
            voucher = self.post(conn, invoice, mapping).voucher_id
            receivable = conn.execute(text("select id from receivables where invoice_id=:id"),
                                      {"id": invoice}).scalar_one()

        config = Config(str(fixture.ROOT / "api" / "alembic.ini"))
        config.set_main_option("script_location", str(fixture.ROOT / "api" / "alembic"))
        command.upgrade(config, "095_test_gst_collections")
        bank, bank_ledger = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ledger,:company,'BANK','Bank','asset')"""),
                {"ledger": bank_ledger, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:bank,:company,'Bank','bank')"""), {"bank": bank, "company": self.company})
            conn.execute(text("""insert into cash_gl_mappings(company_id,account_id,ledger_account_id)
                values(:company,:bank,:ledger)"""),
                {"company": self.company, "bank": bank, "ledger": bank_ledger})
            conn.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": self.company})
            conn.execute(text("""insert into test_gst_collection_allowlist(company_id,reason)
                values(:company,'Disposable upgrade test')"""), {"company": self.company})
            self.assertEqual(conn.execute(text("""select voucher_id from test_sales_gst_links
                where company_id=:company and invoice_id=:invoice"""),
                {"company": self.company, "invoice": invoice}).scalar_one(), voucher)
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_TEST_SALES_GST_ENABLED": "true", "TENALI_TEST_GST_COLLECTION_ENABLED": "true",
                 "TENALI_TEST_SALES_GST_COMPANY_IDS": str(self.company),
                 "TENALI_TEST_GST_COLLECTION_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags):
            with self.session() as db:
                payment = CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                    ReceivablePaymentCreate(amount=Decimal("10"), account_id=bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="upgrade-collection"), commit=False)
            with self.session() as db:
                transaction = db.execute(text("""select transaction_id from test_gst_collection_links
                    where payment_id=:payment"""), {"payment": payment["id"]}).scalar_one()
                AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
            with self.session() as db:
                self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                            {"id": invoice}).scalar_one(), 0)
