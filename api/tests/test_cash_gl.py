import os
import runpy
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

from fastapi import HTTPException

from app.schemas.accounts import AccountTransactionCreate, PeriodLockCreate, PeriodLockReopen, TransactionReverseCreate
from app.services import cash_gl
from app.services.accounts_service import AccountsService
from app.services.manual_cash_posting_plan import LedgerAccount, MappedAccount

COMPANY = UUID(int=1)
OTHER = UUID(int=2)
ACCOUNT = UUID(int=3)
LEDGER = UUID(int=4)
COUNTERPART = UUID(int=5)
TRANSACTION = UUID(int=6)
VOUCHER = UUID(int=7)
FLAGS = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
         "TENALI_CASH_GL_TEST_COMPANY_IDS": str(COMPANY)}


def db_for(role="owner"):
    db = Mock()
    db.info = {"tenant_context": {"company_id": str(COMPANY), "role": role}}
    return db


class CashLedgerTests(unittest.TestCase):
    def test_read_endpoints_unavailable_without_database_access_when_disabled(self):
        db = db_for("staff")
        db.info["tenant_context"]["modules"] = ["accounts"]
        with patch.dict(os.environ, {"TENALI_CASH_GL_ENABLED": "", "TENALI_GENERAL_LEDGER_ENABLED": ""}):
            for operation in (cash_gl.activation_status, cash_gl.counterparts):
                with self.subTest(operation=operation.__name__), self.assertRaises(HTTPException) as error:
                    operation(db, COMPANY)
                self.assertEqual(error.exception.status_code, 404)
        db.execute.assert_not_called()

    def test_read_endpoints_require_scoped_accounts_access(self):
        with patch.dict(os.environ, FLAGS):
            for role, modules, company in (("staff", ["inventory"], COMPANY), ("public", None, COMPANY),
                                           ("owner", None, OTHER)):
                db = db_for(role)
                db.info["tenant_context"]["modules"] = modules
                with self.subTest(role=role, company=company), self.assertRaises(HTTPException) as error:
                    cash_gl.activation_status(db, company)
                self.assertEqual(error.exception.status_code, 403)
                db.execute.assert_not_called()

    def test_inactive_tenant_has_no_counterpart_table_queries(self):
        db = db_for("staff")
        db.info["tenant_context"]["modules"] = ["accounts"]
        db.execute.return_value.scalar_one.return_value = False
        with patch.dict(os.environ, FLAGS):
            self.assertEqual(cash_gl.activation_status(db, COMPANY), {"active": False})
            self.assertEqual(cash_gl.counterparts(db, COMPANY), {"items": []})
        self.assertEqual(db.execute.call_count, 2)
        for call in db.execute.call_args_list:
            self.assertIn("from companies", str(call.args[0]))
            self.assertEqual(call.args[1]["company"], str(COMPANY))

    def test_counterparts_for_authorized_members_are_tenant_scoped_and_minimal(self):
        for role in ("staff", "owner", "admin"):
            db = db_for(role)
            db.info["tenant_context"].update(modules=["accounts"], store_ids=[str(UUID(int=20))])
            db.execute.return_value.scalar_one.return_value = True
            db.execute.return_value.mappings.return_value.all.return_value = [
                {"id": COUNTERPART, "code": "500", "name": "Expense", "account_type": "expense",
                 "company_id": COMPANY}]
            with self.subTest(role=role), patch.dict(os.environ, FLAGS):
                result = cash_gl.counterparts(db, COMPANY)
            self.assertEqual(result, {"items": [{"id": COUNTERPART, "code": "500", "name": "Expense",
                                                  "account_type": "expense"}]})
            query, params = db.execute.call_args.args
            self.assertIn("g.company_id=:company", str(query))
            self.assertIn("g.is_active", str(query))
            self.assertIn("not exists", str(query))
            self.assertEqual(params["company"], str(COMPANY))

    def test_viewer_can_read_activation_but_not_counterparts(self):
        db = db_for("viewer")
        db.info["tenant_context"]["modules"] = ["accounts"]
        db.execute.return_value.scalar_one.return_value = True
        with patch.dict(os.environ, FLAGS):
            self.assertEqual(cash_gl.activation_status(db, COMPANY), {"active": True})
            with self.assertRaises(HTTPException) as error:
                cash_gl.counterparts(db, COMPANY)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(db.execute.call_count, 2)

    def test_feature_off_never_reads_new_schema(self):
        db = db_for()
        with patch.dict(os.environ, {"TENALI_CASH_GL_ENABLED": "", "TENALI_GENERAL_LEDGER_ENABLED": ""}):
            self.assertFalse(cash_gl.locked_active(db, COMPANY))
            with self.assertRaises(HTTPException) as error:
                cash_gl.status(db, COMPANY)
        self.assertEqual(error.exception.status_code, 404)
        db.execute.assert_not_called()

    def test_configuration_requires_same_tenant_and_admin(self):
        with patch.dict(os.environ, FLAGS):
            for db, company in ((db_for("staff"), COMPANY), (db_for(), OTHER)):
                with self.subTest(company=company), self.assertRaises(HTTPException) as error:
                    cash_gl.activate(db, company, "NEW TEST TENANT")
                self.assertEqual(error.exception.status_code, 403)
                db.execute.assert_not_called()

    def test_activation_requires_confirmation_and_empty_history(self):
        db = db_for()
        with patch.dict(os.environ, FLAGS), patch.object(cash_gl.general_ledger, "lock_ledger_period"):
            with self.assertRaises(HTTPException):
                cash_gl.activate(db, COMPANY, "yes")
            db.execute.assert_not_called()
            db.execute.return_value.scalar_one.return_value = False
            db.execute.return_value.scalar.return_value = True
            with self.assertRaises(HTTPException) as error:
                cash_gl.activate(db, COMPANY, "NEW TEST TENANT")
            self.assertIn("before this company records any sale", error.exception.detail)
            self.assertFalse(any("update companies" in str(call.args[0]) for call in db.execute.call_args_list))

    def test_activation_on_empty_tenant_writes_only_after_checks(self):
        db = db_for()
        db.execute.return_value.scalar_one.return_value = False
        db.execute.return_value.scalar.return_value = False
        with patch.dict(os.environ, FLAGS), patch.object(cash_gl.general_ledger, "lock_ledger_period"):
            self.assertEqual(cash_gl.activate(db, COMPANY, "SWITCH ON THE BOOKS"), {"active": True})
        statements = [str(call.args[0]) for call in db.execute.call_args_list]
        self.assertIn("for update", statements[0])
        self.assertIn("from account_transactions", statements[1])
        self.assertIn("update companies", statements[2])
        db.commit.assert_not_called()

    def test_activation_requires_explicit_test_tenant_allowlist(self):
        db = db_for()
        with patch.dict(os.environ, {**FLAGS, "TENALI_CASH_GL_TEST_COMPANY_IDS": ""}), \
             self.assertRaises(HTTPException) as error:
            cash_gl.activate(db, COMPANY, "NEW TEST TENANT")
        self.assertEqual(error.exception.status_code, 403)
        db.execute.assert_not_called()

    def test_post_creates_link_with_direction_and_caller_owns_commit(self):
        db = db_for()
        mapped = MappedAccount(ACCOUNT, COMPANY, "bank", True, None, LedgerAccount(LEDGER, COMPANY, "asset", True))
        counterpart = LedgerAccount(COUNTERPART, COMPANY, "expense", True)
        tx = {"id": TRANSACTION, "from_account_id": ACCOUNT, "to_account_id": None,
              "description": "Rent", "amount": Decimal("15.00"), "transaction_date": date(2026, 1, 1)}
        with patch.object(cash_gl, "_load_account", return_value=mapped), \
             patch.object(cash_gl, "_counterpart", return_value=counterpart), \
             patch.object(cash_gl.general_ledger, "post_voucher", return_value={"id": VOUCHER}) as post:
            cash_gl.post(db, COMPANY, tx, COUNTERPART)
        voucher = post.call_args.args[2]
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines],
                         [(COUNTERPART, Decimal("15"), 0), (LEDGER, 0, Decimal("15"))])
        self.assertEqual(voucher.source_id, str(TRANSACTION))
        self.assertEqual(db.execute.call_args.args[1]["voucher"], VOUCHER)
        db.commit.assert_not_called()

    def test_mapped_cash_ledger_cannot_be_a_one_sided_counterpart(self):
        db = db_for()
        db.execute.return_value.scalar.return_value = True
        ledger = LedgerAccount(LEDGER, COMPANY, "asset", True)
        with patch.object(cash_gl, "_load_ledger", return_value=ledger), self.assertRaises(HTTPException) as error:
            cash_gl._counterpart(db, str(COMPANY), LEDGER)
        self.assertIn("transfer", error.exception.detail)

    def test_mapping_rejects_ledger_with_prior_activity(self):
        db = db_for()
        account = {"id": ACCOUNT, "company_id": COMPANY, "account_type": "bank", "is_active": True,
                   "party_id": None, "opening_balance": Decimal(0)}
        db.execute.return_value.mappings.return_value.first.return_value = account
        db.execute.return_value.scalar_one_or_none.return_value = None
        db.execute.return_value.scalar.return_value = True
        ledger = LedgerAccount(LEDGER, COMPANY, "asset", True)
        with patch.dict(os.environ, FLAGS), patch.object(cash_gl.general_ledger, "lock_ledger_period"), \
             patch.object(cash_gl, "_borrowing_active", return_value=False), \
             patch.object(cash_gl, "_load_ledger", return_value=ledger), self.assertRaises(HTTPException) as error:
            cash_gl.set_mapping(db, COMPANY, ACCOUNT, LEDGER)
        self.assertIn("unused ledger", error.exception.detail)
        self.assertFalse(any("insert into cash_gl_mappings" in str(call.args[0]) for call in db.execute.call_args_list))

    def test_reversal_links_original_and_never_commits(self):
        db = db_for()
        db.execute.return_value.scalar_one.return_value = VOUCHER
        original = {"id": TRANSACTION, "source_type": None}
        reversal = {"id": UUID(int=8), "description": "Undo", "transaction_date": date(2026, 1, 2)}
        with patch.object(cash_gl.general_ledger, "reverse_voucher", return_value={"id": UUID(int=9)}) as reverse:
            cash_gl.reverse(db, COMPANY, original, reversal)
        self.assertEqual(reverse.call_args.args[2], VOUCHER)
        self.assertEqual(reverse.call_args.args[3].source_id, str(reversal["id"]))
        db.commit.assert_not_called()

    def test_failed_post_cannot_commit_operational_transaction(self):
        db = db_for()
        tx = {"id": TRANSACTION, "from_account_id": ACCOUNT, "to_account_id": None,
              "amount": Decimal("1.00"), "description": "test", "transaction_date": date(2026, 1, 1)}
        def execute(query, params=None):
            result = Mock()
            result.scalar_one.return_value = "read committed"
            if "insert into account_transactions" in str(query):
                result.mappings.return_value.first.return_value = tx
            else:
                result.scalar_one_or_none.return_value = ACCOUNT
            return result
        db.execute.side_effect = execute
        service = AccountsService(db)
        payload = AccountTransactionCreate(from_account_id=ACCOUNT, amount=Decimal("1"),
                                           transaction_date=date(2026, 1, 1))
        with patch.object(service, "_ensure_transaction_extensions"), \
             patch.object(service, "_resolve_company_id", return_value=str(COMPANY)), \
             patch("app.services.accounts_service.assert_period_open"), \
             patch.object(cash_gl, "locked_active", return_value=True), \
             patch.object(cash_gl, "post", side_effect=HTTPException(422, "Select a counterpart")):
            with self.assertRaises(HTTPException):
                service.create_transaction(str(COMPANY), payload)
        db.commit.assert_not_called()

    def test_create_posts_before_commit_and_off_path_never_posts(self):
        tx = {"id": TRANSACTION, "from_account_id": ACCOUNT, "to_account_id": None,
              "amount": Decimal("1.00"), "description": "test", "transaction_date": date(2026, 1, 1)}
        payload = AccountTransactionCreate(from_account_id=ACCOUNT, amount=Decimal("1"),
                                           transaction_date=date(2026, 1, 1))
        for enabled in (False, True):
            db, events, statements = db_for(), [], []
            def execute(query, params=None):
                sql = str(query)
                statements.append(sql)
                result = Mock()
                result.scalar_one.return_value = "read committed"
                if "insert into account_transactions" in sql:
                    result.mappings.return_value.first.return_value = tx
                else:
                    result.scalar_one_or_none.return_value = ACCOUNT
                return result
            db.execute.side_effect = execute
            db.commit.side_effect = lambda: events.append("commit")
            service = AccountsService(db)
            with patch.object(service, "_ensure_transaction_extensions"), \
                 patch.object(service, "_resolve_company_id", return_value=str(COMPANY)), \
                 patch("app.services.accounts_service.assert_period_open"), \
                 patch.object(cash_gl, "locked_active", return_value=enabled), \
                 patch.object(cash_gl, "post", side_effect=lambda *args, **kwargs: events.append("post")):
                service.create_transaction(str(COMPANY), payload)
            self.assertEqual(events, ["post", "commit"] if enabled else ["commit"])
            if not enabled:
                self.assertFalse(any("cash_gl_" in sql or "gl_vouchers" in sql for sql in statements))

    def test_reversal_retry_returns_same_link_and_conflicting_details_fail(self):
        db = db_for()
        reversal_id = UUID(int=8)
        original = {"id": TRANSACTION, "company_id": COMPANY, "from_account_id": ACCOUNT,
                    "to_account_id": None, "amount": Decimal("1"), "payment_mode": "bank",
                    "reference": "r", "category": None, "description": "test",
                    "transaction_date": date(2026, 1, 1), "source_type": None, "source_id": None,
                    "reversal_of_transaction_id": None, "created_at": None}
        prior = {**original, "id": reversal_id, "from_account_id": None, "to_account_id": ACCOUNT,
                 "transaction_date": date(2026, 1, 2), "description": "undo", "source_type": "reversal",
                 "source_id": TRANSACTION, "reversal_of_transaction_id": TRANSACTION, "cash_gl_voucher_id": VOUCHER}
        def execute(query, params=None):
            sql = str(query)
            result = Mock()
            if sql == "show transaction_isolation":
                result.scalar_one.return_value = "read committed"
            elif "pg_advisory_xact_lock" in sql:
                pass
            elif "to_regclass" in sql:
                result.scalar_one.return_value = None
            elif "select source_type, source_id" in sql:
                result.mappings.return_value.first.return_value = original
            elif "for update" in sql:
                result.mappings.return_value.first.return_value = original
            elif "select cash_gl_voucher_id" in sql:
                result.scalar_one.return_value = VOUCHER
            elif "select id" in sql and "reversal_of_transaction_id = :transaction_id" in sql:
                result.scalar_one_or_none.return_value = reversal_id
            elif "cash_gl_voucher_id" in sql:
                result.mappings.return_value.one.return_value = prior
            else:
                self.fail(f"Unexpected SQL: {sql}")
            return result
        db.execute.side_effect = execute
        service = AccountsService(db)
        with patch.object(service, "_ensure_transaction_extensions"), patch.object(service, "_ensure_borrowings_table"), \
             patch.object(service, "_resolve_company_id", return_value=str(COMPANY)), \
             patch.object(service, "_lock_reversal_source", return_value=None), \
             patch.object(cash_gl, "locked_active", return_value=True), \
             patch.object(cash_gl, "reverse") as reverse:
            result = service.reverse_transaction(str(TRANSACTION), str(COMPANY), TransactionReverseCreate(notes="undo"))
            self.assertEqual(result["reversal_transaction"]["id"], reversal_id)
            self.assertTrue(result["original_transaction"]["is_reversed"])
            with self.assertRaises(HTTPException) as error:
                service.reverse_transaction(str(TRANSACTION), str(COMPANY), TransactionReverseCreate(notes="different"))
            self.assertEqual(error.exception.status_code, 409)
            reverse.assert_not_called()
        db.commit.assert_not_called()

    def test_ai_preview_and_apply_use_cash_validation_and_account_service(self):
        from app.ai import operations_writes
        db = db_for()
        values = {"from_account_id": str(ACCOUNT), "to_account_id": None, "amount": "5.00",
                  "transaction_date": "2026-01-01", "payment_mode": "bank", "description": "Rent",
                  "reference": None, "category": None, "counterpart_ledger_account_id": str(COUNTERPART)}
        with patch.object(cash_gl, "locked_active", return_value=True), \
             patch.object(cash_gl, "preview", return_value={"debit_ledger_account_id": str(COUNTERPART),
                                                             "credit_ledger_account_id": str(LEDGER)}) as preview, \
             patch.object(operations_writes, "AccountsService") as accounts:
            result = operations_writes.preview(db, str(COMPANY), "account_transaction_create", None, values)
            self.assertIn("linked cash ledger voucher", result["ledger_effect"])
            self.assertEqual(preview.call_args.args[2].counterpart_ledger_account_id, COUNTERPART)
            operations_writes.apply(db, str(COMPANY), "account_transaction_create", None, values)
            self.assertEqual(accounts.return_value.create_transaction.call_args.args[1].counterpart_ledger_account_id,
                             COUNTERPART)
            self.assertFalse(accounts.return_value.create_transaction.call_args.kwargs["commit"])

    def test_deletion_preview_blocks_linked_sources_and_reset(self):
        from app.services.transaction_deletion import Plan, TransactionDeletionService
        db = db_for()
        db.execute.return_value.scalar_one.return_value = None
        service = TransactionDeletionService(db, str(COMPANY))
        with patch.object(cash_gl, "active", return_value=True), \
             patch.object(service, "_one", return_value={"found": 1}), \
             patch.object(service, "_stock_changes", return_value=[]), \
             patch.object(service, "_account_changes", return_value=[]):
            for kind in ("account_transaction", "all"):
                plan = Plan(kind, str(TRANSACTION))
                plan.label = "Transaction"
                if kind == "all":
                    plan.counts["account_transactions"] = 1
                else:
                    plan.add("account_transactions", TRANSACTION, "Transaction")
                result = service._render(plan, False)
                self.assertFalse(result["can_delete"])
                self.assertIn("cannot be deleted", result["blockers"][0])

    def test_migration_has_deferred_and_immutable_guards(self):
        migration = runpy.run_path(str(Path(__file__).parents[1] / "alembic" / "versions" / "073_cash_gl_mapping.py"))
        with patch.object(migration["op"], "execute") as execute:
            migration["upgrade"]()
        ddl = execute.call_args.args[0]
        self.assertEqual(migration["down_revision"], "072_purchase_gst_policy")
        for required in ("default false", "deferrable initially deferred", "cash_gl_voucher_once",
                         "cash_gl_guard_voucher", "cash_gl_verify_voucher", "cash_gl_guard_mapping",
                         "cash_gl_source_guard", "Cash ledger activation cannot be disabled",
                         "This account transaction source is unsupported"):
            self.assertIn(required, ddl)

    def test_close_and_reopen_serialize_without_accessing_ledger_tables_when_off(self):
        db = db_for()
        statements = []
        def execute(query, params=None):
            sql = str(query)
            statements.append(sql)
            result = Mock()
            result.scalar_one.return_value = "read committed"
            result.scalar_one_or_none.return_value = None
            result.mappings.return_value.first.return_value = {"id": UUID(int=11)}
            return result
        db.execute.side_effect = execute
        service = AccountsService(db)
        with patch.dict(os.environ, {"TENALI_CASH_GL_ENABLED": "", "TENALI_GENERAL_LEDGER_ENABLED": ""}), \
             patch.object(service, "_resolve_company_id", return_value=str(COMPANY)), \
             patch("app.services.accounts_service.ensure_period_locks_table"):
            service.close_period(str(COMPANY), PeriodLockCreate(period_start=date(2026, 1, 1),
                                                                 period_end=date(2026, 1, 31)))
            service.reopen_period(str(UUID(int=11)), str(COMPANY), PeriodLockReopen())
        self.assertEqual(sum("pg_advisory_xact_lock" in sql for sql in statements), 2)
        self.assertLess(next(i for i, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql),
                        next(i for i, sql in enumerate(statements) if "insert into accounting_period_locks" in sql))
        reopen = next(i for i, sql in enumerate(statements) if "update accounting_period_locks" in sql)
        self.assertIn("pg_advisory_xact_lock", statements[reopen - 1])
        self.assertFalse(any("gl_accounts" in sql or "gl_vouchers" in sql or "gl_lines" in sql for sql in statements))


if __name__ == "__main__":
    unittest.main()
