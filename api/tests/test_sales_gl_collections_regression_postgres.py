"""Re-run existing mixed-source tests after the collection migration."""
import os
import unittest

import test_mixed_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class Migration083MixedRegressionTests(support.MixedGLPostgresTests):
    @classmethod
    def setUpClass(cls):
        support.MixedGLPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            root = support.borrowing_tests.support.ROOT
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "083_sales_gl_collections")
        except BaseException:
            support.MixedGLPostgresTests.tearDownClass.__func__(cls)
            raise
