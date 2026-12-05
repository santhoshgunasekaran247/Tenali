"""Transfer valuation integration tests on an owned disposable PostgreSQL cluster."""
import json
import os
import unittest
from decimal import Decimal
from uuid import uuid4
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_099_inventory_writer_fence_owned_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryTransferValuationOwnedPostgresTests(unittest.TestCase):
    revision_target = "102_test_inventory_transfer"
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

    def setUp(self):
        support.InventoryWriterFenceTests.setUp(self)
        from app.services import general_ledger, inventory_valuation as math
        from app.services import inventory_valuation_store as valuation

        self.math = math
        self.valuation = valuation
        self.source_store, self.product_id = self.product()
        self.target_store = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores
                (id,company_id,code,name,kind,holds_stock,is_default)
                values(:id,:company,'TRG','Valuation target','warehouse',true,false)"""),
                {"id": self.target_store, "company": self.company})

        with self.session() as db:
            self.day = db.execute(text("select current_date")).scalar_one()
            db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,3)"""),
                {"company": self.company, "store": self.source_store, "product": self.product_id})
            for store, quantity, cost, label in (
                (self.source_store, "3", "10", "source"),
                (self.target_store, "0", "0", "target"),
            ):
                self.valuation.post_opening(
                    db,
                    self.math.Pool(self.company, store, self.product_id),
                    self.valuation.Source("transfer-test-opening", str(self.product_id), label),
                    self.day,
                    quantity,
                    cost,
                )
            general_ledger.post_voucher(db, self.company, self._opening_voucher())
            review_id = self.create_review(db, "10")

        self.allowlist()
        with self.engine.begin() as conn:
            self.fence(conn, review_id)

    def _opening_voucher(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate

        return VoucherCreate(
            voucher_date=self.day,
            description="Reviewed inventory opening",
            source_type="test_inventory_transfer_opening",
            source_id=str(uuid4()),
            lines=[
                LedgerLine(account_id=self.asset, debit="10"),
                LedgerLine(account_id=self.liability, credit="10"),
            ],
        )

    def _payload(self, *, key="inventory-transfer-test", quantity="1"):
        from app.schemas.inventory import StockTransferCreate, StockTransferLine

        return StockTransferCreate(
            idempotency_key=key,
            from_store_id=self.source_store,
            to_store_id=self.target_store,
            transfer_date=self.day,
            notes="Owned test inventory transfer",
            lines=[StockTransferLine(product_id=self.product_id, quantity=quantity)],
        )

    def _service(self, db):
        from app.services.inventory_service import InventoryService

        return InventoryService(db, str(self.company))

    def _stock(self, store):
        with self.engine.connect() as conn:
            return conn.execute(text("""select coalesce(sum(quantity),0) from stock_balances
                where company_id=:company and store_id=:store and product_id=:product
                  and variant_id is null"""),
                {"company": self.company, "store": store, "product": self.product_id}).scalar_one()

    def _value(self, db, store):
        balance = self.valuation.get_balance(
            db, self.math.Pool(self.company, store, self.product_id))
        return balance["quantity"], balance["value"]

    def test_transfer_commits_matching_stock_and_valuation_while_gl_is_neutral(self):
        from app.services.inventory_valuation_transfer import transfer_for_company

        with self.session() as db:
            result = transfer_for_company(self._service(db), self._payload())
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("2"), Decimal("6.67")))
            self.assertEqual(self._value(db, self.target_store), (Decimal("1"), Decimal("3.33")))
            events = db.execute(text("""select e.kind,e.value from inventory_valuation_events e
                join inventory_valuation_requests r on r.company_id=e.company_id and r.id=e.request_id
                where r.company_id=:company and r.source_type='stock_transfer'
                  and r.source_id=:transfer"""),
                {"company": self.company, "transfer": str(result["id"])}).all()
            self.assertEqual({(kind, value) for kind, value in events},
                             {("ISSUE", Decimal("3.33")), ("RECEIPT", Decimal("3.33"))})
            ledger_value = db.execute(text("""select coalesce(sum(l.debit-l.credit),0)
                from gl_lines l join gl_vouchers v
                  on v.company_id=l.company_id and v.id=l.voucher_id
                where l.company_id=:company and l.account_id=:account and v.posted"""),
                {"company": self.company, "account": self.asset}).scalar_one()
            self.assertEqual(ledger_value, Decimal("10"))
        self.assertEqual((self._stock(self.source_store), self._stock(self.target_store)),
                         (Decimal("2"), Decimal("1")))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from test_inventory_transfer_authorizations
                where company_id=:company and transfer_id=:transfer"""),
                {"company": self.company, "transfer": result["id"]}).scalar_one(), 1)

    def test_exact_reversal_restores_both_pools_and_links_original_value(self):
        from app.services.inventory_valuation_transfer import (
            reverse_transfer_for_company,
            transfer_for_company,
        )

        with self.session() as db:
            original = transfer_for_company(self._service(db), self._payload())
        with self.session() as db:
            reversal = reverse_transfer_for_company(self._service(db), str(original["id"]), "Correction")
            self.assertEqual(str(reversal["reversal_of_transfer_id"]), str(original["id"]))
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("3"), Decimal("10.00")))
            self.assertEqual(self._value(db, self.target_store), (Decimal("0"), Decimal("0.00")))
            original_events = db.execute(text("""select e.id,e.value from inventory_valuation_events e
                join inventory_valuation_requests r on r.company_id=e.company_id and r.id=e.request_id
                where r.company_id=:company and r.source_type='stock_transfer'
                  and r.source_id=:transfer"""),
                {"company": self.company, "transfer": str(original["id"])}).all()
            reversal_events = db.execute(text("""select e.reversal_of,e.value
                from inventory_valuation_events e
                join inventory_valuation_requests r on r.company_id=e.company_id and r.id=e.request_id
                where r.company_id=:company and r.source_type='stock_transfer_reversal'
                  and r.source_id=:reversal"""),
                {"company": self.company, "reversal": str(reversal["id"])}).all()
            self.assertEqual({(str(event_id), value) for event_id, value in original_events},
                             {(str(original_id), value) for original_id, value in reversal_events})
        self.assertEqual((self._stock(self.source_store), self._stock(self.target_store)),
                         (Decimal("3"), Decimal("0")))
        with self.session() as db:
            with self.assertRaises(HTTPException):
                reverse_transfer_for_company(self._service(db), str(original["id"]), "Again")

    def test_unintegrated_stock_writer_is_blocked_for_fenced_test_tenant(self):
        from app.schemas.inventory import StockAdjustment

        payload = self._payload(key="unintegrated-stock-write")
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                self._service(db).transfer_stock(payload, commit=False)
            with self.assertRaises(DBAPIError), db.begin_nested():
                self._service(db).adjust_stock(
                    str(self.product_id),
                    StockAdjustment(
                        direction="IN", quantity="1", notes="Unintegrated writer",
                        store_id=self.source_store,
                    ),
                    commit=False,
                )
        self.assertEqual((self._stock(self.source_store), self._stock(self.target_store)),
                         (Decimal("3"), Decimal("0")))

    def test_database_authorization_alone_cannot_commit_unvalued_stock_changes(self):
        transfer_id = uuid4()
        lines = [{"product_id": str(self.product_id), "variant_id": None, "quantity": "1.000"}]
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""insert into stock_transfers
                    (id,company_id,from_store_id,to_store_id,transfer_date,notes,lines)
                    values(:id,:company,:source,:target,:day,'Orphan transfer',cast(:lines as jsonb))"""),
                    {"id": transfer_id, "company": self.company, "source": self.source_store,
                     "target": self.target_store, "day": self.day, "lines": json.dumps(lines)})
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""insert into stock_transfers
                    (id,company_id,from_store_id,to_store_id,transfer_date,notes,lines)
                    values(:id,:company,:source,:target,:day,'Direct database attempt',cast(:lines as jsonb))"""),
                    {"id": transfer_id, "company": self.company, "source": self.source_store,
                     "target": self.target_store, "day": self.day, "lines": json.dumps(lines)})
                db.execute(text("select test_inventory_authorize_transfer(:company,:transfer)"),
                           {"company": self.company, "transfer": transfer_id})
                db.execute(text("""update stock_balances set quantity=quantity-1
                    where company_id=:company and store_id=:store and product_id=:product
                      and variant_id is null"""),
                    {"company": self.company, "store": self.source_store, "product": self.product_id})
                db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                    values(:company,:store,:product,1)"""),
                    {"company": self.company, "store": self.target_store, "product": self.product_id})
                db.execute(text("""insert into stock_movements
                    (company_id,store_id,product_id,movement_type,quantity,notes,reference_type,reference_id)
                    values(:company,:source,:product,'TRANSFER_OUT',1,'Direct attempt','stock_transfer',:transfer),
                          (:company,:target,:product,'TRANSFER_IN',1,'Direct attempt','stock_transfer',:transfer)"""),
                    {"company": self.company, "source": self.source_store, "target": self.target_store,
                     "product": self.product_id, "transfer": transfer_id})
        self.assertEqual((self._stock(self.source_store), self._stock(self.target_store)),
                         (Decimal("3"), Decimal("0")))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from stock_transfers
                where company_id=:company and id=:transfer"""),
                {"company": self.company, "transfer": transfer_id}).scalar_one(), 0)

    def test_valuation_failure_rolls_back_operational_transfer(self):
        from app.services.inventory_valuation_transfer import transfer_for_company

        with self.session() as db:
            with patch("app.services.inventory_valuation_transfer.valuation.post_transfer",
                       side_effect=RuntimeError("injected valuation failure")):
                with self.assertRaisesRegex(RuntimeError, "injected valuation failure"):
                    transfer_for_company(self._service(db), self._payload())
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (Decimal("3"), Decimal("10.00")))
            self.assertEqual(self._value(db, self.target_store), (Decimal("0"), Decimal("0.00")))
            self.assertEqual(db.execute(text("select count(*) from stock_transfers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from stock_movements where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def test_reversal_rejects_stock_drift_without_mutation(self):
        from app.services.inventory_valuation_transfer import (
            reverse_transfer_for_company,
            transfer_for_company,
        )

        with self.session() as db:
            original = transfer_for_company(self._service(db), self._payload())
        with self.engine.begin() as conn:
            conn.execute(text("""update stock_balances set quantity=quantity+1
                where company_id=:company and store_id=:store and product_id=:product
                  and variant_id is null"""),
                {"company": self.company, "store": self.source_store, "product": self.product_id})
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                reverse_transfer_for_company(self._service(db), str(original["id"]), "Stale correction")
            self.assertIn("reconcile", error.exception.detail.lower())
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from stock_transfers
                where company_id=:company and reversal_of_transfer_id=:transfer"""),
                {"company": self.company, "transfer": original["id"]}).scalar_one(), 0)


if __name__ == "__main__":
    unittest.main()
