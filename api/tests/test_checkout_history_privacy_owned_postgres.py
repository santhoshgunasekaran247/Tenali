"""Provider snapshot isolation on an owned disposable PostgreSQL cluster."""
import json
import os
import unittest
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support
import test_online_order_accounting_owned_postgres as online


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class CheckoutHistoryPrivacyTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    setUp = online.OnlineOrderAccountingTests.setUp
    order = online.OnlineOrderAccountingTests.order

    def config(self):
        from alembic.config import Config
        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        return cfg

    def test_roundtrip_archives_audit_isolation_and_fences(self):
        from alembic import command
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.ai.operations_reads import lookup
        from app.api.routes import reports
        from app.api.routes.reports import audit_events
        from app.services.transaction_deletion import TransactionDeletionService

        order = self.order("cod")
        with self.engine.begin() as conn:
            conn.execute(text("update shop_orders set credentials='synthetic-order' where id=:id"), {"id": order})
            conn.execute(text("""alter default privileges grant select,insert,update,delete on tables
                to tenali_runtime with grant option"""))
            for company in (self.company, self.other):
                batch = conn.execute(text("""insert into transaction_deletions(company_id,kind,label,reason,summary)
                    values(:company,'all','Synthetic','Synthetic','{}') returning id"""),
                    {"company": company}).scalar_one()
                for kind in ("shop_orders", "expenses"):
                    conn.execute(text("""insert into deleted_records(deletion_id,company_id,entity_type,entity_id,payload)
                        values(:batch,:company,:kind,:id,cast(:payload as jsonb))"""),
                        {"batch": batch, "company": company, "kind": kind, "id": uuid4(),
                         "payload": json.dumps({"credentials": "synthetic-archive", "status": "confirmed",
                                                "line_items": [{"description": "retained",
                                                                "nested": {"Credentials": "synthetic-nested"}}]})})
                for kind in ("shop_orders", "checkout_settings"):
                    conn.execute(text("""insert into audit_events(company_id,action,entity_type,entity_id,old_value,new_value)
                        values(:company,'UPDATE',:kind,:id,cast(:value as jsonb),cast(:value as jsonb))"""),
                        {"company": company, "kind": kind, "id": uuid4(),
                         "value": json.dumps({"credentials": "synthetic-audit", "status": "confirmed",
                                              "enabled": True})})
            # Simulate deployments that attached the generic audit trigger to either table.
            for table in ("shop_orders", "checkout_settings"):
                conn.execute(text(f"""create trigger privacy_probe_audit after insert or update or delete on {table}
                    for each row execute function tenali_operational_audit()"""))

        cfg = self.config()
        try:
            command.upgrade(cfg, "087_checkout_history_privacy")
            with self.engine.begin() as conn:
                self.assertFalse(conn.execute(text("""select has_table_privilege('tenali_runtime',
                    'tenali_visible_audit_events','select with grant option')""")).scalar_one())
                conn.execute(text("update checkout_settings set credentials='synthetic-future' where company_id=:company"),
                             {"company": self.company})
                conn.execute(text("update shop_orders set credentials='synthetic-future' where id=:id"), {"id": order})
            with self.session() as db:
                for query in (
                    "select credentials from shop_orders",
                    "select * from shop_orders",
                    "select row_to_json(o) from shop_orders o",
                    "update shop_orders set shipping_error=null returning credentials",
                    "select credentials from checkout_settings",
                    "select payload from deleted_records",
                    "select old_value from audit_events",
                    "select new_value from audit_events",
                    "update tenali_visible_audit_events set action='tampered'",
                    "delete from tenali_visible_deleted_records",
                ):
                    with self.subTest(query=query), self.assertRaises(DBAPIError) as error:
                        with db.begin_nested():
                            db.execute(text(query)).all()
                    self.assertEqual(error.exception.orig.sqlstate, "42501")
                records = db.execute(text("""select company_id,entity_type,payload
                    from tenali_visible_deleted_records""")).mappings().all()
                self.assertEqual(len(records), 2)
                self.assertTrue(all(row["company_id"] == self.company for row in records))
                shop = next(row["payload"] for row in records if row["entity_type"] == "shop_orders")
                self.assertEqual(shop, {"status": "confirmed"})
                expense = next(row["payload"] for row in records if row["entity_type"] == "expenses")
                self.assertEqual(expense["line_items"], [{"description": "retained", "nested": {}}])
                self.assertNotIn("credentials", expense)
                audits = db.execute(text("""select entity_type,old_value,new_value
                    from tenali_visible_audit_events where entity_type in ('shop_orders','checkout_settings')""")).mappings().all()
                self.assertGreaterEqual(len(audits), 4)
                self.assertTrue(all("credentials" not in (row["old_value"] or {})
                                    and "credentials" not in (row["new_value"] or {}) for row in audits))
                self.assertTrue(any((row["new_value"] or {}).get("enabled") is True for row in audits))
                self.assertTrue(any((row["new_value"] or {}).get("status") == "confirmed" for row in audits))
                report = audit_events(company_id=None, from_date=None, to_date=None, limit=500, offset=0,
                                      page_size=None, cursor=None, db=db)
                self.assertTrue(any(event["entity_type"] == "shop_orders" for event in report["items"]))
                self.assertNotIn("synthetic-audit", json.dumps(report, default=str))
                self.assertNotIn("synthetic-future", json.dumps(report, default=str))
                args = SimpleNamespace(query="", limit=100, from_date=None, to_date=None, as_of=None, store_id=None)
                ai = lookup(db, db.info["tenant_context"], "audit_events", args)
                self.assertTrue(ai["items"])
                self.assertTrue(all("old_value" not in row and "new_value" not in row for row in ai["items"]))
                app = FastAPI()
                app.include_router(reports.router)

                def scoped_db():
                    with self.session() as scoped:
                        yield scoped

                app.dependency_overrides[reports.get_db] = scoped_db
                with TestClient(app) as client:
                    response = client.get("/audit-events?page_size=100")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(any(row["entity_type"] == "shop_orders" for row in response.json()["items"]))
                self.assertNotIn("synthetic-audit", response.text)
                self.assertNotIn("synthetic-future", response.text)
                deletion = TransactionDeletionService(db, str(self.company))
                preview = deletion.preview("all")
                self.assertTrue(preview["can_delete"])
                deletion.delete("all", None, preview["token"], preview["confirm_text"], "Synthetic reset")
            with self.session() as db:
                archived = db.execute(text("""select payload from tenali_visible_deleted_records
                    where entity_type='shop_orders' and entity_id=:id"""), {"id": order}).scalar_one()
                self.assertEqual(archived["status"], "confirmed")
                self.assertNotIn("credentials", archived)
            with self.engine.connect() as conn:
                self.assertEqual(conn.execute(text("""select payload->>'credentials' from deleted_records
                    where entity_type='shop_orders' and entity_id=:id"""), {"id": order}).scalar_one(),
                    "synthetic-future")
                self.assertEqual(conn.execute(text("""select payload->>'credentials' from deleted_records
                    where company_id=:company and entity_type='shop_orders' and entity_id<>:id"""),
                    {"company": self.company, "id": order}).scalar_one(), "synthetic-archive")
                self.assertEqual(conn.execute(text("""select old_value->>'credentials' from audit_events
                    where company_id=:company and entity_type='checkout_settings' and old_value->>'credentials'='synthetic-audit'"""),
                    {"company": self.company}).scalar_one(), "synthetic-audit")
                self.assertEqual(conn.execute(text("""select new_value->>'credentials' from audit_events
                    where company_id=:company and entity_type='checkout_settings' and new_value->>'credentials'='synthetic-future'"""),
                    {"company": self.company}).scalar_one(), "synthetic-future")
            with self.session(company=self.other) as db:
                self.assertTrue(all(row[0] == self.other for row in db.execute(
                    text("select company_id from tenali_visible_deleted_records")).all()))
                self.assertEqual(db.execute(text("select count(*) from tenali_visible_deleted_records where company_id=:company"),
                                            {"company": self.company}).scalar_one(), 0)
            with Session(self.engine) as db:
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("select set_config('app.tenant_id','',true)"))
                self.assertEqual(db.execute(text("select count(*) from tenali_visible_audit_events")).scalar_one(), 0)
            with self.engine.begin() as conn:
                conn.execute(text("create role history_privacy_probe nologin"))
            try:
                with self.assertRaises(DBAPIError) as denied:
                    with Session(self.engine) as db:
                        db.execute(text("set local role history_privacy_probe"))
                        db.execute(text("select * from public.tenali_visible_audit_events"))
                self.assertEqual(denied.exception.orig.sqlstate, "42501")
            finally:
                with self.engine.begin() as conn:
                    conn.execute(text("drop role history_privacy_probe"))
            with self.assertRaises(DBAPIError) as fence:
                with self.session() as db:
                    db.execute(text("update companies set cash_gl_active=true where id=:id"), {"id": self.company})
            self.assertIn("requires no expense history", str(fence.exception))

            command.downgrade(cfg, "086_legacy_return_fence")
            with self.session() as db:
                self.assertTrue(db.execute(text("""select has_column_privilege(current_user,
                    'shop_orders','credentials','select')""")).scalar_one())
                self.assertEqual(db.execute(text("""select payload->>'credentials' from deleted_records
                    where entity_type='shop_orders' and entity_id=:id"""), {"id": order}).scalar_one(),
                    "synthetic-future")
                self.assertTrue(db.execute(text("""select has_column_privilege(current_user,
                    'audit_events','old_value','select')""")).scalar_one())
                self.assertIsNone(db.execute(text("select to_regclass('public.tenali_visible_audit_events')")).scalar_one())
                report = audit_events(company_id=None, from_date=None, to_date=None, limit=500, offset=0,
                                      page_size=None, cursor=None, db=db)
                self.assertIn("synthetic-audit", json.dumps(report, default=str))
            command.upgrade(cfg, "087_checkout_history_privacy")
            with self.session() as db:
                self.assertFalse(db.execute(text("""select has_column_privilege(current_user,
                    'shop_orders','credentials','select')""")).scalar_one())
                self.assertIsNone(db.execute(text("""select payload->>'credentials' from tenali_visible_deleted_records
                    where entity_type='shop_orders' and entity_id=:id"""), {"id": order}).scalar_one())
        finally:
            # Restore the baseline for other independent tests in this cluster.
            command.downgrade(cfg, "086_legacy_return_fence")
            with self.engine.begin() as conn:
                conn.execute(text("""alter default privileges revoke select,insert,update,delete
                    on tables from tenali_runtime"""))

    def test_unexpected_public_grant_aborts_without_partial_acl_changes(self):
        from alembic import command

        for table, column in (("shop_orders", "credentials"), ("deleted_records", "payload"),
                              ("audit_events", "old_value"), ("checkout_settings", "credentials")):
            with self.engine.begin() as conn:
                conn.execute(text(f"grant select ({column}) on {table} to public"))
            try:
                with self.subTest(table=table), self.assertRaises(DBAPIError):
                    command.upgrade(self.config(), "087_checkout_history_privacy")
                with self.engine.connect() as conn:
                    self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                                     "086_legacy_return_fence")
                    for target in ("shop_orders", "deleted_records", "audit_events"):
                        self.assertTrue(conn.execute(text("""select has_table_privilege('tenali_runtime',
                            :target,'select')"""), {"target": target}).scalar_one())
                    self.assertIsNone(conn.execute(text("select to_regclass('public.tenali_visible_audit_events')")).scalar_one())
            finally:
                with self.engine.begin() as conn:
                    conn.execute(text(f"revoke select ({column}) on {table} from public"))

    def test_runtime_membership_aborts_upgrade(self):
        from alembic import command

        with self.engine.begin() as conn:
            conn.execute(text("create role history_membership_probe nologin"))
            conn.execute(text("grant history_membership_probe to tenali_runtime"))
        try:
            with self.assertRaises(DBAPIError):
                command.upgrade(self.config(), "087_checkout_history_privacy")
            with self.engine.connect() as conn:
                self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                                 "086_legacy_return_fence")
                self.assertTrue(conn.execute(text("""select has_table_privilege('tenali_runtime',
                    'shop_orders','select')""")).scalar_one())
        finally:
            with self.engine.begin() as conn:
                conn.execute(text("revoke history_membership_probe from tenali_runtime"))
                conn.execute(text("drop role history_membership_probe"))
