"""Re-run mixed accounting tests after the purchase-payment migration."""
import os
import unittest

import test_sales_gl_collections_regression_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class Migration084MixedRegressionTests(support.Migration083MixedRegressionTests):
    @classmethod
    def setUpClass(cls):
        support.Migration083MixedRegressionTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            root = support.support.borrowing_tests.support.ROOT
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "084_purchase_gl_payments")
        except BaseException:
            support.Migration083MixedRegressionTests.tearDownClass.__func__(cls)
            raise
