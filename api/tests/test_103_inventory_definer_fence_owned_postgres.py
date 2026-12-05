"""Restricted nested security-definer stock writes on an owned PostgreSQL cluster."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_099_inventory_writer_fence_owned_postgres as support
import test_102_inventory_transfer_valuation_owned_postgres as transfer_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryNestedDefinerFenceTests(unittest.TestCase):
    revision_target = "103_inventory_definer_fence"
    setUpClass = classmethod(support.InventoryWriterFenceTests.setUpClass.__func__)
    tearDownClass = classmethod(support.InventoryWriterFenceTests.tearDownClass.__func__)
    setUp = support.InventoryWriterFenceTests.setUp
    session = support.InventoryWriterFenceTests.session
    product = support.InventoryWriterFenceTests.product
    create_review = support.InventoryWriterFenceTests.create_review
    insert_session = support.InventoryWriterFenceTests.insert_session
    proof = support.InventoryWriterFenceTests.proof
    set_proof = support.InventoryWriterFenceTests.set_proof
    allowlist = support.InventoryWriterFenceTests.allowlist
    fence = support.InventoryWriterFenceTests.fence

    def test_scoped_login_nested_definers_cannot_write_fenced_stock_or_inventory_ledger(self):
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
        self.install_probe_functions()
        with Session(self.scoped) as db:
            db.execute(text("select set_config('app.tenant_id',:company,true)"),
                       {"company": str(self.company)})
            self.assertEqual(db.execute(text("select current_setting('role')")).scalar_one(), "none")
            for kind in ("stock", "ledger"):
                with self.subTest(kind=kind), self.assertRaises(DBAPIError), db.begin_nested():
                    db.execute(text("select public.inventory_nested_runtime_probe(:c,:s,:p,:v,:a,:kind)"),
                               {"c": self.company, "s": store, "p": product,
                                "v": voucher, "a": self.asset, "kind": kind})
            db.rollback()

    def test_unfenced_nested_write_works_only_with_matching_tenant(self):
        store, product = self.product()
        self.install_probe_functions()
        params = {"c": self.company, "s": store, "p": product,
                  "v": uuid4(), "a": self.asset, "kind": "stock"}
        with Session(self.scoped) as db:
            db.execute(text("select set_config('app.tenant_id',:company,true)"),
                       {"company": str(uuid4())})
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("select public.inventory_nested_runtime_probe(:c,:s,:p,:v,:a,:kind)"), params)
            db.execute(text("select set_config('app.tenant_id',:company,true)"),
                       {"company": str(self.company)})
            db.execute(text("select public.inventory_nested_runtime_probe(:c,:s,:p,:v,:a,:kind)"), params)
            db.commit()
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select quantity from stock_balances
                where company_id=:c and store_id=:s and product_id=:p"""), params).scalar_one(), 1)

    def test_nested_definer_cannot_commit_unlinked_transfer_document(self):
        store, product = self.product()
        destination = uuid4()
        with self.session() as db:
            review = self.create_review(db)
        self.allowlist()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores
                (id,company_id,code,name,kind,holds_stock,is_default)
                values(:id,:company,'DEST','Destination','warehouse',true,false)"""),
                {"id": destination, "company": self.company})
            self.fence(conn, review)
        self.install_probe_functions()
        with Session(self.scoped) as db:
            db.execute(text("select set_config('app.tenant_id',:company,true)"),
                       {"company": str(self.company)})
            with self.assertRaises(DBAPIError) as error, db.begin_nested():
                db.execute(text("select public.inventory_nested_runtime_probe(:c,:s,:p,:v,:a,:kind)"),
                           {"c": self.company, "s": store, "p": product,
                            "v": uuid4(), "a": destination, "kind": "transfer"})
                db.execute(text("set constraints test_inventory_transfer_document_guard immediate"))
            self.assertIn("valuation authorization", str(error.exception))
            db.rollback()

    def install_probe_functions(self):
        with self.engine.begin() as conn:
            conn.execute(text("""
                create function public.inventory_nested_owner_probe(c uuid,s uuid,p uuid,v uuid,a uuid,kind text)
                returns void language plpgsql security definer set search_path=pg_catalog,public as $$
                begin
                    if kind='stock' then
                        insert into public.stock_balances(company_id,store_id,product_id,quantity)
                            values(c,s,p,1);
                    elsif kind='transfer' then
                        insert into public.stock_transfers(company_id,from_store_id,to_store_id,notes,lines)
                            values(c,s,a,'Unlinked',jsonb_build_array(
                                jsonb_build_object('product_id',p,'quantity',1)));
                    elsif kind='transfer_update' then
                        update public.stock_transfers set notes='Tampered' where company_id=c and id=v;
                    else
                        insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                            values(c,v,1,a,1,0);
                    end if;
                end $$;
                revoke all on function public.inventory_nested_owner_probe(uuid,uuid,uuid,uuid,uuid,text) from public;
                grant execute on function public.inventory_nested_owner_probe(uuid,uuid,uuid,uuid,uuid,text)
                    to tenali_runtime;
                create function public.inventory_nested_runtime_probe(c uuid,s uuid,p uuid,v uuid,a uuid,kind text)
                returns void language plpgsql security definer set search_path=pg_catalog,public as $$
                begin
                    perform public.inventory_nested_owner_probe(c,s,p,v,a,kind);
                end $$;
                grant create on schema public to tenali_runtime;
                alter function public.inventory_nested_runtime_probe(uuid,uuid,uuid,uuid,uuid,text)
                    owner to tenali_runtime;
                revoke create on schema public from tenali_runtime;
                revoke all on function public.inventory_nested_runtime_probe(uuid,uuid,uuid,uuid,uuid,text) from public;
            """))
            conn.execute(text(f"""grant execute on function
                public.inventory_nested_runtime_probe(uuid,uuid,uuid,uuid,uuid,text) to {self.role}"""))
        self.addCleanup(self.drop_probe_functions)

    def drop_probe_functions(self):
        with self.engine.begin() as conn:
            conn.execute(text("""drop function if exists
                public.inventory_nested_runtime_probe(uuid,uuid,uuid,uuid,uuid,text)"""))
            conn.execute(text("""drop function if exists
                public.inventory_nested_owner_probe(uuid,uuid,uuid,uuid,uuid,text)"""))


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryTransferAtHardenedHeadTests(
    transfer_support.InventoryTransferValuationOwnedPostgresTests
):
    revision_target = "103_inventory_definer_fence"
    drop_probe_functions = InventoryNestedDefinerFenceTests.drop_probe_functions

    def test_nested_definer_cannot_modify_valued_transfer_document(self):
        from app.services.inventory_valuation_transfer import transfer_for_company

        with self.session() as db:
            transfer = transfer_for_company(self._service(db), self._payload())
        with self.engine.connect() as conn:
            actor = conn.execute(text("""select created_by_user_id from stock_transfers
                where company_id=:company and id=:transfer"""),
                {"company": self.company, "transfer": transfer["id"]}).scalar_one()
        InventoryNestedDefinerFenceTests.install_probe_functions(self)
        with Session(self.scoped) as db:
            db.execute(text("select set_config('app.tenant_id',:company,true)"),
                       {"company": str(self.company)})
            db.execute(text("select set_config('app.actor_user_id',:actor,true)"),
                       {"actor": str(actor)})
            with self.assertRaises(DBAPIError) as error, db.begin_nested():
                db.execute(text("select public.inventory_nested_runtime_probe(:c,:s,:p,:v,:a,:kind)"),
                           {"c": self.company, "s": self.source_store, "p": self.product_id,
                            "v": transfer["id"], "a": self.target_store, "kind": "transfer_update"})
            self.assertIn("documents are immutable", str(error.exception))
            db.rollback()

    def test_transfer_retry_replays_without_duplicate_stock_or_value(self):
        from app.services.inventory_valuation_transfer import transfer_for_company

        with self.session() as db:
            original = transfer_for_company(self._service(db), self._payload())
        with self.session() as db:
            retry = transfer_for_company(self._service(db), self._payload())
        self.assertEqual(str(original["id"]), str(retry["id"]))
        self.assertEqual((self._stock(self.source_store), self._stock(self.target_store)),
                         (Decimal("2"), Decimal("1")))
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("2"), Decimal("6.67")))
            self.assertEqual(self._value(db, self.target_store), (Decimal("1"), Decimal("3.33")))

    def test_concurrent_transfers_serialize_stock_and_value(self):
        from app.services.inventory_valuation_transfer import transfer_for_company

        barrier = Barrier(2, timeout=15)

        def transfer(key):
            with self.session() as db:
                barrier.wait()
                return transfer_for_company(self._service(db), self._payload(key=key))

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(transfer, "concurrent-1")
            second = pool.submit(transfer, "concurrent-2")
            results = (first.result(timeout=30), second.result(timeout=30))
        self.assertNotEqual(str(results[0]["id"]), str(results[1]["id"]))
        self.assertEqual((self._stock(self.source_store), self._stock(self.target_store)),
                         (Decimal("1"), Decimal("2")))
        with self.session() as db:
            source = self._value(db, self.source_store)
            target = self._value(db, self.target_store)
            self.assertEqual((source[0], target[0]), (Decimal("1"), Decimal("2")))
            self.assertEqual(source[1] + target[1], Decimal("10"))


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryFenceAtHardenedHeadTests(support.InventoryWriterFenceTests):
    revision_target = "103_inventory_definer_fence"
