from datetime import date
from decimal import Decimal, localcontext
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi import HTTPException
from pydantic import ValidationError

from app.schemas.general_ledger import LedgerLine, VoucherCreate, VoucherReversal
from app.services import general_ledger as ledger, general_ledger_interface as interface

A = UUID("00000000-0000-0000-0000-000000000001")
B = UUID("00000000-0000-0000-0000-000000000002")
COMPANY = UUID("00000000-0000-0000-0000-000000000003")


def voucher(amount="100.00"):
    return VoucherCreate(voucher_date=date(2026, 1, 1), description="Owner capital",
                         source_type="manual", source_id="one",
                         lines=[LedgerLine(account_id=A, debit=amount),
                                LedgerLine(account_id=B, credit=amount)])


class DB:
    def __init__(self, company=COMPANY):
        self.info = {"tenant_context": {"company_id": str(company)}}


class Result:
    def __init__(self, value=None):
        self.value = value

    def mappings(self):
        return self

    def first(self):
        return self.value

    def scalar(self):
        return self.value

    def scalar_one(self):
        return self.value

    def all(self):
        return self.value


class PostingDB(DB):
    def __init__(self, existing=None, locked=False):
        super().__init__()
        self.existing = existing
        self.locked = locked
        self.statements = []

    def execute(self, query, params=None):
        sql = str(query)
        self.statements.append(sql)
        if sql == "show transaction_isolation":
            return Result("read committed")
        if "select id,payload_hash,posted" in sql:
            return Result(self.existing)
        if "from accounting_period_locks" in sql:
            return Result(1 if self.locked else None)
        if "pg_advisory_xact_lock" in sql:
            return Result()
        raise AssertionError(f"Unexpected SQL: {sql}")


class SuccessfulPostingDB(PostingDB):
    def __init__(self):
        super().__init__()
        self.writes = []

    def execute(self, query, params=None):
        sql = str(query)
        if "select id,is_active from gl_accounts" in sql:
            return Result([{"id": A, "is_active": True}, {"id": B, "is_active": True}])
        if "insert into gl_vouchers" in sql:
            self.writes.append(("voucher", params.copy()))
            return Result(A)
        if "insert into gl_lines" in sql:
            self.writes.append(("line", params.copy()))
            return Result()
        if "update gl_vouchers set posted=true" in sql:
            self.writes.append(("post", params.copy()))
            return Result()
        return super().execute(query, params)


class ReversalDB(DB):
    def execute(self, query, params=None):
        sql = str(query)
        if sql == "show transaction_isolation":
            return Result("read committed")
        if "pg_advisory_xact_lock" in sql:
            return Result()
        if "select id,voucher_date,reversal_of" in sql:
            return Result({"id": A, "voucher_date": date(2026, 1, 1), "reversal_of": None})
        if "select account_id,credit as debit" in sql:
            return Result([{"account_id": A, "debit": Decimal(0), "credit": Decimal(100)},
                           {"account_id": B, "debit": Decimal(100), "credit": Decimal(0)}])
        if "select source_type,source_id" in sql:
            return Result(None)
        raise AssertionError(f"Unexpected SQL: {sql}")


class GeneralLedgerTests(unittest.TestCase):
    def test_voucher_validates_money_and_balance(self):
        self.assertEqual(voucher().lines[0].debit, Decimal("100.00"))
        for bad in (0.1, "0.001", "-1", "NaN"):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                LedgerLine(account_id=A, debit=bad)
        with self.assertRaises(ValidationError):
            LedgerLine(account_id=A, debit="1", credit="1")
        with self.assertRaises(ValidationError):
            VoucherCreate(voucher_date=date(2026, 1, 1), description="bad", source_type="manual",
                          source_id="two", lines=[LedgerLine(account_id=A, debit="10"),
                                                  LedgerLine(account_id=B, credit="9")])

    def test_hash_canonicalizes_money_and_binds_reversal(self):
        self.assertEqual(ledger._hash(voucher("1.0"), None), ledger._hash(voucher("1.00"), None))
        self.assertNotEqual(ledger._hash(voucher("1.00"), A), ledger._hash(voucher("1.00"), None))
        self.assertNotEqual(ledger._hash(voucher("1.00"), None), ledger._hash(voucher("2.00"), None))
        value = voucher("1.00")
        negative_zero = value.model_copy(update={"lines": [
            LedgerLine(account_id=A, debit="1.00", credit="-0.00"),
            LedgerLine(account_id=B, debit="-0.00", credit="1.00"),
        ]})
        self.assertEqual(ledger._hash(value, None), ledger._hash(negative_zero, None))

    def test_voucher_balance_and_hash_ignore_low_decimal_precision(self):
        balanced = voucher("10000")
        expected_hash = ledger._hash(balanced, None)
        with localcontext() as context:
            context.prec = 4
            with self.assertRaises(ValidationError):
                VoucherCreate(voucher_date=date(2026, 1, 1), description="bad", source_type="manual",
                              source_id="two", lines=[LedgerLine(account_id=A, debit="10000"),
                                                      LedgerLine(account_id=B, credit="10001")])
            self.assertEqual(ledger._hash(voucher("10000"), None), expected_hash)

    def test_voucher_balance_at_line_and_amount_limits(self):
        debit_lines = [LedgerLine(account_id=A, debit="999999999999.99") for _ in range(250)]
        credit_lines = [LedgerLine(account_id=B, credit="999999999999.99") for _ in range(250)]
        with localcontext() as context:
            context.prec = 4
            payload = VoucherCreate(voucher_date=date(2026, 1, 1), description="Maximum",
                                    source_type="manual", source_id="maximum",
                                    lines=debit_lines + credit_lines)
            self.assertEqual(len(payload.lines), 500)
            ledger._hash(payload, None)
            credit_lines[-1] = LedgerLine(account_id=B, credit="999999999999.98")
            with self.assertRaises(ValidationError):
                VoucherCreate(voucher_date=date(2026, 1, 1), description="Maximum",
                              source_type="manual", source_id="maximum", lines=debit_lines + credit_lines)

    def test_tenant_scope_must_match(self):
        with self.assertRaises(HTTPException) as exc:
            ledger.trial_balance(DB(), B, date(2026, 12, 31))
        self.assertEqual(exc.exception.status_code, 403)

    def test_source_retry_and_conflict_before_writing(self):
        item = voucher()
        db = PostingDB(existing={"id": A, "payload_hash": ledger._hash(item, None), "posted": True})
        self.assertEqual(ledger.post_voucher(db, COMPANY, item), {"id": A, "replayed": True})
        with self.assertRaises(HTTPException) as exc:
            ledger.post_voucher(db, COMPANY, voucher("101"))
        self.assertEqual(exc.exception.status_code, 409)
        self.assertTrue(all("insert into" not in sql for sql in db.statements))

    def test_closed_period_rejected_before_writing(self):
        db = PostingDB(locked=True)
        with self.assertRaises(HTTPException) as exc:
            ledger.post_voucher(db, COMPANY, voucher())
        self.assertEqual(exc.exception.status_code, 422)
        self.assertTrue(all("insert into" not in sql for sql in db.statements))

    def test_post_writes_balanced_lines_before_finalization(self):
        db = SuccessfulPostingDB()
        result = ledger.post_voucher(db, COMPANY, voucher())
        self.assertEqual(result, {"id": A, "replayed": False})
        self.assertEqual([kind for kind, _ in db.writes], ["voucher", "line", "line", "post"])
        lines = [params for kind, params in db.writes if kind == "line"]
        self.assertEqual(sum(row["debit"] for row in lines), sum(row["credit"] for row in lines))
        self.assertEqual([row["number"] for row in lines], [1, 2])

    def test_reversal_swaps_original_sides_and_rejects_earlier_date(self):
        db = ReversalDB()
        payload = VoucherReversal(voucher_date=date(2026, 1, 2), description="Correction",
                                  source_type="manual", source_id="reversal")
        with patch.object(ledger, "_post", return_value={"id": B, "replayed": False}) as post:
            ledger.reverse_voucher(db, COMPANY, A, payload)
            reversed_voucher = post.call_args.args[2]
            self.assertEqual(post.call_args.args[3], A)
            self.assertEqual(reversed_voucher.lines[0].credit, Decimal(100))
            self.assertEqual(reversed_voucher.lines[1].debit, Decimal(100))
        with self.assertRaises(HTTPException):
            ledger.reverse_voucher(db, COMPANY, A, payload.model_copy(update={"voucher_date": date(2025, 12, 31)}))

    def test_reports_include_unclosed_earnings_and_net_balances(self):
        rows = [
            {"id": A, "code": "100", "name": "Cash", "account_type": "asset",
             "debit": Decimal("130"), "credit": Decimal("10")},
            {"id": B, "code": "200", "name": "Capital", "account_type": "equity",
             "debit": Decimal("0"), "credit": Decimal("100")},
            {"id": A, "code": "400", "name": "Sales", "account_type": "income",
             "debit": Decimal("0"), "credit": Decimal("30")},
            {"id": B, "code": "500", "name": "Rent", "account_type": "expense",
             "debit": Decimal("10"), "credit": Decimal("0")},
        ]
        with patch.object(ledger, "_balances", return_value=rows):
            db = DB()
            trial = ledger.trial_balance(db, COMPANY, date(2026, 12, 31))
            self.assertEqual(trial["debit_total"], trial["credit_total"])
            self.assertEqual(trial["debit_total"], Decimal("130"))
            pnl = ledger.profit_and_loss(db, COMPANY, date(2026, 1, 1), date(2026, 12, 31))
            self.assertEqual(pnl["net_income"], Decimal("20"))
            sheet = ledger.balance_sheet(db, COMPANY, date(2026, 12, 31))
            self.assertEqual(sheet["unclosed_earnings"], Decimal("20"))
            self.assertEqual(sheet["asset_total"], sheet["liabilities_and_equity"])
            self.assertEqual(sheet["asset_total"], Decimal("120"))
        with self.assertRaises(HTTPException):
            ledger.profit_and_loss(db, COMPANY, date(2027, 1, 1), date(2026, 12, 31))

    def test_reports_preserve_exact_balances_with_low_precision_and_large_totals(self):
        day = date(2026, 12, 31)
        amount = Decimal("100000000000000000000000000000.01")
        rows = [
            {"id": A, "code": "100", "name": "Cash", "account_type": "asset",
             "debit": amount, "credit": Decimal("0")},
            {"id": B, "code": "400", "name": "Sales", "account_type": "income",
             "debit": Decimal("0"), "credit": amount},
        ]
        with localcontext() as context:
            context.prec = 4
            for module in (ledger, interface):
                patched = (patch.object(ledger, "_balances", return_value=rows) if module is ledger
                           else patch.object(interface, "_balances_with_scope", return_value=(rows, {})))
                with self.subTest(module=module.__name__), patched:
                    trial = module.trial_balance(DB(), COMPANY, day)
                    pnl = module.profit_and_loss(DB(), COMPANY, day, day)
                    sheet = module.balance_sheet(DB(), COMPANY, day)
                    self.assertEqual((trial["debit_total"], trial["credit_total"]), (amount, amount))
                    self.assertEqual(pnl["net_income"], amount)
                    self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"]), (amount, amount))
