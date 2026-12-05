"""Verify the retry migration refuses pre-existing service ledger purchases."""
from datetime import date
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from threading import Event
import time
import unittest

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_090_test_service_policy_approval_owned_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class PurchaseRetryUpgradeTests(unittest.TestCase):
    revision_target = "090_test_service_policy_approval"
    setUpClass = classmethod(support.TestServicePolicyApproval.setUpClass.__func__)
    tearDownClass = classmethod(support.TestServicePolicyApproval.tearDownClass.__func__)
    setUp = support.TestServicePolicyApproval.setUp
    connection = support.TestServicePolicyApproval.connection
    insert_session = support.TestServicePolicyApproval.insert_session
    bind = support.TestServicePolicyApproval.bind
    proof = support.TestServicePolicyApproval.proof
    set_proof = support.TestServicePolicyApproval.set_proof
    allow = support.TestServicePolicyApproval.allow
    activate = support.TestServicePolicyApproval.activate

    def test_upgrade_rejects_stale_snapshot_isolation(self):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        path = support.fixture.ROOT / "api" / "alembic" / "versions" / "091_purchase_retry_integrity.py"
        spec = importlib.util.spec_from_file_location("purchase_retry_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with Operations.context(MigrationContext.configure(conn)):
                with self.assertRaises(DBAPIError) as error:
                    module.upgrade()
            self.assertIn("requires read committed isolation", str(error.exception))

    def test_inflight_linked_purchase_refuses_upgrade_without_modification(self):
        from alembic import command
        from alembic.config import Config
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger

        cookie, _ = self.insert_session()
        self.allow()
        config = Config(str(support.fixture.ROOT / "api" / "alembic.ini"))
        config.set_main_option("script_location", str(support.fixture.ROOT / "api" / "alembic"))
        started = Event()

        def upgrade():
            started.set()
            command.upgrade(config, "091_purchase_retry_integrity")

        with self.connection() as conn, ThreadPoolExecutor(max_workers=1) as pool:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.activate(conn, "purchase")
            conn.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner)},
                             tenali_managed_schema=True)
            purchase = conn.execute(text("""insert into purchases(company_id,vendor_party_id,purchase_date,
                subtotal,gst_total,total,receipt_type,purchase_gl_service_attested,purchase_gl_reviewed_by,line_items)
                values(:company,:party,'2026-01-01',10,0,10,'SERVICE',true,:owner,
                '[{"quantity":"1","rate":"10","taxable":"10","gst_amount":"0","gst_rate":"0"}]')
                returning id"""), {"company": self.company, "party": self.party, "owner": self.owner}).scalar_one()
            voucher = general_ledger.post_voucher(conn, str(self.company), VoucherCreate(
                voucher_date=date(2026, 1, 1), description="Existing service",
                source_type="purchase_service", source_id=str(purchase),
                lines=[{"account_id": self.expense, "debit": "10"},
                       {"account_id": self.liability, "credit": "10"}]))
            conn.execute(text("update purchases set purchase_gl_voucher_id=:voucher where id=:purchase"),
                         {"voucher": voucher["id"], "purchase": purchase})
            conn.info.pop("tenant_context", None)
            conn.info.pop("tenali_managed_schema", None)
            try:
                pending = pool.submit(upgrade)
                self.assertTrue(started.wait(5))
                deadline = time.monotonic() + 5
                waiting = False
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        waiting = observer.execute(text("""select exists(select 1 from pg_stat_activity
                            where pid<>pg_backend_pid() and wait_event_type='Lock'
                            and query like '%lock table public.purchases in share row exclusive mode%')""")).scalar_one()
                    if waiting:
                        break
                    time.sleep(0.05)
                self.assertTrue(waiting, "Migration did not wait for the in-flight purchase")
                conn.commit()
                with self.assertRaises(DBAPIError):
                    pending.result(timeout=10)
            finally:
                if conn.in_transaction():
                    conn.rollback()
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             self.revision_target)
            self.assertEqual(conn.execute(text("select purchase_gl_voucher_id from purchases where id=:id"),
                                          {"id": purchase}).scalar_one(), voucher["id"])
            self.assertIsNone(conn.execute(text("select to_regclass('purchase_service_retry_links')")).scalar_one())
