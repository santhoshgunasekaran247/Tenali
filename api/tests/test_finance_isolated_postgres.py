"""Run finance concurrency tests only after verifying a runner-owned database."""
import os
import unittest

import test_mixed_gl_postgres as support
import test_finance_concurrency as finance


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class IsolatedFinanceConcurrencyTests(finance.FinanceConcurrencyTests):
    @classmethod
    def setUpClass(cls):
        support.MixedGLPostgresTests.setUpClass.__func__(cls)
        cls.cluster_engine = cls.engine
        try:
            finance.FinanceConcurrencyTests.setUpClass.__func__(cls)
        except BaseException:
            cls.engine = cls.cluster_engine
            support.MixedGLPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            finance.FinanceConcurrencyTests.tearDownClass.__func__(cls)
        finally:
            cls.engine = cls.cluster_engine
            support.MixedGLPostgresTests.tearDownClass.__func__(cls)
