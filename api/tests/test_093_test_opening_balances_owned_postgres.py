"""Test-only opening postings on a runner-owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import os
from queue import Queue
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_089_reviewer_proof_gate_owned_postgres as proof_support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestOpeningBalances(unittest.TestCase):
    revision_target = "093_test_opening_balances"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp
    connection = proof_support.ReviewerGateTests.connection
    insert_session = proof_support.ReviewerGateTests.insert_session
    bind = proof_support.ReviewerGateTests.bind
    proof = proof_support.ReviewerGateTests.proof
    set_proof = proof_support.ReviewerGateTests.set_proof

    def allow(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into public.service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable opening test')"""), {"company": self.company})

    def lines(self):
        return [{"account_id": str(self.asset), "debit": "25.00", "credit": "0.00"},
                {"account_id": str(self.liability), "debit": "0.00", "credit": "25.00"}]

    def post(self, conn, lines=None, day=date(2026, 1, 1), confirmation="POST TEST OPENING ONLY",
             company=None, reviewer=None):
        return conn.execute(text("""select * from public.test_post_opening_balance(
            :company,:reviewer,:day,cast(:lines as jsonb),:confirmation)"""),
            {"company": company or self.company, "reviewer": reviewer or self.owner, "day": day,
             "lines": json.dumps(lines if lines is not None else self.lines()),
             "confirmation": confirmation}).one()

    def authorize(self, conn, cookie):
        self.bind(conn)
        self.set_proof(conn, self.proof(conn, cookie))

    def test_posts_balanced_voucher_and_replays_after_period_close(self):
        from app.services import general_ledger_interface

        cookie, _ = self.insert_session()
        self.allow()
        with self.connection() as conn:
            self.authorize(conn, cookie)
            first = self.post(conn)
            self.assertFalse(first.replayed)
        with self.engine.begin() as conn:
            values = conn.execute(text("""select v.posted,v.source_type,v.voucher_date,
                sum(l.debit),sum(l.credit),count(*)
                from gl_vouchers v join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                where v.id=:id group by v.id"""), {"id": first.voucher_id}).one()
            self.assertEqual(tuple(values), (True, "test_opening_balance", date(2026, 1, 1), 25, 25, 2))
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,'2026-01-01','2026-01-31',true)"""), {"company": self.company})
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            report = general_ledger_interface.trial_balance(
                db, str(self.company), date(2026, 1, 1), all_posted=True)
            self.assertEqual((report["debit_total"], report["credit_total"]), (25, 25))
            self.assertIn("test_opening_balance", report["scope"]["included_posted_source_types"])
        with self.connection() as conn:
            self.authorize(conn, cookie)
            retry = self.post(conn, lines=[
                {"account_id": str(self.asset), "debit": "25", "credit": "0"},
                {"account_id": str(self.liability), "debit": "0", "credit": "25"}])
            self.assertEqual((retry.voucher_id, retry.replayed), (first.voucher_id, True))
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                self.post(conn, day=date(2026, 1, 2))
            self.assertEqual(error.exception.orig.sqlstate, "23505")
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                self.post(conn, lines=[
                    {"account_id": str(self.asset), "debit": "26", "credit": "0"},
                    {"account_id": str(self.liability), "debit": "0", "credit": "26"}])
            self.assertEqual(error.exception.orig.sqlstate, "23505")

    def test_requires_verified_allowlisted_owner_and_valid_balanced_accounts(self):
        cookie, _ = self.insert_session()
        staff_cookie, _ = self.insert_session(actor=self.staff)
        with self.connection() as conn:
            self.bind(conn)
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                self.post(conn)
            self.assertEqual(error.exception.orig.sqlstate, "42501")
            self.set_proof(conn, self.proof(conn, cookie))
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                self.post(conn)
            self.assertEqual(error.exception.orig.sqlstate, "42501")
        self.allow()
        with self.connection() as conn:
            self.bind(conn, actor=self.staff)
            self.set_proof(conn, self.proof(conn, staff_cookie, actor=self.staff))
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                self.post(conn, reviewer=self.staff)
            self.assertEqual(error.exception.orig.sqlstate, "42501")
            self.authorize(conn, cookie)
            cases = [
                {"confirmation": "yes"},
                {"company": self.other},
                {"lines": [self.lines()[0], self.lines()[0]]},
                {"lines": [self.lines()[0], {**self.lines()[1], "credit": "24"}]},
                {"lines": [self.lines()[0], {**self.lines()[1], "account_id": str(uuid4())}]},
                {"lines": [self.lines()[0], {**self.lines()[1], "credit": "25.001"}]},
                {"lines": [self.lines()[0], {**self.lines()[1], "credit": 25}]},
            ]
            for case in cases:
                with self.subTest(case=case), self.assertRaises(DBAPIError), conn.begin_nested():
                    self.post(conn, **case)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)

    def test_rejects_prior_voucher_and_forged_opening_source(self):
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger

        cookie, _ = self.insert_session()
        self.allow()
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=date(2026, 1, 1), description="Prior entry", source_type="manual",
                source_id="prior", lines=self.lines()))
        with self.connection() as conn:
            self.authorize(conn, cookie)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.post(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("""insert into gl_vouchers
                    (company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:c,'2026-01-01','Forged','test_opening_balance','opening',repeat('0',64))"""),
                    {"c": self.company})
                conn.execute(text("set constraints test_opening_voucher_fence immediate"))

    def test_concurrent_retries_post_once(self):
        cookie, _ = self.insert_session()
        self.allow()
        gate = Barrier(2, timeout=10)

        def worker():
            with self.connection() as conn:
                self.authorize(conn, cookie)
                gate.wait()
                return self.post(conn)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: worker(), range(2)))
        self.assertEqual(len({result.voucher_id for result in results}), 1)
        self.assertEqual(sorted(result.replayed for result in results), [False, True])

    def test_closed_period_and_rollback_leave_no_opening(self):
        cookie, _ = self.insert_session()
        self.allow()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,'2026-01-01','2026-01-31',true)"""), {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn, cookie)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.post(conn)
        with self.engine.begin() as conn:
            conn.execute(text("update accounting_period_locks set is_active=false where company_id=:company"),
                         {"company": self.company})
        with self.connection() as conn:
            self.authorize(conn, cookie)
            savepoint = conn.begin_nested()
            self.post(conn)
            savepoint.rollback()
        with self.engine.connect() as conn:
            for table in ("gl_vouchers", "test_opening_balances"):
                self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:c"),
                                              {"c": self.company}).scalar_one(), 0)

    def test_inflight_invoice_is_seen_before_opening(self):
        cookie, _ = self.insert_session()
        self.allow()
        ready = Queue()

        def worker():
            with self.connection() as conn:
                self.authorize(conn, cookie)
                ready.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                try:
                    self.post(conn)
                except DBAPIError as error:
                    return error.orig.sqlstate
                return "posted"

        with self.engine.connect() as blocker, ThreadPoolExecutor(max_workers=1) as pool:
            transaction = blocker.begin()
            blocker.execute(text("""insert into invoices
                (company_id,customer_party_id,invoice_number,invoice_date,subtotal,total)
                values(:company,:party,'INFLIGHT-OPENING','2026-01-01',10,10)"""),
                {"company": self.company, "party": self.party})
            blocker_pid = blocker.execute(text("select pg_backend_pid()")).scalar_one()
            future = pool.submit(worker)
            try:
                pid = ready.get(timeout=8)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        if blocker_pid in observer.execute(
                                text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one():
                            break
                    time.sleep(0.02)
                else:
                    self.fail("Opening did not wait for the in-flight invoice")
            finally:
                transaction.commit()
            self.assertEqual(future.result(timeout=10), "23514")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)

    def test_opening_cannot_be_reversed_or_changed(self):
        from app.schemas.general_ledger import VoucherCreate, VoucherReversal
        from app.services import general_ledger

        cookie, _ = self.insert_session()
        self.allow()
        with self.connection() as conn:
            self.authorize(conn, cookie)
            opening = self.post(conn)
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                general_ledger.reverse_voucher(db, self.company, opening.voucher_id, VoucherReversal(
                    voucher_date=date(2026, 1, 2), description="Reverse", source_type="manual",
                    source_id="opening-reversal"))
                db.execute(text("set constraints test_opening_voucher_fence immediate"))
            with self.assertRaises(DBAPIError), db.begin_nested():
                general_ledger.post_voucher(db, self.company, VoucherCreate(
                    voucher_date=date(2025, 12, 31), description="Backdated", source_type="manual",
                    source_id="before-opening", lines=self.lines()))
                db.execute(text("set constraints test_opening_voucher_fence immediate"))
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError), conn.begin_nested():
                conn.execute(text("delete from test_opening_balances where company_id=:c"),
                             {"c": self.company})

    def test_three_tenant_openings_remain_isolated(self):
        from app.services import general_ledger_interface

        tenants = []
        for _ in range(3):
            fixture.BorrowingGLReviewPostgresTests.setUp(self)
            cookie, _ = self.insert_session()
            self.allow()
            with self.connection() as conn:
                self.authorize(conn, cookie)
                result = self.post(conn)
            tenants.append((self.company, self.owner, result.voucher_id))
        for company, owner, voucher in tenants:
            with self.connection() as conn:
                self.bind(conn, company=company, actor=owner)
                rows = conn.execute(text("select id from gl_vouchers where source_type='test_opening_balance'")).scalars().all()
                self.assertEqual(rows, [voucher])
            with fixture.BorrowingGLReviewPostgresTests.session(self, company=company, actor=owner) as db:
                report = general_ledger_interface.trial_balance(db, str(company), date(2026, 1, 1), all_posted=True)
                self.assertEqual((report["debit_total"], report["credit_total"]), (25, 25))

    def test_http_requires_real_protected_session_and_explicit_test_flags(self):
        from app.api.routes.general_ledger import router

        cookie, _ = self.insert_session()
        self.allow()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        app = FastAPI()

        @app.middleware("http")
        async def tenant_context(request: Request, call_next):
            request.state.tenant = identity
            return await call_next(request)

        app.include_router(router, prefix="/general-ledger")
        payload = {"opening_date": "2026-01-01", "lines": self.lines(), "confirmation": "POST TEST OPENING ONLY"}
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_OPENING_BALANCE_ENABLED": "true",
                 "TENALI_TEST_OPENING_BALANCE_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), \
             TestClient(app) as client:
            path = "/general-ledger/test-opening-balances"
            client.cookies.set("tenali_session", cookie)
            with patch.dict(os.environ, {"TENALI_TEST_OPENING_BALANCE_ENABLED": "false"}):
                self.assertEqual(client.post(path, json=payload).status_code, 404)
            response = client.post(path, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()["replayed"])
            self.assertTrue(client.post(path, json=payload).json()["replayed"])
            changed = {**payload, "opening_date": "2026-01-02"}
            self.assertEqual(client.post(path, json=changed).status_code, 409)
