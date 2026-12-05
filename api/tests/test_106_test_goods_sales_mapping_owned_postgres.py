"""Non-posting goods-sales mapping reviews on a disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import secrets
from threading import Barrier
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_102_inventory_transfer_valuation_owned_postgres as support
import test_goods_sale_inventory_blocker_owned_postgres as blocker


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class GoodsSalesMappingTests(unittest.TestCase):
    revision_target = "106_test_goods_sale_cogs"
    setUpClass = classmethod(support.InventoryTransferValuationOwnedPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.InventoryTransferValuationOwnedPostgresTests.tearDownClass.__func__)
    setUp = support.InventoryTransferValuationOwnedPostgresTests.setUp
    session = support.InventoryTransferValuationOwnedPostgresTests.session
    product = support.InventoryTransferValuationOwnedPostgresTests.product
    create_review = support.InventoryTransferValuationOwnedPostgresTests.create_review
    insert_session = support.InventoryTransferValuationOwnedPostgresTests.insert_session
    proof = support.InventoryTransferValuationOwnedPostgresTests.proof
    set_proof = support.InventoryTransferValuationOwnedPostgresTests.set_proof
    allowlist = support.InventoryTransferValuationOwnedPostgresTests.allowlist
    fence = support.InventoryTransferValuationOwnedPostgresTests.fence
    _opening_voucher = support.InventoryTransferValuationOwnedPostgresTests._opening_voucher

    def setUp(self):
        support.InventoryTransferValuationOwnedPostgresTests.setUp(self)
        self.ar, self.revenue, self.cogs, self.other_asset, self.foreign = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),
                      (:revenue,:company,'REV','Goods revenue','income'),
                      (:cogs,:company,'COGS','Cost of goods','expense'),
                      (:other,:company,'OTHER','Other asset','asset'),
                      (:foreign,:foreign_company,'FOREIGN','Foreign revenue','income')"""),
                {"ar": self.ar, "revenue": self.revenue, "cogs": self.cogs, "other": self.other_asset,
                 "foreign": self.foreign, "company": self.company, "foreign_company": self.other})

    def permit(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_goods_sales_review_allowlist(company_id,reason)
                values(:company,'Disposable owned test')"""), {"company": self.company})

    def insert_mapping(self, db, **changes):
        args = {"company": self.company, "reference": str(uuid4()), "ar": self.ar,
                "revenue": self.revenue, "cogs": self.cogs, "inventory": self.asset,
                "reviewer": self.owner, **changes}
        return db.execute(text("""insert into test_goods_sales_mapping_reviews
            (company_id,review_reference,receivable_account_id,revenue_account_id,cogs_account_id,
             inventory_account_id,reviewed_by,notes)
            values(:company,:reference,:ar,:revenue,:cogs,:inventory,:reviewer,'Reviewed mapping')
            returning id,state"""), args).one()

    def test_database_gates_tenant_types_immutable_and_nonposting(self):
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.insert_mapping(db)
            self.set_proof(db, self.proof(db, self.cookie))
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.insert_mapping(db)
        self.permit()
        with self.session() as db:
            self.set_proof(db, self.proof(db, self.cookie))
            for changes in ({"company": self.other}, {"reviewer": self.staff}, {"ar": self.cogs},
                            {"revenue": self.foreign}, {"cogs": self.revenue},
                            {"ar": self.asset}, {"inventory": self.other_asset}):
                with self.subTest(changes=changes), self.assertRaises(DBAPIError), db.begin_nested():
                    self.insert_mapping(db, **changes)
            review, state = self.insert_mapping(db)
            self.assertEqual(state, "review_only")
            for table, clause in (("gl_vouchers", "and source_type<>'test_inventory_transfer_opening'"),
                                  ("stock_movements", ""), ("invoices", ""),
                                  ("inventory_valuation_requests", "and operation<>'OPENING'")):
                self.assertEqual(db.execute(text(f"select count(*) from {table} where company_id=:company {clause}"),
                                            {"company": self.company}).scalar_one(), 0)
        with self.engine.begin() as conn:
            for sql in ("update test_goods_sales_mapping_reviews set notes='changed' where id=:id",
                        "delete from test_goods_sales_mapping_reviews where id=:id"):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(sql), {"id": review})
        other_owner, cookie = uuid4(), secrets.token_urlsafe(48)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Foreign owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": other_owner})
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:hash,:user,:company,clock_timestamp()+interval '1 hour')"""),
                {"hash": hashlib.sha256(cookie.encode()).hexdigest(), "user": other_owner, "company": self.other})
        with self.session(self.other) as db:
            db.execute(text("select set_config('app.actor_user_id',:actor,true)"), {"actor": str(other_owner)})
            self.set_proof(db, self.proof(db, cookie, company=self.other, actor=other_owner))
            self.assertTrue(db.execute(text("select public.borrowing_gl_review_authorized(:company,:actor)"),
                                       {"company": self.other, "actor": other_owner}).scalar_one())
            self.assertEqual(db.execute(text("select count(*) from test_goods_sales_mapping_reviews")).scalar_one(), 0)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from test_goods_sales_mapping_reviews")).scalar_one(), 1)

    def _api_context(self, db, protected=True):
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        db.execute(text("set local role tenali_runtime"))
        db.execute(text("""select set_config('app.tenant_id',:company,true),
            set_config('app.actor_user_id',:actor,true)"""),
            {"company": str(self.company), "actor": str(self.owner)})
        db.info.update(tenant_context=identity, reviewer_proof_required=protected, reviewer_cookie=self.cookie)
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        return request

    def _payload(self, **changes):
        from app.api.routes.test_goods_sales_mapping import GoodsSalesMappingInput

        return GoodsSalesMappingInput(**{"review_reference": "goods-review-1", "receivable_account_id": self.ar,
            "revenue_account_id": self.revenue, "cogs_account_id": self.cogs,
            "inventory_account_id": self.asset, "notes": "Reviewed goods accounts",
            "non_posting_review": True, **changes})

    def test_api_flags_proof_allowlist_replay_and_conflict(self):
        from app.api.routes.test_goods_sales_mapping import create_review, list_reviews

        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_GOODS_SALES_REVIEW_ENABLED": "false",
                 "TENALI_TEST_GOODS_SALES_REVIEW_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            request = self._api_context(db)
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(), request, db)
            self.assertEqual(error.exception.status_code, 404)
        flags["TENALI_TEST_GOODS_SALES_REVIEW_ENABLED"] = "true"
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            request = self._api_context(db, protected=False)
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(), request, db)
            self.assertEqual(error.exception.status_code, 503)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            request = self._api_context(db)
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(), request, db)
            self.assertEqual(error.exception.status_code, 422)
        self.permit()
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            created = create_review(self._payload(), self._api_context(db), db)
            self.assertFalse(created["replayed"])
            self.assertEqual(created["state"], "review_only")
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            replay = create_review(self._payload(review_reference="GOODS-REVIEW-1"), self._api_context(db), db)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["id"], created["id"])
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(notes="Different"), self._api_context(db), db)
            self.assertEqual(error.exception.status_code, 409)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            self.assertEqual([row["id"] for row in list_reviews(self._api_context(db), db)["items"]], [created["id"]])

    def test_concurrent_exact_api_retry_creates_one_review(self):
        from app.api.routes.test_goods_sales_mapping import create_review

        self.permit()
        barrier = Barrier(2, timeout=15)
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_GOODS_SALES_REVIEW_ENABLED": "true",
                 "TENALI_TEST_GOODS_SALES_REVIEW_COMPANY_IDS": str(self.company)}

        def create():
            with Session(self.scoped) as db:
                request = self._api_context(db)
                barrier.wait()
                return create_review(self._payload(), request, db)

        with patch.dict(os.environ, flags), ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(create), pool.submit(create)]
            first, second = [future.result(timeout=30) for future in results]
        self.assertEqual(first["id"], second["id"])
        self.assertEqual({first["replayed"], second["replayed"]}, {False, True})

    def test_api_rejects_non_admin_foreign_scope_and_revoked_session(self):
        from app.api.routes.test_goods_sales_mapping import create_review
        from pydantic import ValidationError

        self.permit()
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_GOODS_SALES_REVIEW_ENABLED": "true",
                 "TENALI_TEST_GOODS_SALES_REVIEW_COMPANY_IDS": str(self.company)}
        with self.assertRaises(ValidationError):
            self._payload(non_posting_review=False)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            request = self._api_context(db)
            request.state.tenant = {**request.state.tenant, "role": "staff"}
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(), request, db)
            self.assertEqual(error.exception.status_code, 403)
        with patch.dict(os.environ, {**flags, "TENALI_TEST_GOODS_SALES_REVIEW_COMPANY_IDS": str(self.other)}), Session(self.scoped) as db:
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(), self._api_context(db), db)
            self.assertEqual(error.exception.status_code, 403)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            request = self._api_context(db)
            db.info["tenant_context"] = {**db.info["tenant_context"], "company_id": str(self.other)}
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(), request, db)
            self.assertEqual(error.exception.status_code, 503)
        with self.engine.begin() as conn:
            conn.execute(text("update tenant_users set is_active=false where id=:id"), {"id": self.owner})
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            with self.assertRaises(HTTPException) as error:
                create_review(self._payload(), self._api_context(db), db)
            self.assertIn(error.exception.status_code, (401, 403))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from test_goods_sales_mapping_reviews
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)

    def test_inactive_accounts_and_repeatable_read_are_rejected(self):
        self.permit()
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=false where id=:id"), {"id": self.cogs})
        with self.session() as db:
            self.set_proof(db, self.proof(db, self.cookie))
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.insert_mapping(db)
        with Session(self.scoped) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            with self.assertRaises(DBAPIError), db.begin_nested():
                self.insert_mapping(db)
            db.rollback()


class GoodsSaleFenceAfterReview(blocker.GoodsSaleInventoryBlockerTests):
    revision_target = "106_test_goods_sale_cogs"

    def setUp(self):
        super().setUp()
        ar, revenue, cogs = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),
                      (:revenue,:company,'REV','Revenue','income'),
                      (:cogs,:company,'COGS','Cost of goods','expense')"""),
                {"company": self.company, "ar": ar, "revenue": revenue, "cogs": cogs})
            conn.execute(text("""insert into test_goods_sales_review_allowlist(company_id,reason)
                values(:company,'Disposable owned test')"""), {"company": self.company})
        with self.session() as db:
            self.set_proof(db, self.proof(db, self.cookie))
            db.execute(text("""insert into test_goods_sales_mapping_reviews
                (company_id,review_reference,receivable_account_id,revenue_account_id,cogs_account_id,
                 inventory_account_id,reviewed_by,notes)
                values(:company,'non-posting',:ar,:revenue,:cogs,:inventory,:reviewer,'Mapping only')"""),
                {"company": self.company, "ar": ar, "revenue": revenue, "cogs": cogs,
                 "inventory": self.asset, "reviewer": self.owner})
