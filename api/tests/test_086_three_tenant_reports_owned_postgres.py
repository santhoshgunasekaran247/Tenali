"""Three-tenant combined reports with the legacy return fence installed."""
import os

from sqlalchemy import text

import test_three_tenant_loan_expense_owned_postgres as support


class ThreeTenantReports086Tests(support.ThreeTenantLoanExpenseOwnedPostgresTests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            from alembic import command
            from alembic.config import Config

            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            root = support.borrowing_support.support.ROOT
            config = Config(str(root / "api" / "alembic.ini"))
            config.set_main_option("script_location", str(root / "api" / "alembic"))
            command.upgrade(config, "086_legacy_return_fence")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != \
                        "086_legacy_return_fence":
                    raise RuntimeError("Unexpected migration revision")
        except BaseException:
            cls.tearDownClass()
            raise
