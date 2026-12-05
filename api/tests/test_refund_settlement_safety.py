import unittest
from datetime import date
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException

from app.services.refund_settlements import RefundSettle, RefundSettlementsService


class RefundSettlementSafetyTests(unittest.TestCase):
    def test_ai_preview_rejects_refund_before_cancellation(self):
        from app.ai.operations_writes import preview

        db = MagicMock()
        db.info = {"tenant_context": {"role": "owner"}}
        settlement = {"status": "PENDING", "direction": "PAY_CUSTOMER", "amount": 10,
                      "reversal_transaction_id": "reversal", "original_transaction_id": "original"}
        reversal = {"id": "reversal", "transaction_date": date(2026, 1, 2),
                    "from_account_id": "bank", "to_account_id": None}
        original = {"transaction_date": date(2026, 1, 1)}
        with patch("app.ai.operations_writes.InventoryService"), \
                patch("app.ai.operations_writes.record", side_effect=[settlement, reversal, original]), \
                patch("app.ai.operations_writes.assert_period_open"):
            with self.assertRaises(HTTPException) as error:
                preview(db, "company", "refund_settle", "refund",
                        {"account_id": "bank", "settled_on": "2026-01-01"})
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("cancellation", error.exception.detail)

    def test_ai_preview_explains_that_refund_is_not_transferred(self):
        from app.ai.operations_writes import preview

        db = MagicMock()
        db.info = {"tenant_context": {"role": "owner"}}
        settlement = {"status": "PENDING", "direction": "PAY_CUSTOMER", "amount": 10,
                      "reversal_transaction_id": "reversal", "original_transaction_id": "original"}
        reversal = {"id": "reversal", "transaction_date": date(2026, 1, 2),
                    "from_account_id": "bank", "to_account_id": None}
        original = {"transaction_date": date(2026, 1, 1)}
        with patch("app.ai.operations_writes.InventoryService"), \
                patch("app.ai.operations_writes.record", side_effect=[settlement, reversal, original]), \
                patch("app.ai.operations_writes.assert_period_open"):
            result = preview(db, "company", "refund_settle", "refund",
                             {"account_id": "bank", "settled_on": "2026-01-02"})
        self.assertIn("does not transfer money", result["ledger_effect"])
        self.assertEqual(result["confirm_text"], "REFUND ALREADY TRANSFERRED refund")

    def test_ai_refund_execution_requires_current_explicit_confirmation(self):
        from app.ai.execution import ExecutionService

        service = object.__new__(ExecutionService)
        service.scope = {"company": "company"}
        service.db = MagicMock()
        service.drafts = MagicMock()
        service.for_draft = MagicMock(return_value=None)
        service.prepare_images = MagicMock()
        service.drafts.gate.return_value = (None, {"execution_enabled": True})
        row = {"action_key": "refund_settle", "status": "approved", "version": 1,
               "approved_version": 1, "payload_hash": "hash",
               "validation": {"execution_contract": 1, "preview": {}}}
        service.drafts.lock.return_value = row
        approval = MagicMock(expected_version=1, expected_hash="hash", confirm_text=None)
        with patch("app.ai.execution.lock_policy"):
            with self.assertRaises(HTTPException) as error:
                service.execute("draft", approval)
            self.assertEqual(error.exception.status_code, 409)
            row["validation"]["preview"]["confirm_text"] = "REFUND ALREADY TRANSFERRED refund"
            with self.assertRaises(HTTPException) as error:
                service.execute("draft", approval)
            self.assertEqual(error.exception.status_code, 422)


    def test_ai_preview_rejects_closed_refund_date(self):
        from app.ai.operations_writes import preview

        db = MagicMock()
        db.info = {"tenant_context": {"role": "owner"}}
        settlement = {"status": "PENDING", "direction": "PAY_CUSTOMER", "amount": 10,
                      "reversal_transaction_id": "reversal", "original_transaction_id": "original"}
        reversal = {"id": "reversal", "transaction_date": date(2026, 1, 2),
                    "from_account_id": "bank", "to_account_id": None}
        original = {"transaction_date": date(2026, 1, 1)}

        def period_check(_db, _company, effective, _action):
            if effective == date(2026, 1, 3):
                raise HTTPException(422, "Period is closed")

        with patch("app.ai.operations_writes.InventoryService"), \
                patch("app.ai.operations_writes.record", side_effect=[settlement, reversal, original]), \
                patch("app.ai.operations_writes.assert_period_open", side_effect=period_check):
            with self.assertRaises(HTTPException) as error:
                preview(db, "company", "refund_settle", "refund",
                        {"account_id": "bank", "settled_on": "2026-01-03"})
        self.assertIn("closed", error.exception.detail)

    def test_refuses_a_ledger_link_on_either_transaction_without_writes(self):
        company_id = str(uuid4())
        settlement_id = str(uuid4())
        account_id = str(uuid4())
        original_id = str(uuid4())
        reversal_id = str(uuid4())
        settlement = {
            "id": settlement_id,
            "status": "PENDING",
            "direction": "PAY_CUSTOMER",
            "document_type": "invoice",
            "original_transaction_id": original_id,
            "reversal_transaction_id": reversal_id,
            "amount": 10,
        }

        for linked_side in ("original", "reversal"):
            with self.subTest(linked_side=linked_side):
                db = MagicMock()
                db.info = {"tenant_context": {"company_id": company_id}}
                rows = (settlement, {
                    "id": reversal_id,
                    "cash_gl_voucher_id": uuid4() if linked_side == "reversal" else None,
                }, {
                    "id": original_id,
                    "cash_gl_voucher_id": uuid4() if linked_side == "original" else None,
                })
                results = []
                for row in rows:
                    result = MagicMock()
                    result.mappings.return_value.first.return_value = row
                    results.append(result)
                db.execute.side_effect = results

                with patch("app.services.refund_settlements._require_accounts_access"), \
                        patch("app.services.refund_settlements.lock_period_for_write"):
                    with self.assertRaises(HTTPException) as error:
                        RefundSettlementsService(db).settle(
                            settlement_id, RefundSettle(account_id=account_id))

                self.assertEqual(error.exception.status_code, 422)
                expected_detail = (
                    "Settlement of a ledger-linked refund reversal is unsupported"
                    if linked_side == "reversal"
                    else "Settlement of a ledger-linked original payment is unsupported"
                )
                self.assertEqual(error.exception.detail, expected_detail)
                statements = [str(call.args[0]).strip().lower() for call in db.execute.call_args_list]
                self.assertEqual(len(statements), 3)
                self.assertTrue(all(statement.startswith("select") for statement in statements))

    def test_handles_transaction_rows_without_voucher_column(self):
        company_id = str(uuid4())
        settlement_id = str(uuid4())
        original_id = str(uuid4())
        reversal_id = str(uuid4())
        settlement = {
            "id": settlement_id,
            "status": "PENDING",
            "direction": "PAY_CUSTOMER",
            "document_type": "purchase",
            "original_transaction_id": original_id,
            "reversal_transaction_id": reversal_id,
            "amount": 10,
        }
        db = MagicMock()
        db.info = {"tenant_context": {"company_id": company_id}}
        rows = (settlement, {"id": reversal_id}, {"id": original_id})
        results = []
        for row in rows:
            result = MagicMock()
            result.mappings.return_value.first.return_value = row
            results.append(result)
        db.execute.side_effect = results

        with patch("app.services.refund_settlements._require_accounts_access"), \
                patch("app.services.refund_settlements.lock_period_for_write"):
            with self.assertRaises(HTTPException) as error:
                RefundSettlementsService(db).settle(
                    settlement_id, RefundSettle(account_id=str(uuid4())))

        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(
            error.exception.detail,
            "Refund payment evidence is inconsistent; reconcile before settling",
        )


if __name__ == "__main__":
    unittest.main()
