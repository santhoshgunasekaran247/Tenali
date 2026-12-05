import unittest
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, localcontext
from uuid import uuid4

from app.services import inventory_valuation as valuation


class InventoryValuationTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 1, 1)
        self.pool = valuation.Pool(uuid4(), uuid4(), uuid4(), uuid4())

    def test_pool_requires_uuid_identities(self):
        company, store, product = uuid4(), uuid4(), uuid4()
        for values in (
            ("company", store, product, None),
            (company, "store", product, None),
            (company, store, "product", None),
            (company, store, product, "variant"),
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                valuation.Pool(*values)

    def open(self, qty="0", value="0", pool=None):
        return valuation.opening(valuation.empty(pool or self.pool), uuid4(), self.day, qty, value)

    def test_weighted_average_and_final_drain_conserve_money(self):
        state = self.open("3", "10.00").after
        state = valuation.receipt(state, uuid4(), self.day, "2", "7.00").after
        first = valuation.issue(state, uuid4(), self.day, "1")
        self.assertEqual(first.value, Decimal("3.40"))
        rest = valuation.issue(first.after, uuid4(), self.day, "4")
        self.assertEqual(rest.value, Decimal("13.60"))
        self.assertEqual(rest.after.quantity, Decimal("0.000"))
        self.assertEqual(rest.after.value, Decimal("0.00"))

    def test_rounding_residual_goes_to_last_issue(self):
        state = self.open("3", "1.00").after
        one = valuation.issue(state, uuid4(), self.day, "1")
        two = valuation.issue(one.after, uuid4(), self.day, "1")
        three = valuation.issue(two.after, uuid4(), self.day, "1")
        self.assertEqual([one.value, two.value, three.value],
                         [Decimal("0.33"), Decimal("0.34"), Decimal("0.33")])

    def test_explicit_cost_precision_and_opening_required(self):
        state = valuation.empty(self.pool)
        with self.assertRaises(ValueError):
            valuation.receipt(state, uuid4(), self.day, "1", "3.00")
        for cost in (None, float(3), "NaN", "-1", "1.001", "1000000000000"):
            with self.subTest(cost=cost), self.assertRaises(ValueError):
                self.open("1", cost)
        for qty in ("0.0001", "-1", "100000000000", float(1)):
            with self.subTest(qty=qty), self.assertRaises(ValueError):
                self.open(qty, "0")
        with self.assertRaises(ValueError):
            self.open("0", "1")
        self.assertEqual(self.open("1", "0").after.value, Decimal("0.00"))

    def test_reject_backdating_reopening_negative_stock_and_invalid_date(self):
        state = self.open("2", "9").after
        for operation in (
            lambda: valuation.opening(state, uuid4(), self.day, "0", "0"),
            lambda: valuation.receipt(state, uuid4(), date(2025, 12, 31), "1", "2"),
            lambda: valuation.issue(state, uuid4(), self.day, "3"),
            lambda: valuation.issue(state, uuid4(), self.day, "0"),
            lambda: valuation.issue(state, uuid4(), datetime(2026, 1, 1), "1"),
        ):
            with self.assertRaises(ValueError):
                operation()

    def test_transfer_conserves_cost_and_isolated_pools(self):
        source = self.open("3", "10").after
        target_pool = valuation.Pool(self.pool.company_id, uuid4(), self.pool.product_id, self.pool.variant_id)
        target = self.open("2", "8", target_pool).after
        outgoing, incoming = valuation.transfer(source, target, uuid4(), uuid4(), self.day, "1")
        self.assertEqual(outgoing.value, Decimal("3.33"))
        self.assertEqual(incoming.value, outgoing.value)
        self.assertEqual(incoming.after.value + outgoing.after.value, Decimal("18.00"))
        other = self.open("0", "0", valuation.Pool(uuid4(), uuid4(), self.pool.product_id, self.pool.variant_id)).after
        with self.assertRaises(ValueError):
            valuation.transfer(source, other, uuid4(), uuid4(), self.day, "1")
        with self.assertRaises(ValueError):
            valuation.transfer(source, source, uuid4(), uuid4(), self.day, "1")

    def test_reversal_requires_latest_exact_event_and_restores_cost(self):
        initial = self.open("3", "10").after
        issued = valuation.issue(initial, uuid4(), self.day, "1")
        undone = valuation.reverse(issued.after, issued, uuid4(), self.day)
        self.assertEqual((undone.after.quantity, undone.after.value),
                         (initial.quantity, initial.value))
        self.assertEqual(undone.reversal_of, issued.id)
        later = valuation.receipt(issued.after, uuid4(), self.day, "1", "10")
        with self.assertRaises(ValueError):
            valuation.reverse(later.after, issued, uuid4(), self.day)
        with self.assertRaises(ValueError):
            valuation.reverse(undone.after, undone, uuid4(), self.day)
        with self.assertRaises(ValueError):
            valuation.reverse(initial, self.open(), uuid4(), self.day)

    def test_reversal_rejects_malformed_or_unsupported_event_evidence(self):
        initial = self.open("3", "10").after
        issued = valuation.issue(initial, uuid4(), self.day, "1")
        foreign_pool = valuation.Pool(
            self.pool.company_id, uuid4(), self.pool.product_id, self.pool.variant_id,
        )
        malformed = (
            replace(issued, kind="MANUAL_ADJUSTMENT"),
            replace(issued, kind=[]),
            replace(issued, quantity=Decimal("2.000")),
            replace(issued, before=replace(issued.before, last_event_id=issued.id)),
            replace(issued, before=valuation.Balance(
                foreign_pool, initial.quantity, initial.value, initial.last_date, initial.last_event_id,
            )),
            replace(issued, after=replace(issued.after, last_event_id=uuid4())),
        )
        for event in malformed:
            with self.subTest(event=event), self.assertRaises(ValueError):
                valuation.reverse(issued.after, event, uuid4(), self.day)

    def test_independent_of_global_decimal_precision(self):
        with localcontext() as ctx:
            ctx.prec = 4
            state = self.open("10000", "10000").after
            event = valuation.receipt(state, uuid4(), self.day, "1", "1")
            self.assertEqual(event.after.value, Decimal("10001.00"))
            self.assertEqual(valuation.issue(event.after, uuid4(), self.day, "1").value, Decimal("1.00"))
