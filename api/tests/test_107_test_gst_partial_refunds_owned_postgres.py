"""Partial test GST refunds on an owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import os
import secrets
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_105_test_gst_refunds_owned_postgres as prior


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestPartialRefunds(prior.TestGstRefunds):
    revision_target = "107_test_gst_partial_refunds"

    def test_summary_covers_obligations_beyond_the_list_limit(self):
        from app.api.routes.test_gst_refunds import list_obligations, refund_liability_summary

        self.prepare_refunds()
        for index in range(101):
            self.collect("0.01", f"summary-collection-{index}")
        with self.connection() as conn:
            self.authorize(conn)
            self.cancel(conn)
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        flags = {"TENALI_TEST_GST_REFUNDS_ENABLED": "true",
                 "TENALI_TEST_GST_REFUND_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.info.update(tenant_context=identity, reviewer_proof_required=True, reviewer_cookie=self.cookie)
            listing = list_obligations(request, db)
            summary = refund_liability_summary(date(2026, 1, 3), request, db)
        self.assertEqual(len(listing["items"]), 100)
        self.assertEqual((summary["obligation_count"], summary["pending_count"],
                          summary["obligations"], summary["paid"], summary["outstanding"]),
                         (103, 103, "51.01", "0.00", "51.01"))

    def prepare_partial(self):
        self.prepare_refunds()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_gst_partial_refund_allowlist(company_id,reason)
                values(:company,'Disposable test')"""), {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn)
            self.obligation = self.cancel(conn)[0]

    def partial(self, conn, amount="10.00", key=None, day=date(2026, 1, 4), reference="part-1", obligation=None):
        return conn.execute(text("""select * from public.test_gst_record_partial_refund(
            :company,:actor,:obligation,:key,cast(:amount as numeric),:account,:day,'bank',:reference,'Paid test part',
            'RECORD ACTUAL TEST PARTIAL REFUND')"""),
            {"company": self.company, "actor": self.owner, "obligation": obligation or self.obligation["obligation_id"],
             "key": key or uuid4(), "amount": amount, "account": self.bank, "day": day,
             "reference": reference}).mappings().one()

    def test_partial_exact_posting_replay_conflict_and_final_balance(self):
        self.prepare_partial()
        key = uuid4()
        with self.connection() as conn:
            self.authorize(conn)
            payout = self.partial(conn, "10.00", key)
            self.assertFalse(payout["replayed"])
            self.assertEqual(self.partial(conn, "10.00", key)["payout_id"], payout["payout_id"])
            another = conn.execute(text("""select id from test_gst_refund_obligations
                where company_id=:company and id<>:id limit 1"""),
                {"company": self.company, "id": self.obligation["obligation_id"]}).scalar_one()
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                self.partial(conn, "10.00", key, obligation=another)
            self.assertEqual(getattr(error.exception.orig, "sqlstate", None), "23505")
            for value in ("10.01", "0.001", "0", "NaN"):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.partial(conn, value, key)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.settle(conn, self.obligation["obligation_id"])
            lines = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": payout["voucher_id"]}).all()
            self.assertEqual(lines, [(self.refund_ledger, Decimal("10"), 0),
                                     (self.cash_ledger, 0, Decimal("10"))])
            self.assertEqual(conn.execute(text("""select amount,transaction_date from account_transactions
                where company_id=:company and id=:transaction"""),
                {"company": self.company, "transaction": payout["transaction_id"]}).one(),
                (Decimal("10"), date(2026, 1, 4)))
            remaining = self.obligation["amount"] - Decimal("10")
            self.partial(conn, str(remaining), uuid4(), reference="part-2")
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.partial(conn, "0.01", uuid4())
            total = conn.execute(text("""select sum(amount),count(*) from test_gst_partial_refund_payouts
                where company_id=:company and obligation_id=:obligation"""),
                {"company": self.company, "obligation": self.obligation["obligation_id"]}).one()
            self.assertEqual(tuple(total), (self.obligation["amount"], 2))

    def test_distinct_concurrent_partial_payouts_cannot_overpay(self):
        self.prepare_partial()
        barrier = Barrier(2, timeout=15)
        amount = str(self.obligation["amount"] - Decimal("1.00"))
        def worker(_):
            try:
                with self.connection() as conn:
                    self.authorize(conn)
                    barrier.wait()
                    return self.partial(conn, amount)["payout_id"]
            except DBAPIError as error:
                return getattr(error.orig, "sqlstate", None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(worker, range(2)))
        self.assertEqual(sum(value == "23514" for value in outcomes), 1)
        with self.connection() as conn:
            self.authorize(conn)
            count, paid = conn.execute(text("""select count(*),sum(amount)
                from test_gst_partial_refund_payouts where company_id=:company and obligation_id=:id"""),
                {"company": self.company, "id": self.obligation["obligation_id"]}).one()
            self.assertEqual((count, paid), (1, Decimal(amount)))

    def test_same_key_concurrent_retry_creates_one_payout(self):
        self.prepare_partial()
        barrier, key = Barrier(2, timeout=15), uuid4()
        def worker(_):
            with self.connection() as conn:
                self.authorize(conn)
                barrier.wait()
                return self.partial(conn, "2.00", key)
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(worker, range(2)))
        self.assertEqual(rows[0]["payout_id"], rows[1]["payout_id"])
        self.assertEqual({row["replayed"] for row in rows}, {False, True})

    def test_partial_and_whole_payouts_cannot_race_to_overpay(self):
        self.prepare_partial()
        barrier = Barrier(2, timeout=15)
        def worker(kind):
            try:
                with self.connection() as conn:
                    self.authorize(conn)
                    barrier.wait()
                    result = self.partial(conn, "1.00") if kind == "partial" else self.settle(
                        conn, self.obligation["obligation_id"])
                    return result["payout_id"]
            except DBAPIError as error:
                return getattr(error.orig, "sqlstate", None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, ("partial", "full")))
        self.assertEqual(sum(value == "23514" for value in results), 1)
        with self.connection() as conn:
            self.authorize(conn)
            count = conn.execute(text("""select
                (select count(*) from test_gst_partial_refund_payouts where company_id=:company and obligation_id=:id)
                + (select count(*) from test_gst_refund_payouts where company_id=:company and obligation_id=:id)"""),
                {"company": self.company, "id": self.obligation["obligation_id"]}).scalar_one()
            self.assertEqual(count, 1)

    def test_date_lock_proof_allowlist_and_rollback(self):
        self.prepare_partial()
        with self.connection() as conn:
            self.bind(conn, actor=self.staff)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.partial(conn)
        with self.connection() as conn:
            self.authorize(conn)
            for day in (date(2026, 1, 2), date.today() + timedelta(days=1)):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.partial(conn, day=day)
            savepoint = conn.begin_nested()
            self.partial(conn)
            savepoint.rollback()
            self.assertEqual(conn.execute(text("select count(*) from test_gst_partial_refund_payouts")).scalar_one(), 0)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-04','2026-01-04')"""), {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.partial(conn)
        with self.engine.begin() as conn:
            conn.execute(text("delete from test_gst_partial_refund_allowlist where company_id=:company"),
                         {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.partial(conn, day=date(2026, 1, 5))

    def test_full_retry_and_partial_after_full_are_compatible(self):
        self.prepare_partial()
        with self.connection() as conn:
            self.authorize(conn)
            payout = self.settle(conn, self.obligation["obligation_id"])
            self.assertEqual(self.settle(conn, self.obligation["obligation_id"])["payout_id"], payout["payout_id"])
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.partial(conn, "1.00")

    def test_partial_evidence_is_tenant_scoped_immutable_and_nonreversible(self):
        self.prepare_partial()
        with self.connection() as conn:
            self.authorize(conn)
            payout = self.partial(conn)
        with self.connection() as conn:
            self.bind(conn, company=self.other)
            self.assertEqual(conn.execute(text("select count(*) from test_gst_partial_refund_payouts")).scalar_one(), 0)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.partial(conn)
        with self.connection() as conn:
            self.authorize(conn)
            for sql in ("update test_gst_partial_refund_payouts set amount=1 where id=:id",
                        "delete from test_gst_partial_refund_payouts where id=:id"):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(sql), {"id": payout["payout_id"]})
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                conn.execute(text("""insert into account_transactions(company_id,amount,transaction_date,source_type,
                    source_id,reversal_of_transaction_id,to_account_id)
                    values(:company,10,'2026-01-05','reversal',:tx,:tx,:account)"""),
                    {"company": self.company, "tx": payout["transaction_id"], "account": self.bank})
            self.assertIn("partial refund payouts cannot be reversed", str(error.exception))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("""insert into gl_vouchers(company_id,voucher_date,description,source_type,
                    source_id,payload_hash,reversal_of) values(:company,'2026-01-05','Reverse','manual',:source,:hash,:voucher)"""),
                    {"company": self.company, "source": str(uuid4()), "hash": "a" * 64, "voucher": payout["voucher_id"]})
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                AccountsService(db).reverse_transaction(str(payout["transaction_id"]), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 5)), commit=False)
            self.assertEqual(error.exception.status_code, 422)

    def test_authenticated_other_tenant_cannot_post_partial_to_foreign_obligation(self):
        self.prepare_partial()
        owner, cookie = uuid4(), secrets.token_urlsafe(48)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": owner, "company": self.other, "email": f"{owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": owner})
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:hash,:user,:company,clock_timestamp()+interval '1 hour')"""),
                {"hash": hashlib.sha256(cookie.encode()).hexdigest(), "user": owner, "company": self.other})
            for name in ("service_gl_policy_test_allowlist", "test_gst_collection_allowlist",
                         "test_gst_refund_review_allowlist", "test_gst_refund_allowlist",
                         "test_gst_partial_refund_allowlist"):
                conn.execute(text(f"insert into {name}(company_id,reason) values(:company,'Disposable foreign test')"),
                             {"company": self.other})
            conn.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": self.other})
        with self.connection() as conn:
            self.bind(conn, company=self.other, actor=owner)
            self.set_proof(conn, self.proof(conn, cookie, company=self.other, actor=owner))
            self.assertTrue(conn.execute(text("select public.test_gst_refund_authorized(:company,:actor)"),
                                         {"company": self.other, "actor": owner}).scalar_one())
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("""select * from public.test_gst_record_partial_refund(
                    :company,:actor,:obligation,:key,1,:account,'2026-01-04','bank','ref','notes',
                    'RECORD ACTUAL TEST PARTIAL REFUND')"""),
                    {"company": self.other, "actor": owner, "obligation": self.obligation["obligation_id"],
                     "key": uuid4(), "account": self.bank})
        with self.connection() as conn:
            self.authorize(conn)
            self.assertEqual(conn.execute(text("select count(*) from test_gst_partial_refund_payouts")).scalar_one(), 0)

    def test_prior_partial_does_not_block_another_invoice_using_same_review(self):
        self.prepare_partial()
        with self.connection() as conn:
            self.authorize(conn)
            self.partial(conn)
            mapping = conn.execute(text("""select sales_mapping_id from test_gst_refund_liability_reviews
                where company_id=:company and id=:review"""),
                {"company": self.company, "review": self.review}).scalar_one()
            invoice = self.insert_invoice(conn)
            conn.execute(text("""update invoices set store_id=(
                select id from stores where company_id=:company and is_default) where id=:invoice"""),
                {"company": self.company, "invoice": invoice})
            self.post(conn, invoice, mapping)
            receivable = conn.execute(text("select id from receivables where invoice_id=:invoice"),
                                      {"invoice": invoice}).scalar_one()
        self.invoice, self.receivable = invoice, receivable
        self.collect("3", "next-invoice-collection")
        with self.connection() as conn:
            self.authorize(conn)
            result = self.cancel(conn)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["amount"], Decimal("3"))

    def test_partial_http_flags_exact_amount_and_history(self):
        from app.api.routes.test_gst_refunds import router
        from app.dependencies import get_db
        self.prepare_partial()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        app = FastAPI()
        app.include_router(router, prefix="/general-ledger")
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
        url = f"/general-ledger/test-gst-refund-obligations/{self.obligation['obligation_id']}/partial-payouts"
        body = {"request_id": str(uuid4()), "amount": "10.00", "account_id": str(self.bank),
                "paid_on": "2026-01-04", "payment_mode": "bank", "reference": "http-ref",
                "notes": "Paid test part", "confirmation": "RECORD ACTUAL TEST PARTIAL REFUND"}
        flags = {"TENALI_TEST_GST_REFUNDS_ENABLED": "true", "TENALI_TEST_GST_REFUND_COMPANY_IDS": str(self.company),
                 "TENALI_TEST_GST_PARTIAL_REFUNDS_ENABLED": "false",
                 "TENALI_TEST_GST_PARTIAL_REFUND_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), TestClient(app) as client:
            self.assertEqual(client.post(url, json=body).status_code, 404)
        flags["TENALI_TEST_GST_PARTIAL_REFUNDS_ENABLED"] = "true"
        with patch.dict(os.environ, flags), TestClient(app) as client:
            for invalid in (10.0, "0.001", "1e2", "100.000", "-1.00"):
                self.assertEqual(client.post(url, json={**body, "amount": invalid}).status_code, 422)
            result = client.post(url, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["amount"], "10.00")
            self.assertTrue(client.post(url, json=body).json()["replayed"])
            self.assertEqual(client.post(url, json={**body, "amount": "10.01"}).status_code, 409)
            history = client.get(url)
            self.assertEqual(history.status_code, 200, history.text)
            self.assertEqual(history.json()["items"][0]["amount"], "10.00")
            listing = client.get("/general-ledger/test-gst-refund-obligations").json()["items"]
            row = next(item for item in listing if item["id"] == str(self.obligation["obligation_id"]))
            self.assertEqual((row["partial_paid"], row["partial_count"], row["outstanding"]),
                             ("10.00", 1, f"{self.obligation['amount'] - Decimal('10'):.2f}"))
            summary_url = "/general-ledger/test-gst-refund-liability-summary"
            before = client.get(summary_url, params={"as_of": "2026-01-03"})
            after = client.get(summary_url, params={"as_of": "2026-01-04"})
            self.assertEqual(before.status_code, 200, before.text)
            self.assertEqual(after.status_code, 200, after.text)
            self.assertEqual((before.json()["paid"], before.json()["outstanding"]), ("0.00", "50.00"))
            self.assertEqual((after.json()["obligation_count"], after.json()["pending_count"],
                              after.json()["paid"], after.json()["outstanding"]), (2, 2, "10.00", "40.00"))
            with self.engine.begin() as conn:
                conn.execute(text("""alter table test_gst_partial_refund_payouts
                    disable trigger test_gst_partial_refund_immutable"""))
                conn.execute(text("""update test_gst_partial_refund_payouts set paid_on='2026-01-02'
                    where company_id=:company and request_id=:request"""),
                    {"company": self.company, "request": body["request_id"]})
                conn.execute(text("""alter table test_gst_partial_refund_payouts
                    enable trigger test_gst_partial_refund_immutable"""))
            self.assertEqual(client.get(summary_url, params={"as_of": "2026-01-04"}).status_code, 503)
