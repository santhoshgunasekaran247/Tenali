"""Verify GST review migration preserves existing service-purchase retry evidence."""
import os
import unittest
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text

import test_091_purchase_service_retry_owned_postgres as purchase_support
import test_090_test_service_policy_approval_owned_postgres as policy_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class SalesGstUpgradeTests(unittest.TestCase):
    revision_target = "091_purchase_retry_integrity"
    setUpClass = classmethod(policy_support.TestServicePolicyApproval.setUpClass.__func__)
    tearDownClass = classmethod(policy_support.TestServicePolicyApproval.tearDownClass.__func__)
    setUp = policy_support.TestServicePolicyApproval.setUp
    connection = policy_support.TestServicePolicyApproval.connection
    insert_session = policy_support.TestServicePolicyApproval.insert_session
    bind = policy_support.TestServicePolicyApproval.bind
    proof = policy_support.TestServicePolicyApproval.proof
    set_proof = policy_support.TestServicePolicyApproval.set_proof
    allow = policy_support.TestServicePolicyApproval.allow
    activate = policy_support.TestServicePolicyApproval.activate
    purchase_session = purchase_support.PurchaseServiceRetry091Tests.purchase_session
    payload = purchase_support.PurchaseServiceRetry091Tests.payload

    def test_existing_purchase_replays_after_upgrade(self):
        from app.services.purchases_service import PurchasesService

        key = str(uuid4())
        with self.purchase_session() as db:
            original = PurchasesService(db).create_purchase(str(self.company), self.payload(key), commit=False)
            db.commit()
            config = Config(str(policy_support.fixture.ROOT / "api" / "alembic.ini"))
            config.set_main_option("script_location", str(policy_support.fixture.ROOT / "api" / "alembic"))
            command.upgrade(config, "092_sales_gst_mapping_review")
            replay = PurchasesService(db).create_purchase(str(self.company), self.payload(key), commit=False)
            self.assertEqual(str(replay["id"]), str(original["id"]))
            self.assertEqual(str(replay["purchase_gl_voucher_id"]), str(original["purchase_gl_voucher_id"]))
            db.rollback()

        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             "092_sales_gst_mapping_review")
            for table in ("purchases", "gl_vouchers", "purchase_service_retry_links", "posting_requests"):
                self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:company"),
                                              {"company": self.company}).scalar_one(), 1)
