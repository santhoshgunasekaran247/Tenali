from dataclasses import replace
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi import HTTPException

from app.services.borrowing_gl_plan import PartyLedgerSelection, plan_borrowing_voucher
from app.services.borrowing_gl_review import list_reviews, record_review
from app.services.manual_cash_posting_plan import LedgerAccount, MappedAccount

COMPANY, OTHER, PARTY = (UUID(int=i) for i in range(1, 4))
BANK_LEDGER = LedgerAccount(UUID(int=4), COMPANY, "asset", True)
BANK = MappedAccount(UUID(int=5), COMPANY, "bank", True, None, BANK_LEDGER)
ASSET = PartyLedgerSelection(COMPANY, PARTY, "asset", LedgerAccount(UUID(int=6), COMPANY, "asset", True))
LIABILITY = PartyLedgerSelection(COMPANY, PARTY, "liability", LedgerAccount(UUID(int=7), COMPANY, "liability", True))


def plan(direction, selection, **changes):
    kwargs = dict(company_id=COMPANY, party_id=PARTY, source_id=UUID(int=8), direction=direction,
                  voucher_date=date(2026, 1, 1), description="Borrowing", amount=Decimal("10.50"),
                  cash_account=BANK, selection=selection)
    kwargs.update(changes)
    return plan_borrowing_voucher(**kwargs)


class BorrowingGLPlanTests(unittest.TestCase):
    def test_four_directions_use_explicit_cash_and_party_sides(self):
        for direction, mapping, debit, credit in (
            ("borrow", LIABILITY, BANK_LEDGER.id, LIABILITY.ledger.id),
            ("repay", LIABILITY, LIABILITY.ledger.id, BANK_LEDGER.id),
            ("lend", ASSET, ASSET.ledger.id, BANK_LEDGER.id),
            ("collect", ASSET, BANK_LEDGER.id, ASSET.ledger.id),
        ):
            with self.subTest(direction=direction):
                voucher = plan(direction, mapping)
                self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines],
                                 [(debit, Decimal("10.50"), Decimal(0)),
                                  (credit, Decimal(0), Decimal("10.50"))])
                self.assertEqual(voucher.source_type, "account_transaction")
                self.assertEqual(voucher.source_id, str(UUID(int=8)))

    def test_rejects_implicit_wrong_and_cross_tenant_mappings(self):
        invalid = [
            ("borrow", None), ("unknown", LIABILITY), ("borrow", ASSET), ("lend", LIABILITY),
            ("borrow", replace(LIABILITY, company_id=OTHER)),
            ("borrow", replace(LIABILITY, party_id=OTHER)),
            ("borrow", replace(LIABILITY, ledger=replace(LIABILITY.ledger, company_id=OTHER))),
            ("borrow", replace(LIABILITY, ledger=replace(LIABILITY.ledger, is_active=False))),
            ("borrow", replace(LIABILITY, ledger=replace(LIABILITY.ledger, account_type="asset"))),
            ("lend", replace(ASSET, ledger=BANK_LEDGER)),
        ]
        for direction, mapping in invalid:
            with self.subTest(direction=direction, mapping=mapping), self.assertRaises(ValueError):
                plan(direction, mapping)

    def test_rejects_unsupported_cash_accounts_and_bad_amounts(self):
        for account in (replace(BANK, company_id=OTHER), replace(BANK, is_active=False),
                        replace(BANK, party_id=PARTY), replace(BANK, account_type="card"),
                        replace(BANK, ledger=replace(BANK_LEDGER, account_type="liability"))):
            with self.subTest(account=account), self.assertRaises(ValueError):
                plan("borrow", LIABILITY, cash_account=account)
        for amount in (Decimal(0), Decimal("-1"), Decimal("NaN"), Decimal("0.001"), 1.0, True):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                plan("borrow", LIABILITY, amount=amount)

    def test_review_flag_off_and_non_admin_do_not_query(self):
        class NoDatabase:
            info = {"tenant_context": {"company_id": str(COMPANY), "user_id": str(PARTY), "role": "owner"}}

            def execute(self, *args, **kwargs):
                raise AssertionError("Unexpected database access")

        with patch.dict(os.environ, {"TENALI_BORROWING_GL_REVIEW_ENABLED": ""}):
            for operation in (lambda: list_reviews(NoDatabase()),
                              lambda: record_review(NoDatabase(), PARTY, LIABILITY.ledger.id, "liability", "Notes")):
                with self.assertRaises(HTTPException) as error:
                    operation()
                self.assertEqual(error.exception.status_code, 404)
        db = NoDatabase()
        db.info = {"tenant_context": {"company_id": str(COMPANY), "user_id": str(PARTY), "role": "staff"}}
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_REVIEW_ENABLED": "true"}):
            with self.assertRaises(HTTPException) as error:
                list_reviews(db)
            self.assertEqual(error.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
