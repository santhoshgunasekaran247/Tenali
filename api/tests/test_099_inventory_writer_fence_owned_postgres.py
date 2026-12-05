"""Quarantine tests on an owned disposable PostgreSQL cluster only."""
from concurrent.futures import ThreadPoolExecutor
import os
from queue import Queue
import secrets
import time
import unittest
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_inventory_review_freshness_owned_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryWriterFenceTests(unittest.TestCase):
    revision_target = "099_test_inventory_writer_fence"
    setUpClass = classmethod(support.InventoryReviewFreshnessTests.setUpClass.__func__)
    tearDownClass = classmethod(support.InventoryReviewFreshnessTests.tearDownClass.__func__)
    setUp = support.InventoryReviewFreshnessTests.setUp
    session = support.InventoryReviewFreshnessTests.session
    create_review = support.InventoryReviewFreshnessTests.create_review
    product = support.InventoryReviewFreshnessTests.product
    insert_session = support.InventoryReviewFreshnessTests.insert_session
    proof = support.InventoryReviewFreshnessTests.proof
    set_proof = support.InventoryReviewFreshnessTests.set_proof

    def allowlist(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_inventory_fence_allowlist(company_id,reason)
                values(:company,'Disposable quarantine test')"""), {"company": self.company})

    def fence(self, conn, review):
        conn.execute(text("""insert into test_inventory_writer_fences
            (company_id,review_id,inventory_account_id,reason)
            values(:company,:review,:account,'Disposable quarantine test')"""),
            {"company": self.company, "review": review, "account": self.asset})

    def new_review(self):
        with self.session() as db:
            return self.create_review(db)

    def wait_blocked(self, pid, blocker):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.engine.connect() as observer:
                if blocker in observer.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one():
                    return
            time.sleep(0.02)
        self.fail("Concurrent operation did not wait for tenant period lock")

    def test_default_off_and_stale_review_cannot_be_fenced(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger

        store, product = self.product()
        review = self.new_review()
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.fence(conn, review)
        with self.session() as db:
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.company, "store": store, "product": product})
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=db.execute(text("select current_date")).scalar_one(), description="Default off",
                source_type="test", source_id=str(uuid4()),
                lines=[LedgerLine(account_id=self.asset, debit="1"),
                       LedgerLine(account_id=self.liability, credit="1")]))
        self.allowlist()
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                self.fence(conn, review)
            self.assertIn("explicit matching opening", str(error.exception))
            self.assertEqual(conn.execute(text("select count(*) from test_inventory_writer_fences")).scalar_one(), 0)

    def test_runtime_stock_valuation_and_inventory_ledger_are_blocked(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger

        store, product = self.product()
        voucher = uuid4()
        with self.session() as db:
            db.execute(text("""insert into gl_vouchers
                (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                values(:id,:company,current_date,'Draft','test',:source,repeat('a',64))"""),
                {"id": voucher, "company": self.company, "source": str(voucher)})
            db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(:company,:voucher,1,:asset,1,0),(:company,:voucher,2,:liability,0,1)"""),
                {"company": self.company, "voucher": voucher, "asset": self.asset, "liability": self.liability})
            review = self.create_review(db)
        self.allowlist()
        with self.engine.begin() as conn:
            self.fence(conn, review)

        with self.session() as db:
            params = {"company": self.company, "store": store, "product": product,
                      "voucher": voucher, "account": self.asset}
            statements = (
                "insert into stock_balances(company_id,store_id,product_id,quantity) values(:company,:store,:product,1)",
                "delete from stock_balances where false",
                "update stock_movements set quantity=quantity where false",
                """insert into stock_movements(company_id,store_id,product_id,movement_type,quantity)
                    values(:company,:store,:product,'ADJUSTMENT_IN',1)""",
                """insert into inventory_valuation_requests
                    (id,company_id,source_type,source_id,source_line,operation,payload_hash,event_count)
                    values(gen_random_uuid(),:company,'test','one','one','OPENING',repeat('a',64),1)""",
                "insert into inventory_valuation_events select * from inventory_valuation_events where false",
                """insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(:company,:voucher,3,:account,1,0)""",
                "update gl_vouchers set posted=true where company_id=:company and id=:voucher",
                "update gl_accounts set is_active=false where company_id=:company and id=:account",
            )
            for statement in statements:
                with self.subTest(statement=statement), self.assertRaises(DBAPIError) as error, db.begin_nested():
                    db.execute(text(statement), params)
                self.assertIn("quarantin", str(error.exception).lower())
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into test_inventory_writer_fences
                    (company_id,review_id,inventory_account_id,reason)
                    values(:company,:voucher,:account,'forged')"""), params)
            other_account = uuid4()
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'OTHER','Other asset','asset')"""),
                {"id": other_account, "company": self.company})
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=db.execute(text("select current_date")).scalar_one(), description="Unrelated",
                source_type="test", source_id=str(uuid4()),
                lines=[LedgerLine(account_id=other_account, debit="1"),
                       LedgerLine(account_id=self.liability, credit="1")]))

    def test_quarantine_is_immutable_and_does_not_affect_other_tenant(self):
        store, product = self.product()
        review = self.new_review()
        self.allowlist()
        with self.engine.begin() as conn:
            self.fence(conn, review)
            for sql in ("delete from test_inventory_writer_fences where company_id=:company",
                        "update test_inventory_writer_fences set state='active' where company_id=:company"):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(sql), {"company": self.company})
            conn.execute(text("delete from test_inventory_fence_allowlist where company_id=:company"),
                         {"company": self.company})
            other_store, other_product = uuid4(), uuid4()
            conn.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default)
                values(:id,:company,'OTHER','Other','offline',true,true)"""),
                {"id": other_store, "company": self.other})
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Other tenant product')"""),
                {"id": other_product, "company": self.other, "portal": str(other_product)})
        with self.session(self.other) as db:
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.other, "store": other_store, "product": other_product})
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("select test_inventory_fenced_account(:tenant)"), {"tenant": self.company})
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                    values(:company,:store,:product,1)"""),
                    {"company": self.company, "store": store, "product": product})

    def test_fence_waits_for_stock_writer_and_rejects_stale_review(self):
        store, product = self.product()
        review = self.new_review()
        self.allowlist()
        ready = Queue()
        def create_fence():
            with self.engine.begin() as conn:
                ready.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                self.fence(conn, review)
        with self.session() as writer:
            writer.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.company, "store": store, "product": product})
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(create_fence)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                finally:
                    writer.commit()
                with self.assertRaises(DBAPIError) as error:
                    future.result(timeout=10)
                self.assertIn("explicit matching opening", str(error.exception))

    def test_stock_writer_waits_for_fence_then_is_rejected(self):
        store, product = self.product()
        review = self.new_review()
        self.allowlist()
        ready = Queue()
        def write_stock():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                    values(:company,:store,:product,1)"""),
                    {"company": self.company, "store": store, "product": product})
        with self.engine.begin() as conn:
            self.fence(conn, review)
            blocker = conn.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(write_stock)
                self.wait_blocked(ready.get(timeout=8), blocker)
                conn.commit()
                with self.assertRaises(DBAPIError) as error:
                    future.result(timeout=10)
                self.assertIn("quarantined", str(error.exception).lower())

    def test_fence_waits_for_posted_ledger_writer_and_rejects_stale_review(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger

        review = self.new_review()
        self.allowlist()
        ready = Queue()

        def create_fence():
            with self.engine.begin() as conn:
                ready.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                self.fence(conn, review)

        with self.session() as writer:
            general_ledger.post_voucher(writer, self.company, VoucherCreate(
                voucher_date=writer.execute(text("select current_date")).scalar_one(), description="Concurrent",
                source_type="test", source_id=str(uuid4()),
                lines=[LedgerLine(account_id=self.asset, debit="1"),
                       LedgerLine(account_id=self.liability, credit="1")]))
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(create_fence)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                finally:
                    writer.commit()
                with self.assertRaises(DBAPIError) as error:
                    future.result(timeout=10)
                self.assertIn("snapshot is stale", str(error.exception))

    def test_nonzero_reconciled_opening_can_be_quarantined(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger, inventory_valuation as math, inventory_valuation_store as valuation

        store, product = self.product()
        with self.session() as db:
            day = db.execute(text("select current_date")).scalar_one()
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,2)"""),
                {"company": self.company, "store": store, "product": product})
            valuation.post_opening(db, math.Pool(self.company, store, product),
                                   valuation.Source("test", str(product), "opening"), day, "2", "10")
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=day, description="Opening", source_type="test", source_id=str(uuid4()),
                lines=[LedgerLine(account_id=self.asset, debit="10"),
                       LedgerLine(account_id=self.liability, credit="10")]))
            review = self.create_review(db, "10")
        self.allowlist()
        with self.engine.begin() as conn:
            self.fence(conn, review)
        with self.session() as db:
            with self.assertRaises(DBAPIError) as error, db.begin_nested():
                db.execute(text("""update stock_balances set quantity=3
                    where company_id=:company and store_id=:store and product_id=:product"""),
                    {"company": self.company, "store": store, "product": product})
            self.assertIn("quarantined", str(error.exception).lower())

    def test_security_definer_cannot_bypass_quarantine_for_runtime_caller(self):
        store, product = self.product()
        voucher = uuid4()
        with self.session() as db:
            db.execute(text("""insert into gl_vouchers
                (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                values(:id,:company,current_date,'Draft','test',:source,repeat('a',64))"""),
                {"id": voucher, "company": self.company, "source": str(voucher)})
            review = self.create_review(db)
        self.allowlist()
        with self.engine.begin() as conn:
            self.fence(conn, review)
            conn.execute(text("""
                create function public.inventory_test_definer_write(c uuid,s uuid,p uuid,v uuid,a uuid,kind text)
                returns void language plpgsql security definer set search_path=pg_catalog,public as $$
                begin
                    if kind='stock' then
                        insert into public.stock_balances(company_id,store_id,product_id,quantity)
                            values(c,s,p,1);
                    else
                        insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                            values(c,v,1,a,1,0);
                    end if;
                end $$;
                revoke all on function public.inventory_test_definer_write(uuid,uuid,uuid,uuid,uuid,text) from public;
                grant execute on function public.inventory_test_definer_write(uuid,uuid,uuid,uuid,uuid,text)
                    to tenali_runtime;
            """))
        with self.session() as db:
            for kind in ("stock", "ledger"):
                with self.subTest(kind=kind), self.assertRaises(DBAPIError) as error, db.begin_nested():
                    db.execute(text("select public.inventory_test_definer_write(:c,:s,:p,:v,:a,:kind)"),
                               {"c": self.company, "s": store, "p": product, "v": voucher,
                                "a": self.asset, "kind": kind})
                self.assertIn("quarantin", str(error.exception).lower())
        with self.session(self.other) as db:
            for kind in ("stock", "ledger"):
                with self.subTest(kind=kind, tenant="other"), self.assertRaises(DBAPIError) as error, db.begin_nested():
                    db.execute(text("select public.inventory_test_definer_write(:c,:s,:p,:v,:a,:kind)"),
                               {"c": self.company, "s": store, "p": product, "v": voucher,
                                "a": self.asset, "kind": kind})
                self.assertIn("tenant context mismatch", str(error.exception).lower())

    def test_rolled_back_fence_does_not_quarantine(self):
        store, product = self.product()
        review = self.new_review()
        self.allowlist()
        with self.engine.connect() as conn:
            transaction = conn.begin()
            self.fence(conn, review)
            transaction.rollback()
        with self.session() as db:
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.company, "store": store, "product": product})

    def test_new_runtime_writer_locks_require_read_committed_even_when_default_off(self):
        from sqlalchemy.orm import Session

        for statement in (
            "update gl_accounts set is_active=is_active where false",
            "insert into inventory_valuation_requests select * from inventory_valuation_requests where false",
        ):
            with self.subTest(statement=statement):
                with Session(self.scoped) as db:
                    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                    db.execute(text("set local role tenali_runtime"))
                    db.execute(text("select set_config('app.tenant_id',:company,true)"),
                               {"company": str(self.company)})
                    with self.assertRaises(DBAPIError) as error:
                        db.execute(text(statement))
                    self.assertIn("READ COMMITTED", str(error.exception))
                    db.rollback()

    def test_native_runtime_login_cannot_bypass_quarantine_or_tenant_scope(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        store, product = self.product()
        voucher = uuid4()
        with self.session() as db:
            db.execute(text("""insert into gl_vouchers
                (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                values(:id,:company,current_date,'Draft','test',:source,repeat('a',64))"""),
                {"id": voucher, "company": self.company, "source": str(voucher)})
            review = self.create_review(db)
        self.allowlist()
        password = secrets.token_hex(24)
        with self.engine.begin() as conn:
            self.fence(conn, review)
            conn.execute(text("""
                create function public.inventory_native_login_test(c uuid,s uuid,p uuid,v uuid,a uuid,kind text)
                returns void language plpgsql security definer set search_path=pg_catalog,public as $$
                begin
                    if kind='stock' then
                        insert into public.stock_balances(company_id,store_id,product_id,quantity)
                            values(c,s,p,1);
                    else
                        insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                            values(c,v,1,a,1,0);
                    end if;
                end $$;
                revoke all on function public.inventory_native_login_test(uuid,uuid,uuid,uuid,uuid,text) from public;
                grant execute on function public.inventory_native_login_test(uuid,uuid,uuid,uuid,uuid,text)
                    to tenali_runtime;
            """))
            conn.execute(text(f"alter role tenali_runtime login password '{password}'"))
        login_engine = create_engine(self.engine.url.set(username="tenali_runtime", password=password),
                                     connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable"},
                                     hide_parameters=True)
        try:
            for kind, tenant, explicit_role in (
                ("direct", self.company, False),
                ("direct_ledger", self.company, False),
                ("stock", self.company, False),
                ("ledger", self.company, False),
                ("stock", self.other, False),
                ("ledger", self.other, False),
                ("stock", self.company, True),
            ):
                with self.subTest(kind=kind, tenant=str(tenant), explicit_role=explicit_role):
                    with Session(login_engine) as db:
                        if explicit_role:
                            db.execute(text("set local role tenali_runtime"))
                        db.execute(text("select set_config('app.tenant_id',:company,true)"),
                                   {"company": str(tenant)})
                        identities = db.execute(text(
                            "select session_user,current_user,current_setting('role')")).one()
                        self.assertEqual(tuple(identities), ("tenali_runtime", "tenali_runtime",
                                                            "tenali_runtime" if explicit_role else "none"))
                        with self.assertRaises(DBAPIError) as error, db.begin_nested():
                            if kind == "direct":
                                db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                                    values(:c,:s,:p,1)"""),
                                    {"c": self.company, "s": store, "p": product})
                            elif kind == "direct_ledger":
                                db.execute(text("""insert into gl_lines
                                    (company_id,voucher_id,line_no,account_id,debit,credit)
                                    values(:c,:v,1,:a,1,0)"""),
                                    {"c": self.company, "v": voucher, "a": self.asset})
                            else:
                                db.execute(text("select public.inventory_native_login_test(:c,:s,:p,:v,:a,:kind)"),
                                           {"c": self.company, "s": store, "p": product, "v": voucher,
                                            "a": self.asset, "kind": kind})
                        self.assertIn("quarantin" if tenant == self.company else "tenant context mismatch",
                                      str(error.exception).lower())
                        db.rollback()
            with Session(login_engine) as db:
                db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                db.execute(text("select set_config('app.tenant_id',:company,true)"),
                           {"company": str(self.company)})
                with self.assertRaises(DBAPIError) as error:
                    db.execute(text("update gl_accounts set is_active=is_active where false"))
                self.assertIn("READ COMMITTED", str(error.exception))
                db.rollback()
            with Session(login_engine) as db:
                db.execute(text("select set_config('app.tenant_id','',true)"))
                with self.assertRaises(DBAPIError) as error:
                    db.execute(text("update stock_balances set quantity=quantity where false"))
                self.assertIn("Tenant context required", str(error.exception))
                db.rollback()
        finally:
            login_engine.dispose()
            with self.engine.begin() as conn:
                conn.execute(text("alter role tenali_runtime nologin password null"))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("""select count(*) from gl_lines
                where company_id=:company and voucher_id=:voucher"""),
                {"company": self.company, "voucher": voucher}).scalar_one(), 0)

    def test_runtime_owned_definer_is_fenced_without_set_role(self):
        from sqlalchemy.orm import Session

        store, product = self.product()
        review = self.new_review()
        self.allowlist()
        with self.engine.begin() as conn:
            self.fence(conn, review)
            conn.execute(text("""
                create function public.inventory_runtime_owned_test(c uuid,s uuid,p uuid)
                returns void language plpgsql security definer set search_path=pg_catalog,public as $$
                begin
                    if current_user <> 'tenali_runtime' then raise exception 'Unexpected owner'; end if;
                    insert into public.stock_balances(company_id,store_id,product_id,quantity)
                        values(c,s,p,1);
                end $$;
                grant create on schema public to tenali_runtime;
                alter function public.inventory_runtime_owned_test(uuid,uuid,uuid) owner to tenali_runtime;
                revoke create on schema public from tenali_runtime;
                revoke all on function public.inventory_runtime_owned_test(uuid,uuid,uuid) from public;
            """))
            conn.execute(text(f"grant execute on function public.inventory_runtime_owned_test(uuid,uuid,uuid) to {self.role}"))
        try:
            with Session(self.scoped) as db:
                db.execute(text("select set_config('app.tenant_id',:company,true)"),
                           {"company": str(self.company)})
                self.assertEqual(tuple(db.execute(text(
                    "select session_user,current_user,current_setting('role')")).one()),
                    (self.role, self.role, "none"))
                with self.assertRaises(DBAPIError) as error, db.begin_nested():
                    db.execute(text("select public.inventory_runtime_owned_test(:c,:s,:p)"),
                               {"c": self.company, "s": store, "p": product})
                self.assertIn("quarantined", str(error.exception).lower())
        finally:
            with self.engine.begin() as conn:
                conn.execute(text("drop function public.inventory_runtime_owned_test(uuid,uuid,uuid)"))

