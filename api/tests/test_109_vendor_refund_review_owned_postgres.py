"""Vendor refund review prerequisites on an owned disposable PostgreSQL cluster."""
import os
import hashlib
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_098_purchase_gst_payments_owned_postgres as prior


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestVendorRefundReview(prior.TestPurchaseGstPayments):
    revision_target = "109_test_vendor_refund_review"

    def prepare_review(self):
        bank, bank_gl, purchase = self.prepare_payment()
        self.pay(purchase, bank, "40")
        self.refund_asset = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'VENDORREFUND','Vendor refund receivable','asset')"""),
                {"id": self.refund_asset, "company": self.company})
        return bank, bank_gl, purchase

    def allow_review(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_vendor_refund_review_allowlist(company_id,reason)
                values(:company,'Disposable review test')"""), {"company": self.company})

    def allow_posting(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_vendor_refund_allowlist(company_id,reason)
                values(:company,'Disposable refund test')"""), {"company": self.company})

    def cancel_vendor(self, conn, purchase, review, reason="Cancel test purchase", day=date(2026, 1, 3)):
        return conn.execute(text("""select * from public.test_vendor_cancel_with_refunds(
            :company,:actor,:purchase,:review,:day,:reason,'CREATE TEST VENDOR REFUND RECEIVABLES')"""),
            {"company": self.company, "actor": self.owner, "purchase": purchase, "review": review,
             "day": day, "reason": reason}).mappings().all()

    def receive_vendor(self, conn, receivable, bank, day=date(2026, 1, 4), reference="vendor-refund"):
        return conn.execute(text("""select * from public.test_vendor_record_refund_receipt(
            :company,:actor,:receivable,:bank,:day,'bank',:reference,'Actual receipt',
            'RECORD ACTUAL TEST VENDOR REFUND')"""),
            {"company": self.company, "actor": self.owner, "receivable": receivable,
             "bank": bank, "day": day, "reference": reference}).mappings().one()

    def create_vendor_review(self, conn, purchase, account=None, actor=None):
        return conn.execute(text("""insert into test_vendor_refund_receivable_reviews
            (company_id,purchase_id,receivable_account_id,reviewed_by,notes)
            values(:company,:purchase,:account,:actor,'Review only') returning id,state"""),
            {"company": self.company, "purchase": purchase, "account": account or self.refund_asset,
             "actor": actor or self.owner}).one()

    def test_review_is_gated_nonposting_immutable_and_tenant_scoped(self):
        _, bank_gl, purchase = self.prepare_review()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.create_vendor_review(conn, purchase)
        self.allow_review()
        with self.engine.connect() as conn:
            before = tuple(conn.execute(text("""select
                (select count(*) from gl_vouchers), (select count(*) from gl_lines),
                (select count(*) from account_transactions)""")).one())
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            for account in (self.liability, bank_gl, uuid4()):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.create_vendor_review(conn, purchase, account=account)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.create_vendor_review(conn, purchase, actor=self.staff)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.create_vendor_review(conn, uuid4())
            review, state = self.create_vendor_review(conn, purchase)
            self.assertEqual(state, "review_only")
        with self.engine.begin() as conn:
            for sql in ("update test_vendor_refund_receivable_reviews set notes='changed' where id=:id",
                        "delete from test_vendor_refund_receivable_reviews where id=:id"):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(sql), {"id": review})
            after = tuple(conn.execute(text("""select
                (select count(*) from gl_vouchers), (select count(*) from gl_lines),
                (select count(*) from account_transactions)""")).one())
        self.assertEqual(before, after)
        with self.connection() as conn:
            self.bind(conn, company=self.other)
            self.assertEqual(conn.execute(text("select count(*) from test_vendor_refund_receivable_reviews")).scalar_one(), 0)

    def test_review_route_requires_flag_protected_session_and_allowlist(self):
        from app.api.routes.test_vendor_refund_review import VendorRefundReviewInput, create_review, list_reviews

        _, _, purchase = self.prepare_review()
        cookie, _ = self.insert_session()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        payload = VendorRefundReviewInput(purchase_id=purchase,
            receivable_account_id=self.refund_asset, notes="Review only")

        def prepare(db, protected=True):
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.info.update(tenant_context=identity, reviewer_proof_required=protected, reviewer_cookie=cookie)

        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_VENDOR_REFUND_REVIEW_ENABLED": "false",
                 "TENALI_TEST_VENDOR_REFUND_REVIEW_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            with self.assertRaises(HTTPException) as error:
                create_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 404)
        flags["TENALI_TEST_VENDOR_REFUND_REVIEW_ENABLED"] = "true"
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db, protected=False)
            with self.assertRaises(HTTPException) as error:
                create_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 503)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            with self.assertRaises(HTTPException) as error:
                create_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 403)
        self.allow_review()
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            created = create_review(payload, request, db)
            self.assertEqual(created["state"], "review_only")
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            self.assertEqual([row["id"] for row in list_reviews(request, db)["items"]], [created["id"]])

    def test_paid_cancellation_posts_receivable_then_full_actual_receipt(self):
        bank, bank_gl, purchase = self.prepare_review()
        self.allow_review()
        self.allow_posting()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            review, _ = self.create_vendor_review(conn, purchase)
        with self.engine.connect() as conn:
            transactions_before = conn.execute(text("select count(*) from account_transactions where company_id=:company"),
                                               {"company": self.company}).scalar_one()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            rows = self.cancel_vendor(conn, purchase, review)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["amount"], Decimal("40"))
            self.assertFalse(rows[0]["replayed"])
            self.assertTrue(self.cancel_vendor(conn, purchase, review)[0]["replayed"])
            receivable = rows[0]["receivable_id"]
            lines = conn.execute(text("""select l.account_id,l.debit,l.credit from test_vendor_refund_receivables r
                join gl_lines l on l.company_id=r.company_id and l.voucher_id=r.voucher_id
                where r.company_id=:company and r.id=:id order by l.line_no"""),
                {"company": self.company, "id": receivable}).all()
            self.assertEqual(lines, [(self.refund_asset, Decimal("40"), 0), (self.liability, 0, Decimal("40"))])
            self.assertEqual(conn.execute(text("select count(*) from account_transactions")).scalar_one(), transactions_before)
            reversal = conn.execute(text("""select v.id,v.reversal_of from gl_vouchers v
                where v.company_id=:company and v.source_type='test_purchase_gst_cancellation'
                  and v.source_id=:purchase"""), {"company": self.company, "purchase": str(purchase)}).one()
            original_lines = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": reversal.reversal_of}).all()
            reversed_lines = conn.execute(text("""select account_id,credit,debit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": reversal.id}).all()
            self.assertEqual(original_lines, reversed_lines)
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            result = self.receive_vendor(conn, receivable, bank)
            self.assertFalse(result["replayed"])
            self.assertEqual(self.receive_vendor(conn, receivable, bank)["receipt_id"], result["receipt_id"])
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.receive_vendor(conn, receivable, bank, reference="changed")
            lines = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": result["voucher_id"]}).all()
            self.assertEqual(lines, [(bank_gl, Decimal("40"), 0), (self.refund_asset, 0, Decimal("40"))])
            transaction = conn.execute(text("""select to_account_id,from_account_id,amount,transaction_date,payment_mode,reference
                from account_transactions where company_id=:company and id=:transaction"""),
                {"company": self.company, "transaction": result["transaction_id"]}).one()
            self.assertEqual(tuple(transaction), (bank, None, Decimal("40"), date(2026, 1, 4), "bank", "vendor-refund"))

    def test_concurrent_retries_and_conflicting_receipts_are_serialized(self):
        bank, _, purchase = self.prepare_review()
        self.allow_review()
        self.allow_posting()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            review, _ = self.create_vendor_review(conn, purchase)
        barrier = Barrier(2, timeout=15)
        def cancel(_):
            with self.connection() as conn:
                self.bind(conn)
                self.set_proof(conn, self.proof(conn, cookie))
                barrier.wait()
                return self.cancel_vendor(conn, purchase, review)[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancellations = list(pool.map(cancel, range(2)))
        self.assertEqual({row["receivable_id"] for row in cancellations}, {cancellations[0]["receivable_id"]})
        self.assertEqual(sorted(row["replayed"] for row in cancellations), [False, True])
        receivable = cancellations[0]["receivable_id"]
        barrier = Barrier(2, timeout=15)
        def receive(reference):
            try:
                with self.connection() as conn:
                    self.bind(conn)
                    self.set_proof(conn, self.proof(conn, cookie))
                    barrier.wait()
                    return self.receive_vendor(conn, receivable, bank, reference=reference)["receipt_id"]
            except DBAPIError as error:
                self.assertEqual(getattr(error.orig, "sqlstate", None), "23505")
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(receive, ("one", "two")))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_only_unreversed_purchase_payments_become_pending_receivables(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService

        bank, _, purchase = self.prepare_review()
        self.pay(purchase, bank, "20")
        with self.engine.connect() as conn:
            original = conn.execute(text("""select l.transaction_id from test_purchase_gst_payment_links l
                join purchase_payments p on p.company_id=l.company_id and p.id=l.payment_id
                where p.company_id=:company and p.purchase_id=:purchase and p.amount=20"""),
                {"company": self.company, "purchase": purchase}).scalar_one()
        with prior.fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            AccountsService(db).reverse_transaction(str(original), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        self.allow_review()
        self.allow_posting()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            review, _ = self.create_vendor_review(conn, purchase)
            receivables = self.cancel_vendor(conn, purchase, review)
            self.assertEqual([row["amount"] for row in receivables], [Decimal("40")])

    def test_posting_gate_dates_periods_tenant_and_rollback(self):
        bank, _, purchase = self.prepare_review()
        self.allow_review()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            review, _ = self.create_vendor_review(conn, purchase)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.cancel_vendor(conn, purchase, review)
        self.allow_posting()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            for day in (date(2026, 1, 1), date(2026, 1, 3), date(9999, 1, 1)):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.cancel_vendor(conn, purchase, review, day=day)
        with self.engine.begin() as conn:
            conn.execute(text("delete from accounting_period_locks where company_id=:company"), {"company": self.company})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.cancel_vendor(conn, uuid4(), review)
            receivable = self.cancel_vendor(conn, purchase, review)[0]["receivable_id"]
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            for day in (date(2026, 1, 2), date(9999, 1, 1)):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.receive_vendor(conn, receivable, bank, day=day)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.receive_vendor(conn, uuid4(), bank)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from test_vendor_refund_receipts
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)

    def test_authenticated_other_tenant_cannot_use_foreign_evidence(self):
        bank, _, purchase = self.prepare_review()
        self.allow_review()
        self.allow_posting()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            review, _ = self.create_vendor_review(conn, purchase)
            receivable = self.cancel_vendor(conn, purchase, review)[0]["receivable_id"]
        owner, other_cookie = uuid4(), secrets.token_urlsafe(48)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": owner, "company": self.other, "email": f"{owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": owner})
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:hash,:user,:company,clock_timestamp()+interval '1 hour')"""),
                {"hash": hashlib.sha256(other_cookie.encode()).hexdigest(), "user": owner, "company": self.other})
            for name in ("service_gl_policy_test_allowlist", "test_purchase_gst_payment_allowlist",
                         "test_vendor_refund_review_allowlist", "test_vendor_refund_allowlist"):
                conn.execute(text(f"insert into {name}(company_id,reason) values(:company,'Disposable foreign test')"),
                             {"company": self.other})
            conn.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": self.other})
        with self.connection() as conn:
            self.bind(conn, company=self.other, actor=owner)
            self.set_proof(conn, self.proof(conn, other_cookie, company=self.other, actor=owner))
            self.assertTrue(conn.execute(text("select public.borrowing_gl_review_authorized(:company,:actor)"),
                                         {"company": self.other, "actor": owner}).scalar_one())
            for statement, params in (
                ("""select * from public.test_vendor_record_refund_receipt(
                    :company,:actor,:id,:bank,'2026-01-04','bank','ref','notes','RECORD ACTUAL TEST VENDOR REFUND')""",
                 {"company": self.other, "actor": owner, "id": receivable, "bank": bank}),
                ("""select * from public.test_vendor_cancel_with_refunds(
                    :company,:actor,:purchase,:review,'2026-01-03','reason','CREATE TEST VENDOR REFUND RECEIVABLES')""",
                 {"company": self.other, "actor": owner, "purchase": purchase, "review": review}),
            ):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(statement), params)

    def test_evidence_and_receipt_reversal_cannot_be_forged(self):
        bank, _, purchase = self.prepare_review()
        self.allow_review()
        self.allow_posting()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            review, _ = self.create_vendor_review(conn, purchase)
            receivable = self.cancel_vendor(conn, purchase, review)[0]["receivable_id"]
            receipt = self.receive_vendor(conn, receivable, bank)
        with self.connection() as conn:
            self.bind(conn)
            params = {"company": self.company, "receivable": receivable, "tx": receipt["transaction_id"],
                      "voucher": receipt["voucher_id"], "asset": self.refund_asset}
            statements = (
                "update test_vendor_refund_receivables set amount=1 where id=:receivable",
                "delete from test_vendor_refund_receipts where company_id=:company",
                """insert into account_transactions(company_id,store_id,to_account_id,amount,payment_mode,
                    transaction_date,source_type,source_id,reversal_of_transaction_id)
                    select company_id,store_id,from_account_id,amount,payment_mode,transaction_date,
                        'reversal',id,id from account_transactions where id=:tx""",
                """insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:company,'2026-01-05','forged','test_vendor_refund_receivable','fake','fake')""",
            )
            for statement in statements:
                with self.subTest(statement=statement), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(statement), params)

    def test_http_vendor_flow_is_opt_in_and_exact(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes.test_vendor_refund_review import router as review_router
        from app.api.routes.test_vendor_refunds import router as refunds_router
        from app.dependencies import get_db

        bank, _, purchase = self.prepare_review()
        self.allow_review()
        self.allow_posting()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        app = FastAPI()
        app.include_router(review_router, prefix="/general-ledger")
        app.include_router(refunds_router, prefix="/general-ledger")

        @app.middleware("http")
        async def tenant_context(request, call_next):
            request.state.tenant = identity
            return await call_next(request)

        def db_override():
            with Session(self.scoped) as db:
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(self.company), "actor": str(self.owner)})
                db.info.update(tenant_context=identity, reviewer_proof_required=True, reviewer_cookie=self.cookie)
                yield db
        app.dependency_overrides[get_db] = db_override
        flags = {"TENALI_TEST_VENDOR_REFUND_REVIEW_ENABLED": "true",
                 "TENALI_TEST_VENDOR_REFUND_REVIEW_COMPANY_IDS": str(self.company),
                 "TENALI_TEST_VENDOR_REFUNDS_ENABLED": "false",
                 "TENALI_TEST_VENDOR_REFUND_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), TestClient(app) as client:
            response = client.post("/general-ledger/test-vendor-refund-receivable-reviews", json={
                "purchase_id": str(purchase), "receivable_account_id": str(self.refund_asset), "notes": "Review only"})
            self.assertEqual(response.status_code, 201, response.text)
            review = response.json()["id"]
            url = f"/general-ledger/test-vendor-refund-purchases/{purchase}/cancel"
            body = {"review_id": review, "cancellation_date": "2026-01-03",
                    "reason": "Vendor cancellation", "confirmation": "CREATE TEST VENDOR REFUND RECEIVABLES"}
            self.assertEqual(client.post(url, json=body).status_code, 404)
            os.environ["TENALI_TEST_VENDOR_REFUNDS_ENABLED"] = "true"
            self.assertEqual(client.post(url, json={**body, "extra": 1}).status_code, 422)
            response = client.post(url, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["receivables"][0]["amount"], "40.00")
            receivable = response.json()["receivables"][0]["receivable_id"]
            listed = client.get("/general-ledger/test-vendor-refund-receivables")
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual((listed.json()["items"][0]["amount"], listed.json()["items"][0]["receipt_id"]), ("40.00", None))
            receipt_url = f"/general-ledger/test-vendor-refund-receivables/{receivable}/receive"
            receipt = {"account_id": str(bank), "received_on": "2026-01-04", "payment_mode": "bank",
                       "reference": "bank-ref", "notes": "Actual receipt", "confirmation": "RECORD ACTUAL TEST VENDOR REFUND"}
            self.assertEqual(client.post(receipt_url, json={**receipt, "amount": "10.00"}).status_code, 422)
            response = client.post(receipt_url, json=receipt)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()["replayed"])
            replay = client.post(receipt_url, json=receipt)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(client.post(receipt_url, json={**receipt, "reference": "different"}).status_code, 409)
