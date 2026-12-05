from contextlib import contextmanager
from copy import deepcopy
from datetime import date
from decimal import Decimal
import unittest
from uuid import uuid4

from fastapi import HTTPException

from app.services import inventory_valuation as math
from app.services import inventory_valuation_store as store


class Result:
    def __init__(self, value):
        self.value = value

    def mappings(self):
        return self

    def first(self):
        return self.value[0] if self.value else None

    def all(self):
        return self.value

    def scalar(self):
        return self.value


class FakeDB:
    def __init__(self, company):
        self.info = {"tenant_context": {"company_id": str(company), "role": "owner"}}
        self.requests = []
        self.events = []
        self.calls = []
        self.locked = False
        self.valid = True
        self.fail_insert_event_number = 0
        self.isolation = "read committed"

    @contextmanager
    def begin_nested(self):
        snapshot = deepcopy((self.requests, self.events))
        try:
            yield
        except BaseException:
            self.requests, self.events = snapshot
            raise

    def execute(self, query, params=None):
        params = params or {}
        sql = " ".join(str(query).split())
        self.calls.append((sql, params.copy()))
        if sql == "show transaction_isolation":
            return Result(self.isolation)
        if "pg_advisory_xact_lock" in sql:
            return Result(None)
        if "select id,payload_hash from inventory_valuation_requests" in sql:
            return Result([r for r in self.requests if (r["company"], r["type"], r["source"], r["line"]) ==
                           (params["company"], params["type"], params["source"], params["line"])])
        if "from accounting_period_locks" in sql:
            return Result(1 if self.locked else None)
        if "select 1 from products" in sql:
            return Result(1 if self.valid else None)
        if "select id,effective_date,after_quantity" in sql:
            matching = [e for e in self.events if (e["company_id"], e["store_id"], e["product_id"], e["variant_id"]) ==
                        (params["company"], params["store"], params["product"], params["variant"])]
            return Result(sorted(matching, key=lambda e: e["pool_sequence"], reverse=True)[:1])
        if "insert into inventory_valuation_requests" in sql:
            row = params.copy()
            row["payload_hash"] = row["hash"]
            self.requests.append(row)
            return Result(None)
        if "insert into inventory_valuation_events" in sql:
            if self.fail_insert_event_number and sum(e["request_id"] == params["request"] for e in self.events) + 1 == self.fail_insert_event_number:
                raise RuntimeError("Simulated insert failure")
            self.events.append({
                "id": params["id"], "company_id": params["company"], "store_id": params["store"],
                "product_id": params["product"], "variant_id": params["variant"], "effective_date": params["day"],
                "kind": params["kind"], "request_id": params["request"], "pool_sequence": params["sequence"],
                "previous_event_id": params["previous"], "quantity": params["quantity"], "value": params["value"],
                "before_quantity": params["before_quantity"], "before_value": params["before_value"],
                "after_quantity": params["after_quantity"], "after_value": params["after_value"],
                "reversal_of": params["reversal"],
            })
            return Result(None)
        if "select e.* from inventory_valuation_events" in sql:
            return Result(sorted([e for e in self.events if e["company_id"] == params["company"]
                                  and e["request_id"] == params["request"]],
                                 key=lambda e: (e["store_id"], e["id"])))
        if "select r.operation,e.*" in sql:
            requests = [r for r in self.requests if r["company"] == params["company"] and r["id"] == params["request"]]
            if not requests:
                return Result([])
            rows = []
            for event in self.events:
                if event["request_id"] != params["request"]:
                    continue
                previous = next((e for e in self.events if e["id"] == event["previous_event_id"]), None)
                rows.append({**event, "operation": requests[0]["operation"],
                             "previous_date": previous["effective_date"] if previous else None})
            return Result(sorted(rows, key=lambda e: (e["store_id"], e["id"])))
        if "select e.*,r.source_type" in sql:
            events = [e for e in self.events if (e["company_id"], e["store_id"], e["product_id"], e["variant_id"]) ==
                      (params["company"], params["store"], params["product"], params["variant"])]
            return Result(sorted(events, key=lambda e: e["pool_sequence"], reverse=True)[:params["limit"]])
        raise AssertionError(f"Unexpected SQL: {sql}")


class ValuationStoreTests(unittest.TestCase):
    def setUp(self):
        self.company = uuid4()
        self.pool = math.Pool(self.company, uuid4(), uuid4(), uuid4())
        self.target = math.Pool(self.company, uuid4(), self.pool.product_id, self.pool.variant_id)
        self.db = FakeDB(self.company)
        self.day = date(2026, 1, 1)

    def source(self, name):
        return store.Source("test", name, "1")

    def open(self, pool=None, name="open", qty="2", cost="10"):
        return store.post_opening(self.db, pool or self.pool, self.source(name), self.day, qty, cost)

    def test_receipt_issue_and_read(self):
        self.assertFalse(store.get_balance(self.db, self.pool)["opened"])
        self.open()
        receipt = store.post_receipt(self.db, self.pool, self.source("receipt"), self.day, "2", "6")
        issue = store.post_issue(self.db, self.pool, self.source("sale"), self.day, "1")
        self.assertEqual(receipt["events"][0]["value"], Decimal("6.00"))
        self.assertEqual(issue["events"][0]["value"], Decimal("4.00"))
        balance = store.get_balance(self.db, self.pool)
        self.assertEqual((balance["quantity"], balance["value"], balance["sequence"]),
                         (Decimal("3.000"), Decimal("12.00"), 3))
        self.assertEqual([e["kind"] for e in store.list_events(self.db, self.pool)], ["ISSUE", "RECEIPT", "OPENING"])
        self.assertFalse(hasattr(self.db, "commit"))

    def test_replay_exact_payload_after_closed_period_and_collision(self):
        posted = self.open(qty="0", cost="-0.00")
        self.db.locked = True
        replay = self.open(qty="0.000", cost="0")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["id"], posted["id"])
        self.assertEqual(replay["events"], posted["events"])
        with self.assertRaises(HTTPException) as error:
            self.open(qty="1", cost="0")
        self.assertEqual(error.exception.status_code, 409)

    def test_missing_cost_no_opening_closed_backdated_and_invalid_pool(self):
        with self.assertRaises(HTTPException):
            store.post_receipt(self.db, self.pool, self.source("r"), self.day, "1", None)
        with self.assertRaises(HTTPException):
            store.post_issue(self.db, self.pool, self.source("i"), self.day, "1")
        self.open()
        self.db.locked = True
        with self.assertRaises(HTTPException):
            store.post_issue(self.db, self.pool, self.source("i"), self.day, "1")
        self.db.locked = False
        with self.assertRaises(HTTPException):
            store.post_issue(self.db, self.pool, self.source("i"), date(2025, 12, 31), "1")
        self.db.valid = False
        with self.assertRaises(HTTPException):
            store.post_issue(self.db, self.pool, self.source("i"), self.day, "1")
        self.assertEqual(len(self.db.events), 1)

    def test_transfer_conservation_sorted_locking_and_atomic_rollback(self):
        self.open()
        self.open(self.target, "target", "0", "0")
        self.db.calls.clear()
        self.db.fail_insert_event_number = 2
        with self.assertRaises(RuntimeError):
            store.post_transfer(self.db, self.pool, self.target, self.source("t"), self.day, "1")
        self.assertEqual((len(self.db.requests), len(self.db.events)), (2, 2))
        self.db.fail_insert_event_number = 0
        posted = store.post_transfer(self.db, self.pool, self.target, self.source("t"), self.day, "1")
        self.assertEqual({e["value"] for e in posted["events"]}, {Decimal("5.00")})
        locks = [p["key"] for sql, p in self.db.calls if "pg_advisory" in sql]
        self.assertEqual(locks[0], f"gl-period:{self.company}")
        self.assertEqual(locks[1:3], sorted(locks[1:3]))
        self.assertEqual(store.get_balance(self.db, self.target)["value"], Decimal("5.00"))

    def test_reversal_restores_single_and_transfer_only_if_latest(self):
        self.open()
        self.open(self.target, "target", "0", "0")
        transfer = store.post_transfer(self.db, self.pool, self.target, self.source("t"), self.day, "1")
        undo = store.reverse_request(self.db, self.company, transfer["id"], self.source("undo"), self.day)
        self.assertEqual(len(undo["events"]), 2)
        self.assertEqual(store.get_balance(self.db, self.pool)["value"], Decimal("10.00"))
        self.assertEqual(store.get_balance(self.db, self.target)["value"], Decimal("0.00"))
        self.assertTrue(store.reverse_request(self.db, self.company, transfer["id"], self.source("undo"), self.day)["replayed"])
        with self.assertRaises(HTTPException):
            store.reverse_request(self.db, self.company, transfer["id"], self.source("again"), self.day)
        sale = store.post_issue(self.db, self.pool, self.source("sale"), self.day, "1")
        store.post_receipt(self.db, self.pool, self.source("later"), self.day, "1", "1")
        with self.assertRaises(HTTPException):
            store.reverse_request(self.db, self.company, sale["id"], self.source("not-latest"), self.day)

    def test_tenant_store_scope_and_evidence_source_validation(self):
        with self.assertRaises(HTTPException) as error:
            self.open(math.Pool(uuid4(), self.pool.store_id, self.pool.product_id))
        self.assertEqual(error.exception.status_code, 403)
        self.db.info["tenant_context"] = {"company_id": str(self.company), "role": "staff", "store_ids": []}
        with self.assertRaises(HTTPException):
            self.open()
        for value in ("", " ", " untrimmed", "x" * 201):
            with self.assertRaises(ValueError):
                store.Source("test", value, "1")
        with self.assertRaises(HTTPException):
            store.list_events(self.db, self.pool, 0)

    def test_transfer_reversal_requires_both_legs_to_be_latest(self):
        self.open()
        self.open(self.target, "target", "0", "0")
        transfer = store.post_transfer(self.db, self.pool, self.target, self.source("t"), self.day, "1")
        store.post_receipt(self.db, self.target, self.source("later"), self.day, "1", "1")
        before = deepcopy((self.db.requests, self.db.events))
        with self.assertRaises(HTTPException):
            store.reverse_request(self.db, self.company, transfer["id"], self.source("undo"), self.day)
        self.assertEqual((self.db.requests, self.db.events), before)

    def test_reversal_replay_requires_current_store_access(self):
        self.open()
        self.open(self.target, "target", "0", "0")
        transfer = store.post_transfer(self.db, self.pool, self.target, self.source("t"), self.day, "1")
        store.reverse_request(self.db, self.company, transfer["id"], self.source("undo"), self.day)
        self.db.info["tenant_context"] = {
            "company_id": str(self.company), "role": "staff", "store_ids": [str(self.pool.store_id)],
        }
        with self.assertRaises(HTTPException) as error:
            store.reverse_request(self.db, self.company, transfer["id"], self.source("undo"), self.day)
        self.assertEqual(error.exception.status_code, 403)

    def test_replay_source_identity_is_tenant_wide_and_canonical(self):
        self.open(qty="1", cost="2.0")
        self.assertTrue(self.open(qty="1.000", cost="2.00")["replayed"])
        with self.assertRaises(HTTPException) as error:
            self.open(self.target, qty="1", cost="2")
        self.assertEqual(error.exception.status_code, 409)

    def test_single_reversal_and_opening_reversal_rejected(self):
        opening = self.open()
        with self.assertRaises(HTTPException):
            store.reverse_request(self.db, self.company, opening["id"], self.source("bad"), self.day)
        receipt = store.post_receipt(self.db, self.pool, self.source("receipt"), self.day, "1", "7")
        undo = store.reverse_request(self.db, self.company, receipt["id"], self.source("undo"), self.day)
        self.assertEqual(len(undo["events"]), 1)
        self.assertEqual(store.get_balance(self.db, self.pool)["value"], Decimal("10.00"))

    def test_stricter_isolation_is_rejected_before_lock_or_write(self):
        self.db.isolation = "repeatable read"
        with self.assertRaises(HTTPException):
            self.open()
        self.assertEqual(self.db.events, [])
        self.assertFalse(any("pg_advisory" in sql for sql, _ in self.db.calls))
