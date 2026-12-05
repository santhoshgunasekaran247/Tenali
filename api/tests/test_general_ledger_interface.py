from datetime import date
from decimal import Decimal, localcontext
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.routes import general_ledger as routes
from app.schemas.general_ledger_http import LedgerAccountInput, ManualVoucherInput
from app.services import general_ledger_interface as reports

ACCOUNT_A = UUID("00000000-0000-0000-0000-000000000001")
ACCOUNT_B = UUID("00000000-0000-0000-0000-000000000002")
COMPANY = "00000000-0000-0000-0000-000000000003"


def identity(role="owner", modules=None):
    return {"company_id": COMPANY, "user_id": "actor", "role": role, "modules": modules}


def request_for(user):
    return SimpleNamespace(state=SimpleNamespace(tenant=user))


class Result:
    def __init__(self, value):
        self.value = value

    def mappings(self):
        return self

    def all(self):
        return self.value

    def one(self):
        return self.value[0]

    def scalar(self):
        return self.value

    def scalar_one(self):
        return self.value

    def first(self):
        return self.value[0] if self.value else None

    def __iter__(self):
        return iter(self.value)


class GeneralLedgerInterfaceTests(unittest.TestCase):
    def test_api_input_accepts_manual_voucher_only_and_safe_account_code(self):
        payload = ManualVoucherInput(
            voucher_date=date(2026, 1, 1),
            description="Opening manual entry",
            source_id="manual-001",
            lines=[
                {"account_id": str(ACCOUNT_A), "debit": "12.50"},
                {"account_id": str(ACCOUNT_B), "credit": "12.50"},
            ],
        )
        self.assertEqual(len(payload.lines), 2)
        with self.assertRaises(ValidationError):
            ManualVoucherInput(
                voucher_date=date(2026, 1, 1),
                description="not manual",
                source_id="manual-002",
                source_type="sales",
                lines=[
                    {"account_id": str(ACCOUNT_A), "debit": "1"},
                    {"account_id": str(ACCOUNT_B), "credit": "1"},
                ],
            )
        with self.assertRaises(ValidationError):
            LedgerAccountInput(code="A; DROP TABLE gl_accounts", name="Bad code", account_type="asset")

    def test_disabled_default_and_role_module_authorization(self):
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "false"}):
            with self.assertRaises(HTTPException) as error:
                routes._require_enabled()
        self.assertEqual(error.exception.status_code, 404)

        with self.assertRaises(HTTPException) as error:
            routes._authorize(request_for(identity("staff", ["inventory"])))
        self.assertEqual(error.exception.status_code, 403)
        with self.assertRaises(HTTPException) as error:
            routes._authorize(request_for(identity("staff", ["accounts"])), write=True)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(routes._authorize(request_for(identity("staff", ["accounts"])))["company_id"], COMPANY)
        store_restricted = {**identity("staff", ["accounts"]), "store_ids": ["one-store"]}
        with self.assertRaises(HTTPException) as error:
            routes._authorize(request_for(store_restricted))
        self.assertEqual(error.exception.status_code, 403)

    def test_all_posted_reconciliation_requires_flag_and_admin(self):
        db = MagicMock()
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                       "TENALI_GL_RECONCILIATION_ENABLED": ""}):
            with self.assertRaises(HTTPException) as error:
                routes.get_trial_balance(date(2026, 1, 1), request_for(identity()), db, "all_posted")
            self.assertEqual(error.exception.status_code, 404)
        db.execute.assert_not_called()
        db.connection.assert_not_called()
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                       "TENALI_GL_RECONCILIATION_ENABLED": "true"}):
            with self.assertRaises(HTTPException) as error:
                routes.get_trial_balance(date(2026, 1, 1), request_for(identity("staff", ["accounts"])),
                                         db, "all_posted")
            self.assertEqual(error.exception.status_code, 403)
            with patch.object(reports, "trial_balance", return_value={"scope": {"manual_only": False}}) as read:
                routes.get_trial_balance(date(2026, 1, 1), request_for(identity()), db, "all_posted")
            self.assertTrue(read.call_args.kwargs["all_posted"])

    def test_source_coverage_requires_reconciliation_flag_and_admin(self):
        db = MagicMock()
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                       "TENALI_GL_RECONCILIATION_ENABLED": ""}):
            with self.assertRaises(HTTPException) as error:
                routes.get_source_coverage(date(2026, 1, 1), request_for(identity()), db)
            self.assertEqual(error.exception.status_code, 404)
        db.connection.assert_not_called()
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                       "TENALI_GL_RECONCILIATION_ENABLED": "true"}):
            with self.assertRaises(HTTPException) as error:
                routes.get_source_coverage(date(2026, 1, 1), request_for(identity("staff", ["accounts"])), db)
            self.assertEqual(error.exception.status_code, 403)
            with patch.object(reports, "source_coverage", return_value={"items": []}) as read:
                routes.get_source_coverage(date(2026, 1, 1), request_for(identity()), db)
            read.assert_called_once_with(db, COMPANY, date(2026, 1, 1))

    def test_test_gst_activity_requires_flags_admin_and_test_tenant(self):
        db = MagicMock()
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_GL_RECONCILIATION_ENABLED": "true",
                 "TENALI_TEST_SALES_GST_ENABLED": "true", "TENALI_TEST_SALES_GST_COMPANY_IDS": COMPANY}
        start, end = date(2026, 1, 1), date(2026, 1, 31)
        with patch.dict("os.environ", flags):
            with self.assertRaises(HTTPException) as error:
                routes.get_test_sales_gst_activity(start, end, request_for(identity("staff", ["accounts"])), db)
            self.assertEqual(error.exception.status_code, 403)
            with patch.object(routes, "_authorize_test_gst_review", return_value=(UUID(COMPANY), ACCOUNT_A)), \
                 patch.object(reports, "test_sales_gst_activity", return_value={"cgst": Decimal("9.00")}) as read:
                result = routes.get_test_sales_gst_activity(start, end, request_for(identity()), db)
            self.assertEqual(result["cgst"], "9.00")
            read.assert_called_once_with(db, COMPANY, start, end)
        for overrides, status in (({"TENALI_TEST_SALES_GST_ENABLED": ""}, 404),
                                  ({"TENALI_TEST_SALES_GST_COMPANY_IDS": ""}, 403),
                                  ({"TENALI_GL_RECONCILIATION_ENABLED": ""}, 404)):
            with self.subTest(overrides=overrides), patch.dict("os.environ", {**flags, **overrides}):
                with self.assertRaises(HTTPException) as error:
                    routes.get_test_sales_gst_activity(start, end, request_for(identity()), db)
                self.assertEqual(error.exception.status_code, status)

    def test_source_coverage_http_validates_date_and_returns_scoped_counts(self):
        app = FastAPI()
        app.include_router(routes.router)
        db = MagicMock()
        app.dependency_overrides[routes.get_db] = lambda: db

        @app.middleware("http")
        async def tenant(request: Request, call_next):
            request.state.tenant = identity()
            return await call_next(request)

        client = TestClient(app)
        expected = {"as_of": date(2026, 1, 1), "items": [
            {"source": "sales_invoices", "total": 2, "linked_to_posted_voucher": 1,
             "without_direct_posted_link": 1}], "limitation": "Not a reconciliation"}
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                       "TENALI_GL_RECONCILIATION_ENABLED": "true"}), \
             patch.object(reports, "source_coverage", return_value=expected) as read:
            response = client.get("/reports/source-coverage?as_of=2026-01-01")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {**expected, "as_of": "2026-01-01"})
            read.assert_called_once_with(db, COMPANY, date(2026, 1, 1))
            self.assertEqual(client.get("/reports/source-coverage?as_of=not-a-date").status_code, 422)

    def test_source_coverage_allows_protected_sessions_and_rejects_schema_change(self):
        day = date(2026, 1, 1)
        db = MagicMock()
        db.info = {"reviewer_proof_required": True}
        before, rows, after = MagicMock(), MagicMock(), MagicMock()
        before.one.return_value = (None, None, None)
        rows.mappings.return_value.all.return_value = [
            {"source": "sales_invoices", "total": 2, "linked_to_posted_voucher": 1}
        ]
        after.one.return_value = (None, None, None)
        db.execute.side_effect = [before, rows, after]
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                       "TENALI_GL_RECONCILIATION_ENABLED": "true"}):
            result = routes.get_source_coverage(day, request_for(identity()), db)
            self.assertEqual(result["items"][0]["without_direct_posted_link"], 1)
            db.connection.assert_not_called()
            after.one.return_value = (123, None, None)
            db.execute.side_effect = [before, rows, after]
            with self.assertRaises(HTTPException) as error:
                routes.get_source_coverage(day, request_for(identity()), db)
            self.assertEqual(error.exception.status_code, 503)

    def test_cash_comparison_requires_flags_admin_and_stable_schema(self):
        day = date(2026, 1, 1)
        db = MagicMock()
        db.info = {"reviewer_proof_required": True}
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_GL_RECONCILIATION_ENABLED": "true",
                 "TENALI_CASH_GL_ENABLED": "true"}
        for overrides, role, status in (
            ({"TENALI_GL_RECONCILIATION_ENABLED": ""}, "owner", 404),
            ({"TENALI_CASH_GL_ENABLED": ""}, "owner", 404),
            ({}, "staff", 403),
        ):
            with self.subTest(role=role, overrides=overrides), patch.dict("os.environ", {**flags, **overrides}):
                with self.assertRaises(HTTPException) as error:
                    routes.get_cash_reconciliation(day, request_for(identity(role, ["accounts"])), db)
                self.assertEqual(error.exception.status_code, status)
        before, rows, after = MagicMock(), MagicMock(), MagicMock()
        before.one.return_value = (1, 2)
        rows.mappings.return_value.all.return_value = [{"operational_balance": Decimal("12.34")}]
        after.one.return_value = (1, 2)
        db.execute.side_effect = [before, rows, after]
        with patch.dict("os.environ", flags):
            result = routes.get_cash_reconciliation(day, request_for(identity()), db)
            self.assertEqual(result["items"][0]["operational_balance"], "12.34")
            db.connection.assert_not_called()
            after.one.return_value = (1, 3)
            db.execute.side_effect = [before, rows, after]
            with self.assertRaises(HTTPException) as error:
                routes.get_cash_reconciliation(day, request_for(identity()), db)
            self.assertEqual(error.exception.status_code, 503)
            before.one.return_value = (None, 2)
            db.execute.side_effect = [before]
            with self.assertRaises(HTTPException) as error:
                routes.get_cash_reconciliation(day, request_for(identity()), db)
            self.assertEqual(error.exception.status_code, 503)

    def test_http_report_scope_validation_and_decimal_encoding(self):
        app = FastAPI()
        app.include_router(routes.router)
        db = MagicMock()
        app.dependency_overrides[routes.get_db] = lambda: db

        @app.middleware("http")
        async def tenant(request: Request, call_next):
            request.state.tenant = identity("staff", ["accounts"]) if request.headers.get("x-staff") else identity()
            return await call_next(request)

        client = TestClient(app)
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                       "TENALI_GL_RECONCILIATION_ENABLED": "true"}), \
             patch.object(reports, "trial_balance", return_value={"debit_total": Decimal("12.34"),
                                                                 "scope": {"manual_only": False}}) as read:
            response = client.get("/reports/trial-balance?as_of=2026-01-01&scope=all_posted")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["debit_total"], "12.34")
            self.assertTrue(read.call_args.kwargs["all_posted"])
            self.assertEqual(client.get("/reports/trial-balance?as_of=2026-01-01&scope=all_posted",
                                        headers={"x-staff": "1"}).status_code, 403)
            self.assertEqual(client.get("/reports/trial-balance?as_of=2026-01-01&scope=unknown").status_code, 422)

    def test_write_helper_commits_success_and_rolls_back_failure(self):
        db = MagicMock()
        self.assertEqual(routes._run_write(db, lambda: "ok"), "ok")
        db.commit.assert_called_once()
        db.rollback.assert_not_called()
        db.reset_mock()

        def fail():
            raise HTTPException(422, "invalid")

        with self.assertRaises(HTTPException):
            routes._run_write(db, fail)
        db.commit.assert_not_called()
        db.rollback.assert_called_once()

    def test_report_helper_uses_consistent_snapshot_and_rolls_back_errors(self):
        db = MagicMock()
        report = routes._run_report(
            db, lambda: {"total": Decimal("12345678901234.56")}
        )
        self.assertEqual(report, {"total": "12345678901234.56"})
        db.connection.assert_called_once_with(execution_options={"isolation_level": "REPEATABLE READ"})
        db.rollback.assert_not_called()
        db.reset_mock()
        with self.assertRaises(RuntimeError):
            routes._run_report(db, lambda: (_ for _ in ()).throw(RuntimeError("read failed")))
        db.rollback.assert_called_once()

    def test_multi_statement_report_uses_repeatable_read_for_reviewer_sessions(self):
        db = MagicMock()
        db.info = {"reviewer_proof_required": True}
        self.assertEqual(routes._run_report(db, lambda: {"ok": True}), {"ok": True})
        db.connection.assert_called_once_with(execution_options={"isolation_level": "REPEATABLE READ"})
        db.rollback.assert_not_called()

    def test_single_statement_reports_support_protected_sessions(self):
        day = date(2026, 1, 1)
        request = request_for(identity())
        cases = (
            ("trial_balance", lambda db: routes.get_trial_balance(day, request, db)),
            ("balance_sheet", lambda db: routes.get_balance_sheet(day, request, db)),
            ("profit_and_loss", lambda db: routes.get_profit_and_loss(day, day, request, db)),
            ("account_ledger", lambda db: routes.get_account_ledger(ACCOUNT_A, day, day, request, 10, None, db)),
            ("day_book", lambda db: routes.get_day_book(day, day, request, 10, None, db)),
        )
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true"}):
            for name, call in cases:
                with self.subTest(report=name):
                    db = MagicMock()
                    db.info = {"reviewer_proof_required": True}
                    with patch.object(reports, name, return_value={"amount": Decimal("12.34")}):
                        self.assertEqual(call(db)["amount"], "12.34")
                    db.connection.assert_not_called()

    def test_voucher_endpoint_forces_manual_source_and_company_scope(self):
        payload = ManualVoucherInput(
            voucher_date=date(2026, 1, 1),
            description="Hand-entered",
            source_id="manual-001",
            lines=[
                {"account_id": str(ACCOUNT_A), "debit": "8.00"},
                {"account_id": str(ACCOUNT_B), "credit": "8.00"},
            ],
        )
        db = MagicMock()
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true"}), \
             patch.object(routes.general_ledger, "lock_ledger_period"), \
             patch.object(routes.general_ledger, "has_reserved_expense_ledger", return_value=False), \
             patch.object(routes.general_ledger, "post_voucher", return_value={"id": ACCOUNT_A, "replayed": False}) as post:
            response = routes.post_voucher(payload, request_for(identity()), db)
        self.assertFalse(response["replayed"])
        self.assertEqual(post.call_args.args[1], COMPANY)
        self.assertEqual(post.call_args.args[2].source_type, "manual")
        db.commit.assert_called_once()

    def test_manual_voucher_rejects_reserved_expense_account(self):
        payload = ManualVoucherInput(
            voucher_date=date(2026, 1, 1), description="Unrelated", source_id="manual-002",
            lines=[{"account_id": str(ACCOUNT_A), "debit": "8.00"},
                   {"account_id": str(ACCOUNT_B), "credit": "8.00"}],
        )
        db = MagicMock()
        with patch.dict("os.environ", {"TENALI_GENERAL_LEDGER_ENABLED": "true"}), \
             patch.object(routes.general_ledger, "lock_ledger_period"), \
             patch.object(routes.general_ledger, "has_reserved_expense_ledger", return_value=True), \
             patch.object(routes.general_ledger, "post_voucher") as post, \
             self.assertRaises(HTTPException) as error:
            routes.post_voucher(payload, request_for(identity()), db)
        self.assertEqual(error.exception.status_code, 422)
        post.assert_not_called()
        db.rollback.assert_called_once()

    def test_report_query_filters_to_manual_vouchers(self):
        row = {
            "id": ACCOUNT_A,
            "code": "100",
            "name": "Cash",
            "account_type": "asset",
            "debit": Decimal("12.00"),
            "credit": Decimal("0.00"),
            "voucher_count": 2,
            "source_types": ["sales"],
        }
        db = MagicMock()
        db.execute.return_value = Result([row])
        report = reports.trial_balance(db, COMPANY, date(2026, 1, 1))
        sql, params = db.execute.call_args_list[0].args
        self.assertIn("v.source_type='manual'", str(sql))
        self.assertEqual(params["company"], COMPANY)
        self.assertEqual(report["debit_total"], Decimal("12.00"))
        self.assertTrue(report["scope"]["manual_only"])
        self.assertEqual(report["scope"]["included_source_type"], "manual")
        self.assertEqual(report["scope"]["excluded_posted_voucher_count"], 2)
        self.assertEqual(report["scope"]["excluded_posted_source_types"], ["sales"])
        self.assertIn("source_type <> 'manual'", str(sql))
        db.execute.assert_called_once()

    def test_summary_scope_is_returned_even_when_no_accounts_exist(self):
        db = MagicMock()
        db.execute.return_value = Result([{
            "id": None, "voucher_count": 2, "source_types": ["manual", "sales"],
        }])
        report = reports.trial_balance(db, COMPANY, date(2026, 1, 1), all_posted=True)
        self.assertEqual(report["debit_total"], Decimal("0"))
        self.assertEqual(report["scope"]["included_posted_voucher_count"], 2)
        self.assertEqual(report["scope"]["included_posted_source_types"], ["manual", "sales"])
        db.execute.assert_called_once()

    def test_invalid_report_range_is_rejected(self):
        with self.assertRaises(HTTPException) as error:
            reports.profit_and_loss(MagicMock(), COMPANY, date(2026, 2, 1), date(2026, 1, 1))
        self.assertEqual(error.exception.status_code, 422)

    def test_every_report_returns_manual_only_scope_metadata(self):
        account_rows = Result([{
            "id": ACCOUNT_A,
            "code": "100",
            "name": "Cash",
            "account_type": "asset",
            "debit": Decimal("1.00"),
            "credit": Decimal("0.00"),
            "voucher_count": 0,
            "source_types": [],
        }])
        for report in ("trial_balance", "profit_and_loss", "balance_sheet"):
            with self.subTest(report=report):
                db = MagicMock()
                db.execute.return_value = account_rows
                result = getattr(reports, report)(
                    db,
                    COMPANY,
                    date(2026, 1, 1),
                    *([date(2026, 1, 31)] if report == "profit_and_loss" else []),
                )
                self.assertTrue(result["scope"]["manual_only"])
                self.assertEqual(result["scope"]["included_source_type"], "manual")
                self.assertIn("excluded_posted_voucher_count", result["scope"])
                self.assertIn("excluded_posted_source_types", result["scope"])

    def test_account_ledger_tracks_opening_and_discloses_truncation(self):
        db = MagicMock()
        common = {"account_id": ACCOUNT_A, "code": "100", "name": "Cash", "account_type": "asset",
                  "opening_balance": Decimal("1000"), "movement": Decimal("80"),
                  "period_debit_total": Decimal("100"), "period_credit_total": Decimal("20"),
                  "closing_balance": Decimal("1080"),
                  "voucher_count": 1, "source_types": ["invoice"], "description": "Voucher",
                  "source_type": "manual", "source_id": "test"}
        db.execute.return_value = Result([
            {**common, "id": ACCOUNT_A, "voucher_id": ACCOUNT_A, "voucher_date": date(2026, 1, 2),
             "transaction_date": date(2026, 1, 2), "created_at": "2026-01-02T00:00:00+00:00", "line_no": 1,
             "debit": Decimal("100"), "credit": Decimal("0"), "running_balance": Decimal("1100")},
            {**common, "id": ACCOUNT_B, "voucher_id": ACCOUNT_B, "voucher_date": date(2026, 1, 3),
             "transaction_date": date(2026, 1, 3), "created_at": "2026-01-03T00:00:00+00:00", "line_no": 1,
             "debit": Decimal("0"), "credit": Decimal("20"), "running_balance": Decimal("1080")},
        ])
        result = reports.account_ledger(db, COMPANY, ACCOUNT_A, date(2026, 1, 1), date(2026, 1, 31), 1)
        self.assertEqual(result["opening_balance"], Decimal("1000"))
        self.assertEqual((result["period_debit_total"], result["period_credit_total"], result["closing_balance"]),
                         (Decimal("100"), Decimal("20"), Decimal("1080")))
        self.assertEqual(result["items"][0]["running_balance"], Decimal("1100"))
        self.assertEqual(result["displayed_closing_balance"], Decimal("1100"))
        self.assertTrue(result["has_more"])
        self.assertEqual(result["scope"]["excluded_posted_voucher_count"], 1)
        db.execute.assert_called_once()
        db.execute.return_value = Result([{**common, "id": None}])
        past_end = reports.account_ledger(db, COMPANY, ACCOUNT_A, date(2026, 1, 1), date(2026, 1, 31),
                                          1, result["next_cursor"])
        self.assertEqual(past_end["items"], [])
        self.assertEqual(past_end["displayed_closing_balance"], Decimal("1080"))

    def test_account_ledger_empty_last_page_preserves_exact_closing_balance(self):
        db = MagicMock()
        db.execute.return_value = Result([{
            "account_id": ACCOUNT_A, "code": "100", "name": "Cash", "account_type": "asset",
            "opening_balance": Decimal("10000.01"), "movement": Decimal("0.02"),
            "period_debit_total": Decimal("0.02"), "period_credit_total": Decimal("0.00"),
            "closing_balance": Decimal("10000.03"), "voucher_count": 0, "source_types": [], "id": None,
        }])
        from app.services.pagination import cursor_page
        cursor = cursor_page([
            {"transaction_date": "2026-01-02", "created_at": "2026-01-02T00:00:00+00:00",
             "id": str(ACCOUNT_A), "line_no": 1},
            {"transaction_date": "2026-01-02", "created_at": "2026-01-02T00:00:00+00:00",
             "id": str(ACCOUNT_B), "line_no": 1},
        ], 1, ("transaction_date", "created_at", "id", "line_no"))["next_cursor"]
        with localcontext() as context:
            context.prec = 4
            result = reports.account_ledger(db, COMPANY, ACCOUNT_A, date(2026, 1, 1),
                                            date(2026, 1, 31), 1, cursor)
        self.assertEqual(result["displayed_closing_balance"], Decimal("10000.03"))
        self.assertEqual(result["closing_balance"], Decimal("10000.03"))

    def test_day_book_limits_whole_vouchers_and_preserves_lines(self):
        db = MagicMock()
        common = {"voucher_count": 0, "source_types": [], "description": "Voucher", "source_type": "manual",
                  "source_id": "test", "reversal_of": None, "line_code": "100", "line_name": "Cash",
                  "line_account_type": "asset"}
        first = {**common, "id": ACCOUNT_A, "voucher_date": date(2026, 1, 1),
                 "transaction_date": date(2026, 1, 1), "created_at": "2026-01-01T00:00:00+00:00",
                 "line_voucher_id": ACCOUNT_A}
        second = {**common, "id": ACCOUNT_B, "voucher_date": date(2026, 1, 2),
                  "transaction_date": date(2026, 1, 2), "created_at": "2026-01-02T00:00:00+00:00",
                  "line_voucher_id": ACCOUNT_B}
        db.execute.return_value = Result([
            {**first, "line_no": 1, "debit": Decimal("10"), "credit": Decimal("0")},
            {**first, "line_no": 2, "debit": Decimal("0"), "credit": Decimal("10")},
            {**second, "line_no": 1, "debit": Decimal("10"), "credit": Decimal("0")},
        ])
        result = reports.day_book(db, COMPANY, date(2026, 1, 1), date(2026, 1, 31), 1)
        self.assertTrue(result["has_more"])
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(len(result["items"][0]["lines"]), 2)
        db.execute.assert_called_once()


if __name__ == "__main__":
    unittest.main()
