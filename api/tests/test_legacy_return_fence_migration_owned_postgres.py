"""Exercise the 085 bypass and the reversible 086 runtime fence."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from queue import Queue
import time
import unittest
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LegacyReturnFenceMigrationTests(unittest.TestCase):
    revision_target = "085_inventory_runtime_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    setUp = support.BorrowingGLReviewPostgresTests.setUp

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def seed(self, company, party, mode, kind):
        identity = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company"),
                                 {"company": company}).scalar_one()
            if kind == "invoice":
                lines = ([{"product_id": str(uuid4())}] if mode == "goods" else
                         [{"variant_id": str(uuid4())}] if mode == "variant" else
                         [{"cgst": "9.00"}] if mode == "line_tax" else
                         [{"igst": "invalid"}] if mode == "bad_tax" else [])
                conn.execute(text("""insert into invoices
                    (id,company_id,store_id,customer_party_id,invoice_number,invoice_date,subtotal,gst_total,total,document_data)
                    values(:id,:company,:store,:party,:number,current_date,100,:gst,100+:gst,cast(:data as jsonb))"""),
                    {"id": identity, "company": company, "store": store, "party": party,
                     "number": identity.hex, "gst": 18 if mode == "tax" else 0,
                     "data": json.dumps({"lines": lines})})
            else:
                conn.execute(text("""insert into purchases
                    (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,gst_total,total,receipt_type,line_items)
                    values(:id,:company,:store,:party,current_date,100,:gst,100+:gst,:receipt,cast(:lines as jsonb))"""),
                    {"id": identity, "company": company, "store": store, "party": party,
                     "gst": 18 if mode == "tax" else 0, "receipt": "PRODUCT" if mode == "goods" else "SERVICE",
                     "lines": json.dumps([{"product_id": str(uuid4())}] if mode == "linegoods" else
                                         [{"gst_amount": "18"}] if mode == "line_tax" else
                                         [{"gst_rate": "invalid"}] if mode == "bad_tax" else [])})
        return identity

    def activate(self, kind, company=None, owner=None, conn=None):
        company, owner = company or self.company, owner or self.owner
        first, second = uuid4(), uuid4()
        conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
            values(:a,:company,:acode,'First',:atype),(:b,:company,:bcode,'Second',:btype)"""),
            {"a": first, "b": second, "company": company, "acode": first.hex, "bcode": second.hex,
             "atype": "asset" if kind == "invoice" else "liability",
             "btype": "income" if kind == "invoice" else "expense"})
        if kind == "invoice":
            statement = """insert into sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:company,:a,:b,:owner,true,true,true)"""
        else:
            statement = """insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:a,:b,:owner,true)"""
        conn.execute(text(statement), {"company": company, "a": first, "b": second, "owner": owner})

    def change(self, db, kind, identity, status):
        table = "invoices" if kind == "invoice" else "purchases"
        return db.execute(text(f"""update {table} set status=:status,cancelled_at=current_date,
            cancellation_reason='SQL test' where id=:id returning id"""),
            {"status": status, "id": identity}).scalar_one_or_none()

    def revision(self, target):
        from alembic import command
        from alembic.config import Config
        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
            raise RuntimeError("DATABASE_URL changed before migration")
        if target == "085_inventory_runtime_fence":
            command.downgrade(cfg, target)
        else:
            command.upgrade(cfg, target)

    def test_bypass_migration_guard_isolation_race_and_round_trip(self):
        modes = {"invoice": ("goods", "variant", "tax", "line_tax", "bad_tax", "service"),
                 "purchase": ("goods", "linegoods", "tax", "line_tax", "bad_tax", "service")}
        ids = {(kind, mode): self.seed(self.company, self.party, mode, kind)
               for kind in modes for mode in modes[kind]}
        movement_invoice = self.seed(self.company, self.party, "service", "invoice")
        movement, product = uuid4(), uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Return evidence')"""),
                {"id": product, "company": self.company, "portal": str(product)})
            conn.execute(text("""insert into stock_movements
                (id,company_id,store_id,product_id,movement_type,quantity,reference_type,reference_id)
                values(:id,:company,:store,:product,'ADJUSTMENT_OUT',1,'invoice',:invoice)"""),
                {"id": movement, "company": self.company, "store": store, "product": product,
                 "invoice": movement_invoice})
            for kind in ("invoice", "purchase"):
                self.activate(kind, conn=conn)
        # 085 accepts direct runtime cancellation of both unsupported classifications.
        for kind in ("invoice", "purchase"):
            for mode in modes[kind][:-1]:
                with self.session() as db:
                    self.assertEqual(self.change(db, kind, ids[kind, mode], "CANCELLED"), ids[kind, mode])
                with self.session() as db:
                    self.change(db, kind, ids[kind, mode], "POSTED")
        self.revision("086_legacy_return_fence")
        try:
            for kind in ("invoice", "purchase"):
                for mode in modes[kind][:-1]:
                    with self.subTest(kind=kind, mode=mode):
                        with self.assertRaises(DBAPIError) as error:
                            with self.session() as db:
                                db.execute(text("""insert into gl_accounts(company_id,code,name,account_type)
                                    values(:company,:code,'Rollback marker','asset')"""),
                                    {"company": self.company, "code": uuid4().hex})
                                self.change(db, kind, ids[kind, mode], "CANCELLED")
                        self.assertIn("Legacy goods or taxable cancellation", str(error.exception))
                        with self.session(self.other) as db:
                            self.assertIsNone(self.change(db, kind, ids[kind, mode], "CANCELLED"))
                        with self.session() as db:
                            table = "invoices" if kind == "invoice" else "purchases"
                            self.assertEqual(db.execute(text(f"select status from {table} where id=:id"),
                                                        {"id": ids[kind, mode]}).scalar_one(), "POSTED")
                            self.assertEqual(db.execute(text("""select count(*) from gl_accounts
                                where company_id=:company and name='Rollback marker'"""),
                                {"company": self.company}).scalar_one(), 0)
                with self.session() as db:
                    self.assertEqual(self.change(db, kind, ids[kind, "service"], "CANCELLED"), ids[kind, "service"])
            with self.assertRaises(DBAPIError):
                with self.session() as db:
                    self.change(db, "invoice", movement_invoice, "CANCELLED")
            with self.assertRaises(DBAPIError) as identity_error:
                with self.session() as db:
                    db.execute(text("update invoices set id=:new where id=:id"),
                               {"new": uuid4(), "id": movement_invoice})
            self.assertIn("Legacy goods or taxable cancellation", str(identity_error.exception))
            for operation in ("delete from stock_movements where id=:id",
                              "update stock_movements set reference_type='other' where id=:id"):
                with self.assertRaises(DBAPIError) as error:
                    with self.session() as db:
                        db.execute(text(operation), {"id": movement})
                self.assertIn("stock evidence cannot be removed", str(error.exception))
            amendments = (
                ("update invoices set document_data='{\"lines\": []}' where id=:id", ids["invoice", "goods"]),
                ("update invoices set document_data='{\"lines\": []}' where id=:id", ids["invoice", "variant"]),
                ("update invoices set gst_total=0 where id=:id", ids["invoice", "tax"]),
                ("update invoices set document_data='{\"lines\": []}' where id=:id", ids["invoice", "line_tax"]),
                ("update purchases set receipt_type='SERVICE' where id=:id", ids["purchase", "goods"]),
                ("update purchases set line_items='[]' where id=:id", ids["purchase", "linegoods"]),
                ("update purchases set gst_total=0 where id=:id", ids["purchase", "tax"]),
                ("update purchases set line_items='[]' where id=:id", ids["purchase", "line_tax"]),
            )
            for statement, identity in amendments:
                with self.assertRaises(DBAPIError):
                    with self.session() as db:
                        db.execute(text(statement), {"id": identity})
            # A different tenant without an active policy keeps legacy behavior.
            other_owner = uuid4()
            with self.engine.begin() as conn:
                conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                    values(:company,'MAIN','Other','offline',true,true)"""), {"company": self.other})
                conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:id,:company,:email,'Other owner','test')"""),
                    {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
                conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                    values(:company,:id,'owner',true)"""), {"company": self.other, "id": other_owner})
            for kind in ("invoice", "purchase"):
                identity = self.seed(self.other, self.other_party, "goods", kind)
                with self.session(self.other, other_owner) as db:
                    self.assertEqual(self.change(db, kind, identity, "CANCELLED"), identity)
                from sqlalchemy.orm import Session
                identity = self.seed(self.other, self.other_party, "tax", kind)
                with Session(self.engine) as db:
                    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                    db.execute(text("set local role tenali_runtime"))
                    db.execute(text("""select set_config('app.tenant_id',:company,true),
                        set_config('app.actor_user_id',:actor,true)"""),
                        {"company": str(self.other), "actor": str(other_owner)})
                    self.assertEqual(self.change(db, kind, identity, "CANCELLED"), identity)
                    db.commit()
            original_tenant = dict(self.__dict__)
            try:
                self.check_activation_races()
                self.check_cancellation_first_races()
                self.check_sales_policy_period_lock()
            finally:
                self.__dict__.update(original_tenant)
            self.check_stale_snapshots()
        finally:
            self.revision("085_inventory_runtime_fence")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             "085_inventory_runtime_fence")
            self.assertEqual(conn.execute(text("""select count(*) from pg_trigger
                where tgname like 'legacy_return_%' and not tgisinternal""")).scalar_one(), 0)
        with self.session() as db:
            self.assertEqual(self.change(db, "invoice", ids["invoice", "goods"], "CANCELLED"),
                             ids["invoice", "goods"])
        self.revision("086_legacy_return_fence")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from pg_trigger
                where tgname like 'legacy_return_%' and not tgisinternal""")).scalar_one(), 7)
        with self.session() as db:
            self.change(db, "invoice", ids["invoice", "goods"], "POSTED")
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                self.change(db, "invoice", ids["invoice", "goods"], "CANCELLED")

    def check_activation_races(self):
        # Fresh tenants let activation remain uncommitted while a runtime update waits.
        for kind in ("invoice", "purchase"):
            support.BorrowingGLReviewPostgresTests.setUp(self)
            identity = self.seed(self.company, self.party, "tax", kind)
            pids = Queue()
            def cancel():
                with self.session() as db:
                    pids.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                    self.change(db, kind, identity, "CANCELLED")
            with ThreadPoolExecutor(max_workers=1) as pool:
                with self.engine.begin() as conn:
                    blocker = conn.execute(text("select pg_backend_pid()")).scalar_one()
                    self.activate(kind, conn=conn)
                    future = pool.submit(cancel)
                    pid = pids.get(timeout=5)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("Cancellation did not wait for policy activation")
                    table = "invoices" if kind == "invoice" else "purchases"
                    with self.engine.begin() as observer:
                        observer.execute(text(f"select id from {table} where id=:id for update nowait"),
                                         {"id": identity}).one()
                with self.assertRaises(DBAPIError) as error:
                    future.result(timeout=10)
                self.assertIn("Legacy goods or taxable cancellation", str(error.exception))

    def check_cancellation_first_races(self):
        for kind in ("invoice", "purchase"):
            support.BorrowingGLReviewPostgresTests.setUp(self)
            identity = self.seed(self.company, self.party, "tax", kind)
            pids = Queue()
            def activate():
                with self.engine.begin() as conn:
                    pids.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                    self.activate(kind, conn=conn)
            with ThreadPoolExecutor(max_workers=1) as pool:
                with self.session() as writer:
                    blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
                    self.assertEqual(self.change(writer, kind, identity, "CANCELLED"), identity)
                    future = pool.submit(activate)
                    pid = pids.get(timeout=5)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("Policy activation did not wait for cancellation")
                future.result(timeout=10)
            with self.session() as db:
                table = "invoices" if kind == "invoice" else "purchases"
                self.assertEqual(db.execute(text(f"select status from {table} where id=:id"),
                                            {"id": identity}).scalar_one(), "CANCELLED")

    def check_stale_snapshots(self):
        from sqlalchemy.orm import Session

        original_tenant = dict(self.__dict__)
        try:
            for kind in ("invoice", "purchase"):
                support.BorrowingGLReviewPostgresTests.setUp(self)
                identity = self.seed(self.company, self.party, "tax", kind)
                with Session(self.engine) as db:
                    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                    db.execute(text("set local role tenali_runtime"))
                    db.execute(text("""select set_config('app.tenant_id',:company,true),
                        set_config('app.actor_user_id',:actor,true)"""),
                        {"company": str(self.company), "actor": str(self.owner)})
                    db.execute(text("select id from companies where id=:id"), {"id": self.company}).one()
                    with self.engine.begin() as conn:
                        self.activate(kind, conn=conn)
                    with self.assertRaises(DBAPIError) as error:
                        self.change(db, kind, identity, "CANCELLED")
                    self.assertEqual(error.exception.orig.sqlstate, "40001")
                    db.rollback()
        finally:
            self.__dict__.update(original_tenant)

    def check_sales_policy_period_lock(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        ar, income = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','AR','asset'),(:income,:company,'REV','Revenue','income')"""),
                {"ar": ar, "income": income, "company": self.company})
        pids = Queue()
        def activate():
            with self.engine.begin() as conn:
                pids.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                conn.execute(text("""insert into sales_gl_policies
                    (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                    values(:company,:ar,:income,:owner,true,true,true)"""),
                    {"company": self.company, "ar": ar, "income": income, "owner": self.owner})
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.session() as writer:
                writer.execute(text("""select pg_advisory_xact_lock(
                    hashtextextended('gl-period:' || cast(:company as text),0))"""),
                    {"company": self.company})
                blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
                future = pool.submit(activate)
                pid = pids.get(timeout=5)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                       {"pid": pid}).scalar_one():
                            break
                    time.sleep(0.02)
                else:
                    self.fail("Sales policy activation did not wait for the period lock")
                with self.engine.begin() as observer:
                    observer.execute(text("select id from companies where id=:id for update nowait"),
                                     {"id": self.company}).one()
            future.result(timeout=10)
