"""Verify service purchase payments survive an upgrade to revision 095."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text

import test_091_purchase_service_retry_owned_postgres as support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class PurchasePaymentUpgradeTests(unittest.TestCase):
    revision_target = "094_test_gst_service"
    upgrade_target = "095_test_gst_collections"
    setUpClass = classmethod(support.PurchaseServiceRetry091Tests.setUpClass.__func__)
    tearDownClass = classmethod(support.PurchaseServiceRetry091Tests.tearDownClass.__func__)
    setUp = support.PurchaseServiceRetry091Tests.setUp
    session = fixture.BorrowingGLReviewPostgresTests.session
    connection = support.PurchaseServiceRetry091Tests.connection
    insert_session = support.PurchaseServiceRetry091Tests.insert_session
    bind = support.PurchaseServiceRetry091Tests.bind
    proof = support.PurchaseServiceRetry091Tests.proof
    set_proof = support.PurchaseServiceRetry091Tests.set_proof
    allow = support.PurchaseServiceRetry091Tests.allow
    activate = support.PurchaseServiceRetry091Tests.activate
    purchase_session = support.PurchaseServiceRetry091Tests.purchase_session
    payload = support.PurchaseServiceRetry091Tests.payload

    def test_existing_purchase_payment_and_reversal_after_upgrade(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.schemas.purchases import PurchasePaymentCreate, PurchasePaymentListResponse
        from app.services.accounts_service import AccountsService
        from app.services.purchases_service import PurchasesService

        with self.purchase_session() as db:
            purchase = PurchasesService(db).create_purchase(
                str(self.company), self.payload(str(uuid4()), "100"), commit=False)
            db.commit()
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
            conn.execute(text("""insert into purchase_payment_gl_test_allowlist(company_id,reason)
                values(:company,'Disposable upgrade test')"""), {"company": self.company})
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_PURCHASE_GL_ENABLED": "true", "TENALI_PURCHASE_PAYMENT_GL_ENABLED": "true",
                 "TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS": str(self.company)}

        def pay(amount, key):
            with self.session() as db:
                return PurchasesService(db).add_purchase_payment(str(purchase["id"]), str(self.company),
                    PurchasePaymentCreate(amount=Decimal(amount), account_id=bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key=key), commit=False)

        with patch.dict(os.environ, flags):
            pay("30", "before-upgrade")
            with self.session() as db:
                original = db.execute(text("""select t.id, t.cash_gl_voucher_id
                    from purchase_payments p join account_transactions t
                      on t.company_id=p.company_id and t.source_id=p.id
                    where p.company_id=:company and p.idempotency_key='before-upgrade'
                      and t.source_type='purchase_payment'"""), {"company": self.company}).one()
                history = PurchasePaymentListResponse.model_validate(
                    PurchasesService(db).list_purchase_payments(str(purchase["id"]), str(self.company), page_size=5))
                self.assertIsNone(history.items[0].test_gst_transaction_id)
            config = Config(str(fixture.ROOT / "api" / "alembic.ini"))
            config.set_main_option("script_location", str(fixture.ROOT / "api" / "alembic"))
            command.upgrade(config, self.upgrade_target)
            with self.session() as db:
                self.assertEqual(db.execute(text("select cash_gl_voucher_id from account_transactions where id=:id"),
                                            {"id": original.id}).scalar_one(), original.cash_gl_voucher_id)
            pay("20", "after-upgrade")
            with self.session() as db:
                AccountsService(db).reverse_transaction(str(original.id), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
            with self.session() as db:
                self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                            {"id": purchase["id"]}).scalar_one(), Decimal("20"))
                history = PurchasePaymentListResponse.model_validate(
                    PurchasesService(db).list_purchase_payments(str(purchase["id"]), str(self.company), page_size=5))
                reversed_payment = next(item for item in history.items if item.idempotency_key == "before-upgrade")
                self.assertIsNone(reversed_payment.test_gst_transaction_id)
                self.assertEqual(reversed_payment.reversal_date, date(2026, 1, 3))
