"""Verify three-tenant accounting workflows after the test-policy migration."""
import os
from pathlib import Path

from sqlalchemy import text

import test_089_three_tenant_reports_owned_postgres as support


class ThreeTenantReports090Tests(support.ThreeTenantReports089Tests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            from alembic import command
            from alembic.config import Config

            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            root = Path(__file__).resolve().parents[2]
            config = Config(str(root / "api" / "alembic.ini"))
            config.set_main_option("script_location", str(root / "api" / "alembic"))
            command.upgrade(config, "090_test_service_policy_approval")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != \
                        "090_test_service_policy_approval":
                    raise RuntimeError("Unexpected migration revision")
        except BaseException:
            super().tearDownClass()
            raise
