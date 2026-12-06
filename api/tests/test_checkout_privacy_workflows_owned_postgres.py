"""Run checkout workflows against the actual 087 grants, without test-side revokes."""
from sqlalchemy import text
import unittest
from uuid import uuid4

import test_borrowing_gl_review_postgres as support
import test_checkout_policy_scope_owned_postgres as checkout
import test_inventory_review_snapshot_owned_postgres as inventory
import test_order_credentials_scope_owned_postgres as orders
import test_payment_credentials_scope_owned_postgres as payments
import test_shipment_credentials_scope_owned_postgres as shipments


class MigratedGrants:
    revision_target = "087_checkout_history_privacy"

    def restrict_order_reads(self):
        with self.engine.connect() as conn:
            assert not conn.execute(text("""select has_column_privilege('tenali_runtime',
                'shop_orders','credentials','select')""")).scalar_one()

    def tearDown(self):
        with self.engine.begin() as conn:
            conn.execute(text("delete from tenant_sessions where company_id=:company"), {"company": self.company})
            conn.execute(text("delete from shopper_sessions where company_id=:company"), {"company": self.company})
        super().tearDown()


class MigratedCheckoutTests(MigratedGrants, checkout.CheckoutPolicyScopeTests):
    pass


class MigratedOrderTests(MigratedGrants, orders.OrderCredentialScopeTests):
    pass


class MigratedPaymentTests(MigratedGrants, payments.PaymentCredentialScopeTests):
    pass


class MigratedShipmentTests(MigratedGrants, shipments.ShipmentCredentialScopeTests):
    pass


@unittest.skipUnless(support.RAW, "Run with run_borrowing_gl_isolated.py")
class MigratedAccountingFenceTests(unittest.TestCase):
    revision_target = "087_checkout_history_privacy"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    setUp = inventory.InventoryReviewSnapshotTests.setUp
    test_reviewed_transfer_deletion_with_runtime_fence = (
        inventory.InventoryReviewSnapshotTests.test_reviewed_transfer_deletion_with_runtime_fence)
    test_runtime_stock_writer_waits_for_review_period_lock = (
        inventory.InventoryReviewSnapshotTests.test_runtime_stock_writer_waits_for_review_period_lock)
    test_direct_runtime_stock_write_does_not_block_other_tenant = (
        inventory.InventoryReviewSnapshotTests.test_direct_runtime_stock_write_does_not_block_other_tenant)

    def test_ai_reviewed_transfer_deletion_keeps_safe_archive_access(self):
        from app.ai.business_writes import apply_action, destructive_preview
        from app.schemas.inventory import StockAdjustment, StockTransferCreate, StockTransferLine
        from app.services.inventory_service import InventoryService

        product = uuid4()
        with self.engine.begin() as conn:
            source = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                  {"company": self.company}).scalar_one()
            target = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock)
                values(:company,'AI','AI target','offline',true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'AI synthetic product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        with self.session() as db:
            service = InventoryService(db, str(self.company))
            service.adjust_stock(str(product), StockAdjustment(direction="IN", quantity=3, store_id=source,
                                 notes="Synthetic stock"), commit=False)
            transfer = service.transfer_stock(StockTransferCreate(from_store_id=source, to_store_id=target,
                notes="Synthetic transfer", lines=[StockTransferLine(product_id=product, quantity=2)]), commit=False)
        values = {"kind": "stock_transfer", "record_id": str(transfer["id"]),
                  "cascade": False, "reason": "Synthetic correction"}
        with self.session() as db:
            preview = destructive_preview(db, str(self.company), "transaction_delete", None, values)
            self.assertTrue(preview["can_delete"])
            apply_action(db, str(self.company), "transaction_delete", None, values, str(uuid4()),
                         preview=preview, confirm_text=preview["confirm_text"])
            archive = db.execute(text("""select payload from tenali_visible_deleted_records
                where company_id=:company and entity_type='stock_transfers' and entity_id=:id"""),
                {"company": self.company, "id": transfer["id"]}).scalar_one()
            self.assertEqual(str(archive["id"]), str(transfer["id"]))
