"""Exercise three-tenant financial reports at revision 087."""
import os

from sqlalchemy import text

import test_086_three_tenant_reports_owned_postgres as support


class ThreeTenantReports087Tests(support.ThreeTenantReports086Tests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            from alembic import command
            from alembic.config import Config

            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            root = support.support.borrowing_support.support.ROOT
            config = Config(str(root / "api" / "alembic.ini"))
            config.set_main_option("script_location", str(root / "api" / "alembic"))
            command.upgrade(config, "087_checkout_history_privacy")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != \
                        "087_checkout_history_privacy":
                    raise RuntimeError("Unexpected migration revision")
        except BaseException:
            cls.tearDownClass()
            raise
