"""Synthetic posted-voucher report checks on a runner-owned PostgreSQL cluster."""
from datetime import date
from decimal import Decimal, localcontext
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class SyntheticReportBoundaryTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        self.equity, self.income, self.expense, self.other_asset, self.other_equity = [
            uuid4() for _ in range(5)
        ]
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                (:eq,:c,'E','Equity','equity'),(:inc,:c,'I','Income','income'),
                (:exp,:c,'X','Expense','expense'),(:oa,:o,'A','Other asset','asset'),
                (:oe,:o,'E','Other equity','equity')"""),
                {"eq": self.equity, "inc": self.income, "exp": self.expense,
                 "oa": self.other_asset, "oe": self.other_equity, "c": self.company, "o": self.other})

    def test_manual_ledger_http_with_real_database_for_three_tenants(self):
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
        from sqlalchemy.orm import Session

        from app.api.routes import general_ledger as routes
        from app.dependencies import get_db

        third, other_owner, third_owner, third_asset, third_equity = [uuid4() for _ in range(5)]
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name,gst_registered) values(:id,'Third tenant',false)"),
                         {"id": third})
            conn.execute(text("update companies set gst_registered=true where id=:id"), {"id": self.company})
            conn.execute(text("update companies set gst_registered=false where id=:id"), {"id": self.other})
            for company, user in ((self.other, other_owner), (third, third_owner)):
                conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:id,:company,:email,'Test owner','test')"""),
                    {"id": user, "company": company, "email": f"{user}@example.invalid"})
                conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                    values(:company,:user,'owner',true)"""), {"company": company, "user": user})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:asset,:company,'A','Asset','asset'),(:equity,:company,'E','Equity','equity')"""),
                {"asset": third_asset, "equity": third_equity, "company": third})

        tenants = {
            "first": (self.company, self.owner, self.asset, self.equity, "10.10"),
            "second": (self.other, other_owner, self.other_asset, self.other_equity, "20.20"),
            "third": (third, third_owner, third_asset, third_equity, "30.30"),
        }
        app = FastAPI()
        app.include_router(routes.router)

        @app.middleware("http")
        async def tenant(request: Request, call_next):
            company, user, _, _, _ = tenants[request.headers["x-test-tenant"]]
            request.state.tenant = {"company_id": str(company), "user_id": str(user),
                                    "role": request.headers.get("x-test-role", "owner")}
            return await call_next(request)

        def database(request: Request):
            with Session(self.engine) as db:
                db.info.update(tenant_context=request.state.tenant, tenali_managed_schema=True)
                yield db

        app.dependency_overrides[get_db] = database
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                     "TENALI_GL_RECONCILIATION_ENABLED": "false"}), TestClient(app) as client:
            for name, (_, _, asset, equity, amount) in tenants.items():
                headers = {"x-test-tenant": name}
                voucher = {"voucher_date": "2026-01-02", "description": "Synthetic manual entry",
                           "source_id": str(uuid4()), "lines": [
                               {"account_id": str(asset), "debit": amount},
                               {"account_id": str(equity), "credit": amount}]}
                posted = client.post("/vouchers", headers=headers, json=voucher)
                self.assertEqual(posted.status_code, 201, posted.text)
                replay = client.post("/vouchers", headers=headers, json=voucher)
                self.assertEqual((replay.status_code, replay.json()["id"], replay.json()["replayed"]),
                                 (201, posted.json()["id"], True))
                report = client.get("/reports/trial-balance?as_of=2026-01-02", headers=headers)
                self.assertEqual(report.status_code, 200, report.text)
                self.assertEqual((Decimal(report.json()["debit_total"]), Decimal(report.json()["credit_total"])),
                                 (Decimal(amount), Decimal(amount)))
                self.assertTrue(report.json()["scope"]["manual_only"])

            other_header = {"x-test-tenant": "second"}
            cross_tenant = {"voucher_date": "2026-01-02", "description": "Cross-tenant account",
                            "source_id": str(uuid4()), "lines": [
                                {"account_id": str(self.asset), "debit": "1"},
                                {"account_id": str(self.other_equity), "credit": "1"}]}
            self.assertEqual(client.post("/vouchers", headers=other_header, json=cross_tenant).status_code, 422)
            self.assertEqual(client.post("/vouchers", headers={**other_header, "x-test-role": "staff"},
                                         json=cross_tenant).status_code, 403)
            self.assertEqual(client.get("/reports/trial-balance?as_of=2026-01-02&scope=all_posted",
                                        headers=other_header).status_code, 404)

    def test_low_precision_post_and_retry_preserve_exact_money(self):
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger as gl, general_ledger_interface as reports
        from app.services.pagination import cursor_page

        with self.session() as db, localcontext() as context:
            context.prec = 4
            payload = VoucherCreate(
                voucher_date=date(2026, 1, 2), description="Exact amount", source_type="manual",
                source_id=str(uuid4()), lines=[
                    {"account_id": self.asset, "debit": "10000.01"},
                    {"account_id": self.equity, "credit": "10000.01"},
                ],
            )
            posted = gl.post_voucher(db, str(self.company), payload)
            retried = gl.post_voucher(db, str(self.company), payload)
            self.assertEqual(posted["id"], retried["id"])
            self.assertFalse(posted["replayed"])
            self.assertTrue(retried["replayed"])
            rows = db.execute(text("""select debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": posted["id"]}).all()
            self.assertEqual(rows, [(Decimal("10000.01"), Decimal("0")),
                                    (Decimal("0"), Decimal("10000.01"))])
            for module in (gl, reports):
                trial = module.trial_balance(db, str(self.company), date(2026, 1, 2))
                sheet = module.balance_sheet(db, str(self.company), date(2026, 1, 2))
                self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                 (Decimal("10000.01"), Decimal("10000.01")))
                self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"]),
                                 (Decimal("10000.01"), Decimal("10000.01")))
            page = reports.account_ledger(db, str(self.company), self.asset, date(2026, 1, 2),
                                          date(2026, 1, 2), 1)
            last = page["items"][-1]
            cursor = cursor_page([last, last], 1,
                                 ("transaction_date", "created_at", "id", "line_no"))["next_cursor"]
            empty = reports.account_ledger(db, str(self.company), self.asset, date(2026, 1, 2),
                                           date(2026, 1, 2), 1, cursor)
            self.assertEqual(empty["items"], [])
            self.assertEqual((empty["period_debit_total"], empty["period_credit_total"],
                              empty["closing_balance"], empty["displayed_closing_balance"]),
                             (Decimal("10000.01"), Decimal("0"), Decimal("10000.01"), Decimal("10000.01")))

    def test_cash_reconciliation_separates_unmapped_accounts_and_pending_refunds(self):
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger as gl, general_ledger_interface as reports

        bank, unmapped, other_bank, original, reversal = [uuid4() for _ in range(5)]
        day, later = date(2026, 1, 2), date(2026, 1, 3)
        with self.session() as db:
            db.execute(text("""insert into accounts(id,company_id,nickname,account_type,opening_balance)
                values(:bank,:company,'Bank','bank',0),(:unmapped,:company,'Unmapped','cash',4)"""),
                {"bank": bank, "unmapped": unmapped, "company": self.company})
            db.execute(text("""insert into cash_gl_mappings(company_id,account_id,ledger_account_id)
                values(:company,:bank,:ledger)"""),
                {"company": self.company, "bank": bank, "ledger": self.asset})
            db.execute(text("""insert into account_transactions
                (id,company_id,to_account_id,amount,transaction_date)
                values(:original,:company,:bank,3,:day),
                      (:second,:company,:bank,7,:day),(:future,:company,:bank,5,:later)"""),
                {"original": original, "second": uuid4(), "future": uuid4(), "company": self.company,
                 "bank": bank, "day": day, "later": later})
            db.execute(text("""insert into account_transactions
                (id,company_id,from_account_id,amount,transaction_date,reversal_of_transaction_id)
                values(:reversal,:company,:bank,3,:day,:original)"""),
                {"reversal": reversal, "company": self.company, "bank": bank,
                 "day": day, "original": original})
            db.execute(text("""insert into refund_settlements
                (company_id,direction,document_type,document_id,original_transaction_id,reversal_transaction_id,amount)
                values(:company,'PAY_CUSTOMER','invoice',:document,:original,:reversal,3)"""),
                {"company": self.company, "document": uuid4(), "original": original, "reversal": reversal})
            gl.post_voucher(db, str(self.company), VoucherCreate(
                voucher_date=day, description="Synthetic cash", source_type="manual", source_id=str(uuid4()),
                lines=[{"account_id": self.asset, "debit": "10"}, {"account_id": self.equity, "credit": "10"}]))
        with self.session(self.other) as db:
            db.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:bank,:company,'Other bank','bank')"""),
                {"bank": other_bank, "company": self.other})
        with self.session() as db:
            report = reports.cash_reconciliation(db, str(self.company), day)
            rows = {row["account_id"]: row for row in report["items"]}
            self.assertEqual(set(rows), {bank, unmapped})
            self.assertEqual((rows[bank]["operational_balance"], rows[bank]["ledger_balance"],
                              rows[bank]["difference"]), (Decimal("10"), Decimal("10"), Decimal("0")))
            self.assertEqual((rows[unmapped]["operational_balance"], rows[unmapped]["ledger_balance"],
                              rows[unmapped]["difference"]), (Decimal("4"), None, None))
            self.assertIn("no effective date", report["limitation"])
            later_rows = {row["account_id"]: row
                          for row in reports.cash_reconciliation(db, str(self.company), later)["items"]}
            self.assertEqual(later_rows[bank]["difference"], Decimal("5"))
        with self.session(self.other) as db:
            self.assertEqual([row["account_id"] for row in reports.cash_reconciliation(
                db, str(self.other), day)["items"]], [other_bank])

    def test_cross_year_reversal_carry_forward_scopes_and_paginated_entries(self):
        from app.schemas.general_ledger import VoucherCreate, VoucherReversal
        from app.services import general_ledger as gl, general_ledger_interface as reports
        from app.services.pagination import cursor_page

        before, end, start, future = date(2026, 3, 30), date(2026, 3, 31), date(2026, 4, 1), date(2026, 4, 2)

        def post(db, company, day, source, lines):
            return gl.post_voucher(db, str(company), VoucherCreate(
                voucher_date=day, description="Synthetic journal", source_type=source,
                source_id=str(uuid4()), lines=lines))["id"]

        with self.session() as db:
            post(db, self.company, before, "manual", [
                {"account_id": self.asset, "debit": "100"}, {"account_id": self.equity, "credit": "100"}])
            sale = post(db, self.company, end, "manual", [
                {"account_id": self.asset, "debit": "60"}, {"account_id": self.income, "credit": "60"}])
            post(db, self.company, end, "synthetic_other", [
                {"account_id": self.expense, "debit": "25"}, {"account_id": self.asset, "credit": "25"}])
            reversal = gl.reverse_voucher(db, str(self.company), sale, VoucherReversal(
                voucher_date=start, description="Reverse prior-year sale", source_type="manual",
                source_id=str(uuid4())))["id"]
            split = post(db, self.company, start, "manual", [
                {"account_id": self.asset, "debit": "4"}, {"account_id": self.asset, "debit": "6"},
                {"account_id": self.equity, "credit": "10"}])
            post(db, self.company, future, "manual", [
                {"account_id": self.asset, "debit": "900"}, {"account_id": self.equity, "credit": "900"}])
            draft = db.execute(text("""insert into gl_vouchers
                (company_id,voucher_date,description,source_type,source_id,payload_hash)
                values (:c,:day,'Unposted','manual',:source,:hash) returning id"""),
                {"c": self.company, "day": start, "source": str(uuid4()), "hash": "a" * 64}).scalar_one()
            db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:v,1,:asset,800,0),(:c,:v,2,:equity,0,800)"""),
                {"c": self.company, "v": draft, "asset": self.asset, "equity": self.equity})
        with self.session(self.other) as db:
            post(db, self.other, start, "manual", [
                {"account_id": self.other_asset, "debit": "999"},
                {"account_id": self.other_equity, "credit": "999"}])

        with self.session() as db:
            for all_posted, pre_asset, pre_earnings, trial_total, opening, excluded in (
                (False, "160", "60", "110", "160", 1),
                (True, "135", "35", "110", "135", 0),
            ):
                with self.subTest(all_posted=all_posted):
                    prior_trial = reports.trial_balance(db, str(self.company), end, all_posted=all_posted)
                    prior_total = Decimal("160")
                    self.assertEqual((prior_trial["debit_total"], prior_trial["credit_total"]),
                                     (prior_total, prior_total))
                    sheet_before = reports.balance_sheet(db, str(self.company), end, all_posted=all_posted)
                    self.assertEqual((sheet_before["asset_total"], sheet_before["unclosed_earnings"]),
                                     (Decimal(pre_asset), Decimal(pre_earnings)))
                    self.assertEqual(sheet_before["asset_total"], sheet_before["liabilities_and_equity"])
                    prior_pnl = reports.profit_and_loss(db, str(self.company), before, end,
                                                        all_posted=all_posted)
                    self.assertEqual((prior_pnl["income_total"], prior_pnl["expense_total"],
                                      prior_pnl["net_income"]),
                                     (Decimal("60"), Decimal("25" if all_posted else "0"),
                                      Decimal(pre_earnings)))
                    trial = reports.trial_balance(db, str(self.company), start, all_posted=all_posted)
                    self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                     (Decimal(trial_total), Decimal(trial_total)))
                    sheet = reports.balance_sheet(db, str(self.company), start, all_posted=all_posted)
                    expected_asset = Decimal("85" if all_posted else "110")
                    self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                                      sheet["unclosed_earnings"]),
                                     (expected_asset, expected_asset, Decimal("-25" if all_posted else "0")))
                    account_balances = {row["id"]: (row["debit_balance"], row["credit_balance"])
                                        for row in trial["items"]}
                    self.assertEqual(account_balances[self.asset], (expected_asset, Decimal("0")))
                    self.assertEqual(account_balances[self.equity], (Decimal("0"), Decimal("110")))
                    self.assertEqual(account_balances[self.expense],
                                     (Decimal("25" if all_posted else "0"), Decimal("0")))
                    self.assertEqual(account_balances[self.income], (Decimal("0"), Decimal("0")))
                    pnl = reports.profit_and_loss(db, str(self.company), start, start, all_posted=all_posted)
                    self.assertEqual((pnl["income_total"], pnl["expense_total"], pnl["net_income"]),
                                     (Decimal("-60"), Decimal("0"), Decimal("-60")))
                    self.assertEqual(trial["scope"]["excluded_posted_voucher_count"], excluded)

                    cursor, ledger_items = None, []
                    while True:
                        page = reports.account_ledger(db, str(self.company), self.asset, start, start, 1, cursor,
                                                      all_posted=all_posted)
                        self.assertEqual(page["opening_balance"], Decimal(opening))
                        self.assertEqual((page["period_debit_total"], page["period_credit_total"],
                                          page["closing_balance"]),
                                         (Decimal("10"), Decimal("60"), expected_asset))
                        ledger_items.extend(page["items"])
                        cursor = page["next_cursor"]
                        if not cursor:
                            break
                    expected_lines = {
                        (reversal, 1): Decimal("-60"),
                        (split, 1): Decimal("4"),
                        (split, 2): Decimal("6"),
                    }
                    self.assertEqual(len(ledger_items), 3)
                    running = Decimal(opening)
                    for line in ledger_items:
                        change = expected_lines.pop((line["voucher_id"], line["line_no"]))
                        self.assertEqual(line["debit"] - line["credit"], change)
                        running += change
                        self.assertEqual(line["running_balance"], running)
                    self.assertEqual(expected_lines, {})
                    self.assertEqual((running, page["displayed_closing_balance"]), (expected_asset, expected_asset))

                    last = ledger_items[-1]
                    after_last = cursor_page(
                        [last, last], 1, ("transaction_date", "created_at", "id", "line_no")
                    )["next_cursor"]
                    empty_page = reports.account_ledger(
                        db, str(self.company), self.asset, start, start, 1, after_last,
                        all_posted=all_posted,
                    )
                    self.assertEqual(empty_page["items"], [])
                    self.assertEqual(empty_page["displayed_closing_balance"], expected_asset)

                    cursor, book_items = None, []
                    while True:
                        page = reports.day_book(db, str(self.company), start, start, 1, cursor,
                                                all_posted=all_posted)
                        book_items.extend(page["items"])
                        cursor = page["next_cursor"]
                        if not cursor:
                            break
                    self.assertEqual({row["id"] for row in book_items}, {reversal, split})
                    self.assertEqual(len(book_items), 2)
                    self.assertEqual(next(row for row in book_items if row["id"] == reversal)["reversal_of"], sale)
                    self.assertEqual(sorted(len(row["lines"]) for row in book_items), [2, 3])
                    for row in book_items:
                        self.assertEqual(sum(line["debit"] for line in row["lines"]),
                                         sum(line["credit"] for line in row["lines"]))

                    empty_day = date(2026, 4, 3)
                    empty = reports.account_ledger(db, str(self.company), self.asset, empty_day, empty_day, 10,
                                                   all_posted=all_posted)
                    self.assertEqual(empty["items"], [])
                    self.assertEqual(empty["opening_balance"], expected_asset + Decimal("900"))
                    self.assertEqual(empty["displayed_closing_balance"], empty["opening_balance"])
                    self.assertEqual((empty["period_debit_total"], empty["period_credit_total"],
                                      empty["closing_balance"]),
                                     (Decimal("0"), Decimal("0"), empty["opening_balance"]))

            with self.assertRaises(HTTPException) as error:
                reports.account_ledger(db, str(self.company), self.other_asset, start, start)
            self.assertEqual(error.exception.status_code, 404)
            for report in (reports.profit_and_loss, reports.day_book):
                with self.assertRaises(HTTPException) as error:
                    report(db, str(self.company), future, start)
                self.assertEqual(error.exception.status_code, 422)

        with self.session(self.other) as db:
            trial = reports.trial_balance(db, str(self.other), start, all_posted=True)
            book = reports.day_book(db, str(self.other), end, start, all_posted=True)
            self.assertEqual((trial["debit_total"], trial["credit_total"]), (Decimal("999"), Decimal("999")))
            self.assertEqual(len(book["items"]), 1)
            self.assertEqual(book["scope"]["included_posted_voucher_count"], 1)
            with self.assertRaises(HTTPException) as error:
                reports.account_ledger(db, str(self.other), self.asset, end, start, all_posted=True)
            self.assertEqual(error.exception.status_code, 404)
