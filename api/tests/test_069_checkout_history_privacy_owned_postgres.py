"""Verify checkout privacy upgrade from the pre-ledger revision."""
import os
import unittest

from sqlalchemy import text

import test_069_checkout_policy_scope_owned_postgres as old_checkout
import test_borrowing_gl_review_postgres as support
import test_checkout_policy_scope_owned_postgres as checkout


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class CheckoutHistoryPrivacy069Tests(unittest.TestCase):
    revision_target = "069_ai_upload_limit"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    setUp = checkout.CheckoutPolicyScopeTests.setUp
    payload = checkout.CheckoutPolicyScopeTests.payload

    def restrict_order_reads(self):
        with self.session() as db:
            self.assertFalse(db.execute(text("""select has_column_privilege(current_user,
                'shop_orders','credentials','select')""")).scalar_one())

    def test_upgrade_069_to_head_keeps_checkout_and_retries(self):
        from alembic import command
        from alembic.config import Config

        checkout.CheckoutPolicyScopeTests.test_public_availability_works_under_runtime_role(self)
        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        command.upgrade(cfg, "head")
        checkout.CheckoutPolicyScopeTests.test_order_pricing_does_not_receive_credential_snapshot(self)
        old_checkout.CheckoutPolicyScope069Tests.test_order_confirmation_does_not_require_scoped_credentials(self)
