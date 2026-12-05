import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

import dotenv


SALES_TEST = Path(__file__).with_name("test_sales_gl_postgres.py")
DISPOSABLE_URL = "postgresql+psycopg://sales_test:secret@127.0.0.1:56683/sales_gl_test"


class SalesTestIsolationTests(unittest.TestCase):
    def test_import_and_skipped_suite_leave_dotenv_unchanged(self):
        original = dotenv.load_dotenv
        with patch.dict(os.environ, {"SALES_GL_TEST_DATABASE_URL": ""}):
            module = runpy.run_path(str(SALES_TEST))
            self.assertIs(dotenv.load_dotenv, original)
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(module["SalesPostgresTests"])
            result = unittest.TestResult()
            suite.run(result)
            self.assertEqual(len(result.skipped), result.testsRun)
            self.assertGreater(result.testsRun, 0)
        self.assertIs(dotenv.load_dotenv, original)

    def test_enabled_import_restores_dotenv_after_success(self):
        original = dotenv.load_dotenv
        env = {"SALES_GL_TEST_DATABASE_URL": DISPOSABLE_URL, "DATABASE_URL": DISPOSABLE_URL}
        with patch.dict(os.environ, env), \
             patch.object(dotenv, "dotenv_values", return_value={"DATABASE_URL": "postgresql://u:p@db/production"}):
            runpy.run_path(str(SALES_TEST))
            self.assertIs(dotenv.load_dotenv, original)
        self.assertIs(dotenv.load_dotenv, original)

    def test_matching_dotenv_database_is_rejected_and_patch_restored(self):
        original = dotenv.load_dotenv
        env = {"SALES_GL_TEST_DATABASE_URL": DISPOSABLE_URL, "DATABASE_URL": DISPOSABLE_URL}
        with patch.dict(os.environ, env), \
             patch.object(dotenv, "dotenv_values", return_value={"DATABASE_URL": "postgresql://u:p@db/sales_gl_test"}):
            with self.assertRaisesRegex(ValueError, "must differ"):
                runpy.run_path(str(SALES_TEST))
            self.assertIs(dotenv.load_dotenv, original)
        self.assertIs(dotenv.load_dotenv, original)

    def test_mismatched_runtime_url_is_rejected(self):
        env = {"SALES_GL_TEST_DATABASE_URL": DISPOSABLE_URL,
               "DATABASE_URL": "postgresql+psycopg://sales_test:secret@127.0.0.1:56683/other_test"}
        with patch.dict(os.environ, env), self.assertRaisesRegex(RuntimeError, "non-isolated"):
            runpy.run_path(str(SALES_TEST))

    def test_environment_change_after_import_is_rejected_before_connection(self):
        env = {"SALES_GL_TEST_DATABASE_URL": DISPOSABLE_URL, "DATABASE_URL": DISPOSABLE_URL}
        with patch.dict(os.environ, env), \
             patch.object(dotenv, "dotenv_values", return_value={"DATABASE_URL": "postgresql://u:p@db/production"}):
            module = runpy.run_path(str(SALES_TEST))
            with patch.dict(os.environ, {"DATABASE_URL": "postgresql://db/production"}), \
                 self.assertRaisesRegex(RuntimeError, "environment changed"):
                module["SalesPostgresTests"].setUpClass()


if __name__ == "__main__":
    unittest.main()
