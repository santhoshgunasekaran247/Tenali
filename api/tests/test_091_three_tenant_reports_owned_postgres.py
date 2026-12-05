"""Verify three-tenant accounting workflows with protected purchase retries."""
import os
from pathlib import Path

from sqlalchemy import text

import test_090_three_tenant_reports_owned_postgres as support


class ThreeTenantReports091Tests(support.ThreeTenantReports090Tests):
    legacy_retry_fixture = False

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
            command.upgrade(config, "091_purchase_retry_integrity")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != \
                        "091_purchase_retry_integrity":
                    raise RuntimeError("Unexpected migration revision")
        except BaseException:
            super().tearDownClass()
            raise
