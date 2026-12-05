"""Reconcile synthetic posted workflows and period reports at revision 088."""
import os

from sqlalchemy import text

import test_087_accountant_period_reports_owned_postgres as support


class AccountantPeriodReports088Tests(support.AccountantPeriodReports087Tests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            from alembic import command
            from alembic.config import Config

            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            root = support.support.support.support.borrowing_tests.support.ROOT
            config = Config(str(root / "api" / "alembic.ini"))
            config.set_main_option("script_location", str(root / "api" / "alembic"))
            command.upgrade(config, "088_reviewer_session_proof")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != \
                        "088_reviewer_session_proof":
                    raise RuntimeError("Unexpected migration revision")
        except BaseException:
            cls.tearDownClass()
            raise
