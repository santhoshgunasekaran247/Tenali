"""Additive lender/borrower and cash/bank mappings after borrowing GL activation."""

import os
import unittest
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class AdditiveBorrowingMappingTests(support.BorrowingGLPostingPostgresTests):
    revision_target = "116_additive_borrowing_maps"

    def _new_party(self, side="liability"):
        party, ledger = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:p,:c,'other','New lender')"""), {"p": party, "c": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:c,:code,'New lender loan',:side)"""),
                {"id": ledger, "c": self.company, "code": f"LN-{party.hex[:6]}", "side": side})
        return party, ledger

    def test_new_lender_can_be_mapped_and_used_after_activation(self):
        party, ledger = self._new_party()
        with self.session() as db:
            reviewed = self.review.record_review(db, party, ledger, "liability", "New lender after activation")
            self.borrowing_gl.add_mapping(db, self.company, reviewed["id"])
        result = self.create(self.payload("borrow", "75", party_id=party))
        with self.engine.connect() as conn:
            lines = conn.execute(text("""select l.account_id,l.debit,l.credit from borrowings b
                join account_transactions t on t.id=b.source_transaction_id
                join gl_lines l on l.voucher_id=t.cash_gl_voucher_id where b.id=:id order by l.line_no"""),
                {"id": result["id"]}).all()
        self.assertEqual(lines, [(self.cash_ledger, Decimal("75"), 0), (ledger, 0, Decimal("75"))])

    def test_new_cash_account_can_be_mapped_but_not_once_it_has_activity(self):
        account, ledger = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into accounts(id,company_id,nickname,account_type) values(:a,:c,'Bank 2','bank')"),
                         {"a": account, "c": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:c,'BANK-NEW','Bank 2','asset')"""), {"id": ledger, "c": self.company})
        with self.session() as db:
            self.cash_gl.set_mapping(db, self.company, account, ledger)
        with self.session() as db:
            self.assertEqual(self.cash_gl.set_mapping(db, self.company, account, ledger)["ledger_account_id"], ledger)
        self.create(self.payload("borrow", "10", account_id=account))
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError):
                conn.execute(text("delete from cash_gl_mappings where company_id=:c and account_id=:a"),
                             {"c": self.company, "a": account})

    def test_used_party_ledger_cannot_back_a_new_cash_mapping(self):
        account = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into accounts(id,company_id,nickname,account_type) values(:a,:c,'Till','cash')"),
                         {"a": account, "c": self.company})
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                self.cash_gl.set_mapping(db, self.company, account, self.asset)
        self.assertEqual(error.exception.status_code, 422)


if __name__ == "__main__":
    unittest.main()
