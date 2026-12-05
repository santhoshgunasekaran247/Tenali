"""Cancellation and refund fences on an isolated PostgreSQL cluster."""
from datetime import date
from decimal import Decimal
from contextlib import nullcontext
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

import test_sales_gl_collections_postgres as sales
import test_purchase_payment_gl_postgres as purchase
import test_borrowing_gl_review_postgres as base


class CancellationRefundChecks:
    revision_target = "085_inventory_runtime_fence"

    @classmethod
    def setUpClass(cls):
        base.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            from app.services import borrowing_gl, cash_gl
            from app.services.accounts_service import AccountsService
            cls.borrowing_gl, cls.cash_gl, cls.AccountsService = borrowing_gl, cash_gl, AccountsService
            from schema_support import apply_purchase_retry_migration
            apply_purchase_retry_migration(cls.engine)
        except BaseException:
            base.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        base.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def snapshot(self):
        with self.session() as db:
            row = db.execute(text(f"select status,{self.paid_column} from {self.table} where id=:id"),
                             {"id": self.document_id}).one()
            counts = tuple(db.execute(text(f"select count(*) from {table} where company_id=:company"),
                                      {"company": self.company}).scalar_one()
                           for table in ("account_transactions", "refund_settlements", "gl_vouchers", "gl_lines",
                                         "stock_movements"))
            return row, counts

    def test_paid_cancellation_rejected_without_partial_refund_or_reversal(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        self.make_payment()
        before = self.snapshot()
        for reverse in (False, True):
            with self.subTest(reverse_payments=reverse):
                with self.assertRaises(HTTPException) as error:
                    with self.session() as db:
                        cancel_document(db, str(self.company), self.kind, str(self.document_id),
                                        Cancellation(reason="Return", cancellation_date=date(2026, 1, 3),
                                                     reverse_payments=reverse), commit=False)
                self.assertEqual(error.exception.status_code, 422)
                self.assertEqual(self.snapshot(), before)

        from app.ai.business_writes import apply_action
        action = "invoice_cancel" if self.kind == "invoice" else "purchase_cancel"
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                apply_action(db, str(self.company), action, str(self.document_id),
                             {"reason": "AI approved return", "cancellation_date": "2026-01-03",
                              "reverse_payments": False}, "ai-cancellation-test")
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(self.snapshot(), before)

        with self.assertRaises(HTTPException) as error:
            with self.session(self.other) as db:
                apply_action(db, str(self.other), action, str(self.document_id),
                             {"reason": "Foreign tenant", "reverse_payments": False},
                             "ai-foreign-cancellation-test")
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(self.snapshot(), before)

    def test_ai_cancellation_respects_locked_period_and_rolls_back(self):
        from app.ai.business_writes import apply_action

        action = "invoice_cancel" if self.kind == "invoice" else "purchase_cancel"
        before = self.snapshot()
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                db.execute(text("""insert into accounting_period_locks
                    (company_id,period_start,period_end,is_active)
                    values(:company,'2026-01-03','2026-01-03',true)"""),
                    {"company": self.company})
                apply_action(db, str(self.company), action, str(self.document_id),
                             {"reason": "AI approved return", "cancellation_date": "2026-01-03",
                              "reverse_payments": False}, "ai-period-cancellation-test")
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("closed", error.exception.detail)
        self.assertEqual(self.snapshot(), before)

    def assert_approved_ai_rejected_without_business_changes(self, action, target, payload, message,
                                                           inject_partial_refund_write=False):
        from sqlalchemy.orm import Session
        from app.ai.actions import ACTIONS, DraftApproval, DraftCreate, ExecutionApproval
        from app.ai.drafts import DraftService
        from app.ai.execution import ExecutionService
        from app.ai.schemas import ConversationCreate
        from app.ai.service import AssistantService
        from app.services.feature_controls import AIConfig

        config = AIConfig(global_enabled=True, routine_model="fixture-model", document_model="fixture-model",
                          input_cost_per_million="1", output_cost_per_million="1").model_dump(mode="json")
        with self.engine.begin() as conn:
            old_config = conn.execute(text("select config,version from ai_platform_settings where id=true")).one()
            old_action = conn.execute(text("""select enabled,execution_enabled,fingerprint,version
                from ai_action_controls where key=:key"""), {"key": action}).one()
            conn.execute(text("update ai_platform_settings set config=cast(:config as jsonb),version=version+1"),
                         {"config": json.dumps(config)})
            conn.execute(text("""update ai_action_controls set enabled=true,execution_enabled=true,fingerprint=:hash
                where key=:key"""), {"key": action, "hash": ACTIONS[action].fingerprint})
            conn.execute(text("""update tenant_feature_controls set platform_allowed=true
                where company_id=:company and feature_key='ai'"""), {"company": self.company})
            conn.execute(text("update ai_tenant_settings set tenant_enabled=true where company_id=:company"),
                         {"company": self.company})
            conn.execute(text("""insert into ai_tenant_action_controls(company_id,action_key,allowed)
                values(:company,:key,true)"""), {"company": self.company, "key": action})

        def restore_controls():
            with self.engine.begin() as conn:
                conn.execute(text("update ai_platform_settings set config=cast(:config as jsonb),version=:version"),
                             {"config": json.dumps(old_config.config), "version": old_config.version})
                conn.execute(text("""update ai_action_controls set enabled=:enabled,execution_enabled=:execution_enabled,
                    fingerprint=:fingerprint,version=:version where key=:key"""),
                    {**old_action._mapping, "key": action})
        self.addCleanup(restore_controls)

        def business_snapshot():
            with self.session() as db:
                return {
                    table: tuple(db.execute(text(f"""select row_to_json(t)::text from {table} t
                        where company_id=:company order by id"""), {"company": self.company}).scalars())
                    for table in (self.table, "receivables", "receivable_payments", "purchase_payments",
                                  "account_transactions", "refund_settlements", "gl_vouchers", "gl_lines",
                                  "stock_movements")
                }

        def scope_transaction(session, transaction, connection):
            if transaction.nested:
                return
            connection.execute(text("set local role tenali_runtime"))
            connection.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})

        before = business_snapshot()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner",
                    "store_ids": None, "modules": None}
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-only", "OPENAI_ALLOWED_MODELS": "fixture-model"}):
            with Session(self.engine) as db:
                db.info.update(tenant_context=identity, tenali_managed_schema=True)
                event.listen(db, "after_begin", scope_transaction)
                assistant = AssistantService(db, identity)
                drafts = DraftService(assistant)
                conversation = assistant.create(ConversationCreate())
                row = drafts.create(conversation["id"], DraftCreate(
                    action=action, target_id=target, client_key=uuid4(), payload=payload))
                row = drafts.validate(row["id"], row["version"])
                row = drafts.approve(row["id"], DraftApproval(
                    expected_version=row["version"], expected_hash=row["payload_hash"]))
                self.assertEqual(row["status"], "approved")
                approval = ExecutionApproval(expected_version=row["version"], expected_hash=row["payload_hash"],
                    confirm_text=row["validation"]["preview"].get("confirm_text"))
                if inject_partial_refund_write:
                    from app.ai.business_writes import apply_action
                    def apply_after_partial_write(db, company, action, target, values, key, preview, confirm_text):
                        changed = db.execute(text("""update refund_settlements set notes='Injected partial write'
                            where id=:id and company_id=:company"""), {"id": target, "company": company})
                        self.assertEqual(changed.rowcount, 1)
                        return apply_action(db, company, action, target, values, key, preview, confirm_text)
                    interception = patch("app.ai.execution.apply_action", side_effect=apply_after_partial_write)
                else:
                    interception = nullcontext()
                with interception:
                    outcome = ExecutionService(assistant).execute(row["id"], approval)
                self.assertEqual(outcome["status"], "failed")
                self.assertEqual(outcome["result"]["status_code"], 422)
                self.assertIn(message, outcome["validation_error"])
                draft_id, execution_id = row["id"], outcome["id"]

            with Session(self.engine) as db:
                db.info.update(tenant_context=identity, tenali_managed_schema=True)
                event.listen(db, "after_begin", scope_transaction)
                assistant = AssistantService(db, identity)
                saved = ExecutionService(assistant).execute(draft_id, approval)
                self.assertEqual((saved["id"], saved["status"]), (execution_id, "failed"))
                self.assertEqual(db.execute(text("select status from ai_action_drafts where id=:id"),
                                            {"id": draft_id}).scalar_one(), "approved")
        self.assertEqual(business_snapshot(), before)

    def test_approved_ai_paid_cancellation_records_failure_without_business_changes(self):
        self.make_payment()
        action = "invoice_cancel" if self.kind == "invoice" else "purchase_cancel"
        self.assert_approved_ai_rejected_without_business_changes(
            action, self.document_id,
            {"reason": "Approved paid cancellation", "cancellation_date": "2026-01-03",
             "reverse_payments": True},
            "ledger-linked" if self.kind == "purchase" else "Reverse linked collections")

    def make_linked_refund(self):
        from app.schemas.accounts import TransactionReverseCreate
        self.make_payment()
        with self.session() as db:
            tx = db.execute(text("""select id from account_transactions
                where company_id=:company and source_type=:source"""),
                {"company": self.company, "source": self.source}).scalar_one()
            reversed_tx = self.AccountsService(db).reverse_transaction(
                str(tx), str(self.company), TransactionReverseCreate(transaction_date=date(2026, 1, 3)),
                commit=False)["reversal_transaction"]["id"]
            refund = uuid4()
            db.execute(text("""insert into refund_settlements
                (id,company_id,direction,document_type,document_id,party_id,
                 original_transaction_id,reversal_transaction_id,amount)
                values(:id,:company,:direction,:kind,:document,:party,:original,:reversal,20)"""),
                {"id": refund, "company": self.company, "direction": self.direction,
                 "kind": self.kind, "document": self.document_id, "party": self.party,
                 "original": tx, "reversal": reversed_tx})
        return refund, reversed_tx

    def test_ledger_linked_refund_settlement_cannot_mutate_reversal(self):
        from app.ai.operations_writes import apply as apply_operations_action

        refund, reversed_tx = self.make_linked_refund()
        before = self.snapshot()
        with self.assertRaises(HTTPException) as error:
            with self.session(self.other) as db:
                db.info["tenant_context"]["company_id"] = str(self.other)
                apply_operations_action(db, str(self.other), "refund_settle", str(refund),
                    {"account_id": str(self.bank), "settled_on": "2026-01-04"})
        self.assertEqual(error.exception.status_code, 404)

        for flags in ({}, {"TENALI_GENERAL_LEDGER_ENABLED": "false", "TENALI_CASH_GL_ENABLED": "false"}):
            with self.subTest(flags=flags), patch.dict(os.environ, flags):
                with self.session() as db:
                    writes = []
                    connection = db.connection()
                    def observe(conn, cursor, statement, parameters, context, executemany):
                        if statement.lstrip().lower().startswith(("insert ", "update ", "delete ")):
                            writes.append(statement)
                    event.listen(connection, "before_cursor_execute", observe)
                    try:
                        with self.assertRaises(HTTPException) as error:
                            apply_operations_action(db, self.company, "refund_settle", str(refund),
                                {"account_id": str(self.bank), "settled_on": "2026-01-04"})
                    finally:
                        event.remove(connection, "before_cursor_execute", observe)
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn("ledger-linked", error.exception.detail)
                    self.assertEqual(writes, [])
                    self.assertEqual(db.execute(text("select status from refund_settlements where id=:id"),
                                                {"id": refund}).scalar_one(), "PENDING")
                    self.assertEqual(db.execute(text("select transaction_date from account_transactions where id=:id"),
                                                {"id": reversed_tx}).scalar_one(), date(2026, 1, 3))
        self.assertEqual(self.snapshot(), before)
        with self.session() as db:
            self.assertEqual(db.execute(text("select status,settled_on from refund_settlements where id=:id"),
                                        {"id": refund}).one(), ("PENDING", None))
            self.assertEqual(db.execute(text("""select transaction_date,amount,cash_gl_voucher_id
                from account_transactions where id=:id"""), {"id": reversed_tx}).one()[:2],
                             (date(2026, 1, 3), Decimal("20")))
        with self.assertRaises(DBAPIError) as error:
            with self.session() as db:
                db.execute(text("update account_transactions set transaction_date='2026-01-04' where id=:id"),
                           {"id": reversed_tx})
        self.assertIn("ledger-posted transaction cannot be modified", str(error.exception))
        self.assertEqual(self.snapshot(), before)


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class SalesCancellationRefundTests(CancellationRefundChecks, unittest.TestCase):
    session = sales.SalesGLCollectionPostgresTests.session
    setUp = sales.SalesGLCollectionPostgresTests.setUp
    collect = sales.SalesGLCollectionPostgresTests.collect
    table, paid_column, kind = "invoices", "amount_received", "invoice"
    source, direction = "receivable_payment", "PAY_CUSTOMER"

    @property
    def document_id(self):
        return self.invoice_id

    def make_payment(self):
        self.collect("20", "refund-test")

    def test_approved_ai_linked_refund_fails_without_business_changes(self):
        refund, _ = self.make_linked_refund()
        self.assert_approved_ai_rejected_without_business_changes(
            "refund_settle", refund,
            {"account_id": str(self.bank), "settled_on": "2026-01-04", "payment_mode": "bank"},
            "ledger-linked refund reversal", inject_partial_refund_write=True)


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PurchaseCancellationRefundTests(CancellationRefundChecks, unittest.TestCase):
    session = purchase.PurchasePaymentGLPostgresTests.session
    setUp = purchase.PurchasePaymentGLPostgresTests.setUp
    pay = purchase.PurchasePaymentGLPostgresTests.pay
    table, paid_column, kind = "purchases", "amount_paid", "purchase"
    source, direction = "purchase_payment", "RECEIVE_VENDOR"

    @property
    def document_id(self):
        return self.purchase_id

    def make_payment(self):
        self.pay("20", "refund-test")
