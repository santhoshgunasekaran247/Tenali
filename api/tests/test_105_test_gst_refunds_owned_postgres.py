"""GST refund obligations on an owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import os
import secrets
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_095_test_gst_collections_owned_postgres as gst


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestGstRefunds(gst.TestGstCollections):
    revision_target = "105_test_gst_refunds"

    def prepare_refunds(self):
        self.prepare()
        self.cookie, _ = self.insert_session()
        self.refund_ledger = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'REFUND','Customer refunds','liability')"""),
                {"id": self.refund_ledger, "company": self.company})
            for name in ("test_gst_refund_review_allowlist", "test_gst_refund_allowlist"):
                conn.execute(text(f"insert into {name}(company_id,reason) values(:company,'Disposable test')"),
                             {"company": self.company})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, self.cookie))
            mapping = conn.execute(text("""select mapping_id from test_sales_gst_links
                where company_id=:company and invoice_id=:invoice"""),
                {"company": self.company, "invoice": self.invoice}).scalar_one()
            self.review = conn.execute(text("""insert into test_gst_refund_liability_reviews
                (company_id,sales_mapping_id,liability_account_id,reviewed_by,notes)
                values(:company,:mapping,:liability,:actor,'Synthetic review') returning id"""),
                {"company": self.company, "mapping": mapping, "liability": self.refund_ledger,
                 "actor": self.owner}).scalar_one()
        self.first = self.collect("30", "refund-obligation-one")
        self.second = self.collect("20", "refund-obligation-two")

    def authorize(self, conn):
        self.bind(conn)
        self.set_proof(conn, self.proof(conn, self.cookie))

    def cancel(self, conn, when=date(2026, 1, 3), reason="Customer cancellation"):
        return conn.execute(text("""select * from public.test_gst_cancel_with_refunds(
            :company,:actor,:invoice,:review,:day,:reason,'CREATE TEST REFUND OBLIGATIONS')"""),
            {"company": self.company, "actor": self.owner, "invoice": self.invoice,
             "review": self.review, "day": when, "reason": reason}).mappings().all()

    def settle(self, conn, obligation, when=date(2026, 1, 4), reference="bank-ref-1"):
        return conn.execute(text("""select * from public.test_gst_settle_refund(
            :company,:actor,:obligation,:account,:day,'bank',:reference,'Paid test refund',
            'RECORD ACTUAL TEST REFUND')"""),
            {"company": self.company, "actor": self.owner, "obligation": obligation,
             "account": self.bank, "day": when, "reference": reference}).mappings().one()

    def test_obligations_and_payout_are_balanced_idempotent_and_cash_is_later(self):
        self.prepare_refunds()
        with self.connection() as conn:
            self.authorize(conn)
            rows = self.cancel(conn)
            self.assertEqual(len(rows), 2)
            self.assertEqual({row["amount"] for row in rows}, {Decimal("30"), Decimal("20")})
            self.assertFalse(any(row["replayed"] for row in rows))
            self.assertEqual(conn.execute(text("""select count(*) from account_transactions
                where company_id=:company"""), {"company": self.company}).scalar_one(), 2)
            self.assertEqual(conn.execute(text("""select coalesce(sum(debit-credit),0) from gl_lines
                where company_id=:company and account_id=:ledger"""),
                {"company": self.company, "ledger": self.cash_ledger}).scalar_one(), Decimal("50"))
            self.assertTrue(all(row["replayed"] for row in self.cancel(conn)))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.cancel(conn, reason="Different cancellation")
        with self.connection() as conn:
            self.authorize(conn)
            payout = self.settle(conn, rows[0]["obligation_id"])
            self.assertFalse(payout["replayed"])
            self.assertEqual(self.settle(conn, rows[0]["obligation_id"])["payout_id"], payout["payout_id"])
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.settle(conn, rows[0]["obligation_id"], reference="changed")
            lines = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": payout["voucher_id"]}).all()
            self.assertEqual(lines, [(self.refund_ledger, rows[0]["amount"], 0),
                                     (self.cash_ledger, 0, rows[0]["amount"])])
            self.assertEqual(conn.execute(text("""select transaction_date from account_transactions
                where id=:id"""), {"id": payout["transaction_id"]}).scalar_one(), date(2026, 1, 4))

    def test_date_period_and_failed_transaction_roll_back(self):
        self.prepare_refunds()
        with self.connection() as conn:
            self.authorize(conn)
            for day in (date(2026, 1, 1), date.today() + timedelta(days=1)):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.cancel(conn, day)
            savepoint = conn.begin_nested()
            self.cancel(conn)
            savepoint.rollback()
            self.assertEqual(conn.execute(text("select status from invoices where id=:id"),
                                          {"id": self.invoice}).scalar_one(), "POSTED")
            self.assertEqual(conn.execute(text("select count(*) from test_gst_refund_obligations")).scalar_one(), 0)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.cancel(conn)
        with self.engine.begin() as conn:
            conn.execute(text("delete from accounting_period_locks where company_id=:company"), {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn)
            rows = self.cancel(conn)
        with self.connection() as conn:
            self.authorize(conn)
            savepoint = conn.begin_nested()
            self.settle(conn, rows[0]["obligation_id"])
            savepoint.rollback()
            self.assertEqual(conn.execute(text("select count(*) from test_gst_refund_payouts")).scalar_one(), 0)
            for day in (date(2026, 1, 2), date.today() + timedelta(days=1)):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.settle(conn, rows[0]["obligation_id"], when=day)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-04','2026-01-04')"""), {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.settle(conn, rows[0]["obligation_id"])
            self.assertEqual(conn.execute(text("select count(*) from test_gst_refund_payouts")).scalar_one(), 0)

    def test_concurrent_same_payout_is_single_and_conflicts_are_rejected(self):
        self.prepare_refunds()
        with self.connection() as conn:
            self.authorize(conn)
            obligation = self.cancel(conn)[0]["obligation_id"]
        barrier = Barrier(2, timeout=15)
        def worker():
            with self.connection() as conn:
                self.authorize(conn)
                barrier.wait()
                return self.settle(conn, obligation)
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(lambda _: worker(), range(2)))
        self.assertEqual(rows[0]["payout_id"], rows[1]["payout_id"])
        self.assertEqual({row["replayed"] for row in rows}, {False, True})

    def test_concurrent_different_settlement_details_cannot_double_pay(self):
        self.prepare_refunds()
        with self.connection() as conn:
            self.authorize(conn)
            obligation = self.cancel(conn)[0]["obligation_id"]
        barrier = Barrier(2, timeout=15)
        def worker(reference):
            try:
                with self.connection() as conn:
                    self.authorize(conn)
                    barrier.wait()
                    return self.settle(conn, obligation, reference=reference)["payout_id"]
            except DBAPIError as error:
                return getattr(error.orig, "sqlstate", None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(worker, ("reference-one", "reference-two")))
        self.assertEqual(sum(value == "23505" for value in outcomes), 1)
        with self.connection() as conn:
            self.authorize(conn)
            self.assertEqual(conn.execute(text("""select count(*) from test_gst_refund_payouts
                where obligation_id=:id"""), {"id": obligation}).scalar_one(), 1)

    def test_payout_can_use_another_active_mapped_bank_account(self):
        self.prepare_refunds()
        other_bank, other_ledger = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'OTHERBANK','Other bank','asset')"""),
                {"id": other_ledger, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Other bank','bank')"""), {"id": other_bank, "company": self.company})
            conn.execute(text("""insert into cash_gl_mappings(company_id,account_id,ledger_account_id)
                values(:company,:bank,:ledger)"""),
                {"company": self.company, "bank": other_bank, "ledger": other_ledger})
        with self.connection() as conn:
            self.authorize(conn)
            obligation = self.cancel(conn)[0]
            payout = conn.execute(text("""select * from public.test_gst_settle_refund(
                :company,:actor,:obligation,:account,'2026-01-04','bank','other-bank','Paid test refund',
                'RECORD ACTUAL TEST REFUND')"""),
                {"company": self.company, "actor": self.owner, "obligation": obligation["obligation_id"],
                 "account": other_bank}).mappings().one()
            lines = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": payout["voucher_id"]}).all()
            self.assertEqual(lines, [(self.refund_ledger, obligation["amount"], 0),
                                     (other_ledger, 0, obligation["amount"])])

    def test_liability_reservation_serializes_first_obligation_and_other_ledger_writes(self):
        self.prepare_refunds()
        with self.engine.begin() as conn:
            voucher = conn.execute(text("""insert into gl_vouchers
                (company_id,voucher_date,description,source_type,source_id,payload_hash)
                values(:company,'2026-01-03','Unrelated','manual_test',:id,:hash) returning id"""),
                {"company": self.company, "id": str(uuid4()), "hash": "a" * 64}).scalar_one()
        entered = Event()
        name = f"refund-reservation-{uuid4()}"
        def unrelated_posting():
            try:
                with self.engine.begin() as conn:
                    conn.execute(text("select set_config('application_name',:name,true)"), {"name": name})
                    entered.set()
                    conn.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                        values(:company,:voucher,1,:account,0,1)"""),
                        {"company": self.company, "voucher": voucher, "account": self.refund_ledger})
            except DBAPIError as error:
                return str(error)
            return "unexpected success"
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.connection() as conn:
                self.authorize(conn)
                conn.execute(text("select id from gl_accounts where company_id=:company and id=:account for update"),
                             {"company": self.company, "account": self.refund_ledger})
                future = pool.submit(unrelated_posting)
                self.assertTrue(entered.wait(10))
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        waiting = observer.execute(text("""select exists(select 1 from pg_stat_activity
                            where application_name=:name and wait_event_type='Lock')"""), {"name": name}).scalar_one()
                    if waiting:
                        break
                    time.sleep(.05)
                self.assertTrue(waiting, "Unrelated ledger write did not wait for account reservation")
                self.cancel(conn)
            self.assertIn("Refund liability ledger is reserved", future.result(timeout=10))

    def test_database_allowlist_proof_and_reserved_source_are_enforced(self):
        self.prepare_refunds()
        with self.connection() as conn:
            self.bind(conn, actor=self.staff)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.cancel(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("""insert into gl_vouchers
                    (company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:company,'2026-01-03','Forged','test_gst_refund_obligation',:source,:hash)"""),
                    {"company": self.company, "source": str(uuid4()), "hash": "a" * 64})
        with self.engine.begin() as conn:
            conn.execute(text("delete from test_gst_refund_allowlist where company_id=:company"),
                         {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.cancel(conn)
            self.assertEqual(conn.execute(text("select count(*) from test_gst_refund_obligations")).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select status from invoices where id=:invoice"),
                                          {"invoice": self.invoice}).scalar_one(), "POSTED")

    def test_foreign_tenant_and_raw_mutations_are_rejected(self):
        self.prepare_refunds()
        with self.connection() as conn:
            self.authorize(conn)
            rows = self.cancel(conn)
            obligation = rows[0]["obligation_id"]
        with self.connection() as conn:
            self.bind(conn, company=self.other)
            self.assertEqual(conn.execute(text("select count(*) from test_gst_refund_obligations")).scalar_one(), 0)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.settle(conn, obligation)
        with self.connection() as conn:
            self.authorize(conn)
            for statement in (
                "delete from test_gst_refund_obligations where id=:id",
                "update test_gst_refund_obligations set amount=1 where id=:id",
            ):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(statement), {"id": obligation})
            payout = self.settle(conn, obligation)
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                conn.execute(text("""insert into account_transactions(company_id,amount,transaction_date,source_type,
                    source_id,reversal_of_transaction_id,to_account_id)
                    values(:company,:amount,'2026-01-04','reversal',:tx,:tx,:account)"""),
                    {"company": self.company, "tx": payout["transaction_id"], "account": self.bank,
                     "amount": rows[0]["amount"]})
            self.assertIn("Test GST refund payouts cannot be reversed", str(error.exception))
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                AccountsService(db).reverse_transaction(str(payout["transaction_id"]), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 4)), commit=False)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("refund payouts cannot be reversed", error.exception.detail)

    def test_authenticated_other_tenant_cannot_settle_obligation(self):
        self.prepare_refunds()
        with self.connection() as conn:
            self.authorize(conn)
            obligation = self.cancel(conn)[0]["obligation_id"]
        other_owner = uuid4()
        cookie = secrets.token_urlsafe(48)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": other_owner})
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:hash,:user,:company,clock_timestamp()+interval '1 hour')"""),
                {"hash": hashlib.sha256(cookie.encode()).hexdigest(), "user": other_owner, "company": self.other})
            for name in ("service_gl_policy_test_allowlist", "test_gst_collection_allowlist",
                         "test_gst_refund_review_allowlist", "test_gst_refund_allowlist"):
                conn.execute(text(f"insert into {name}(company_id,reason) values(:company,'Disposable foreign test')"),
                             {"company": self.other})
            conn.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": self.other})
        with self.connection() as conn:
            self.bind(conn, company=self.other, actor=other_owner)
            self.set_proof(conn, self.proof(conn, cookie, company=self.other, actor=other_owner))
            self.assertTrue(conn.execute(text("select public.test_gst_refund_authorized(:company,:actor)"),
                                         {"company": self.other, "actor": other_owner}).scalar_one())
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("""select * from public.test_gst_settle_refund(
                    :company,:actor,:obligation,:account,'2026-01-04','bank','ref','notes',
                    'RECORD ACTUAL TEST REFUND')"""),
                    {"company": self.other, "actor": other_owner, "obligation": obligation, "account": self.bank})
        with self.connection() as conn:
            self.authorize(conn)
            self.assertEqual(conn.execute(text("select count(*) from test_gst_refund_payouts")).scalar_one(), 0)

    def test_api_flags_protected_session_and_end_to_end(self):
        from app.api.routes.test_gst_refunds import (
            CancelWithRefunds, RecordPayout, cancel_with_refunds, list_obligations, settle_obligation,
        )
        self.prepare_refunds()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        cancel = CancelWithRefunds(review_id=self.review, cancellation_date=date(2026, 1, 3),
            reason="Customer cancellation", confirmation="CREATE TEST REFUND OBLIGATIONS")
        payout = RecordPayout(account_id=self.bank, paid_on=date(2026, 1, 4), payment_mode="bank",
            reference="bank-ref-1", notes="Paid test refund", confirmation="RECORD ACTUAL TEST REFUND")

        def bind(db, protected=True):
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.info.update(tenant_context=identity, reviewer_proof_required=protected, reviewer_cookie=self.cookie)

        flags = {"TENALI_TEST_GST_REFUNDS_ENABLED": "false",
                 "TENALI_TEST_GST_REFUND_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            bind(db)
            with self.assertRaises(HTTPException) as error:
                cancel_with_refunds(self.invoice, cancel, request, db)
            self.assertEqual(error.exception.status_code, 404)
        flags["TENALI_TEST_GST_REFUNDS_ENABLED"] = "true"
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            bind(db, protected=False)
            with self.assertRaises(HTTPException) as error:
                cancel_with_refunds(self.invoice, cancel, request, db)
            self.assertEqual(error.exception.status_code, 503)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            bind(db)
            created = cancel_with_refunds(self.invoice, cancel, request, db)
        obligation = created["obligations"][0]["obligation_id"]
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            bind(db)
            self.assertEqual(len(list_obligations(request, db)["items"]), 2)
            settled = settle_obligation(obligation, payout, request, db)
            self.assertFalse(settled["replayed"])
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            bind(db)
            self.assertTrue(settle_obligation(obligation, payout, request, db)["replayed"])

    def test_http_routes_validate_and_execute_opt_in_workflow(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes.test_gst_refunds import router
        from app.dependencies import get_db

        self.prepare_refunds()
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
        cancel_url = f"/general-ledger/test-gst-refund-invoices/{self.invoice}/cancel"
        body = {"review_id": str(self.review), "cancellation_date": "2026-01-03",
                "reason": "Customer cancellation", "confirmation": "CREATE TEST REFUND OBLIGATIONS"}
        flags = {"TENALI_TEST_GST_REFUNDS_ENABLED": "false",
                 "TENALI_TEST_GST_REFUND_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), TestClient(app) as client:
            self.assertEqual(client.post(cancel_url, json=body).status_code, 404)
            self.assertEqual(client.get("/general-ledger/test-gst-refund-liability-summary",
                                        params={"as_of": "2026-01-03"}).status_code, 404)
        flags["TENALI_TEST_GST_REFUNDS_ENABLED"] = "true"
        with patch.dict(os.environ, flags), TestClient(app) as client:
            self.assertEqual(client.post(cancel_url, json={**body, "extra": 1}).status_code, 422)
            response = client.post(cancel_url, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual({row["amount"] for row in response.json()["obligations"]}, {"20.00", "30.00"})
            obligation = response.json()["obligations"][0]["obligation_id"]
            settled_amount = Decimal(response.json()["obligations"][0]["amount"])
            summary_url = "/general-ledger/test-gst-refund-liability-summary"
            before = client.get(summary_url, params={"as_of": "2026-01-02"})
            self.assertEqual(before.status_code, 200, before.text)
            self.assertEqual((before.json()["obligation_count"], before.json()["outstanding"]), (0, "0.00"))
            opening = client.get(summary_url, params={"as_of": "2026-01-03"})
            self.assertEqual(opening.status_code, 200, opening.text)
            self.assertEqual((opening.json()["obligation_count"], opening.json()["pending_count"],
                              opening.json()["obligations"], opening.json()["paid"], opening.json()["outstanding"]),
                             (2, 2, "50.00", "0.00", "50.00"))
            listing = client.get("/general-ledger/test-gst-refund-obligations")
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual(len(listing.json()["items"]), 2)
            self.assertEqual({row["amount"] for row in listing.json()["items"]}, {"20.00", "30.00"})
            settlement = client.post(f"/general-ledger/test-gst-refund-obligations/{obligation}/settle", json={
                "account_id": str(self.bank), "paid_on": "2026-01-04", "payment_mode": "bank",
                "reference": "bank-ref-1", "notes": "Paid test refund",
                "confirmation": "RECORD ACTUAL TEST REFUND"})
            self.assertEqual(settlement.status_code, 200, settlement.text)
            self.assertFalse(settlement.json()["replayed"])
            self.assertEqual(settlement.json()["obligation_id"], obligation)
            after = client.get(summary_url, params={"as_of": "2026-01-04"})
            self.assertEqual(after.status_code, 200, after.text)
            self.assertEqual((after.json()["pending_count"], after.json()["paid"], after.json()["outstanding"]),
                             (1, f"{settled_amount:.2f}", f"{Decimal('50') - settled_amount:.2f}"))
            listed = client.get("/general-ledger/test-gst-refund-obligations").json()["items"]
            settled = next(row for row in listed if row["id"] == obligation)
            self.assertEqual((settled["payment_mode"], settled["reference"], settled["notes"], settled["paid_by"]),
                             ("bank", "bank-ref-1", "Paid test refund", str(self.owner)))
