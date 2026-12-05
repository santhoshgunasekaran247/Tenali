"""Verify scoped checkout policy reads on the pre-ledger application schema."""
from uuid import uuid4
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.orm import Session

import test_checkout_policy_scope_owned_postgres as support
import test_order_credentials_scope_owned_postgres as order_support


class CheckoutPolicyScope069Tests(support.CheckoutPolicyScopeTests):
    revision_target = "069_ai_upload_limit"
    restrict_order_reads = order_support.OrderCredentialScopeTests.restrict_order_reads

    def test_order_confirmation_does_not_require_scoped_credentials(self):
        from app.services import shop_checkout
        from app.services.shop_orders_service import _order

        shopper, order, account = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into shopper_accounts
                (id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Synthetic','test')"""),
                {"id": shopper, "company": self.company, "email": f"{shopper}@example.invalid"})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Synthetic clearing','bank')"""),
                {"id": account, "company": self.company})
            conn.execute(text("update stores set settlement_account_id=:account where id=:store"),
                         {"account": account, "store": self.store})
            conn.execute(text("""insert into shop_orders
                (id,company_id,shopper_id,request_key,request_hash,status,items,address,
                 subtotal_paise,shipping_paise,total_paise,pickup_location,payment_method,
                 store_id,shipping_provider,fulfilment_method,credentials,razorpay_order_id)
                values(:id,:company,:shopper,:key,'test','awaiting_payment','[]','{}',
                       100,0,100,'Test','prepaid',:store,'self','delivery','synthetic ciphertext','order_synthetic')"""),
                {"id": order, "company": self.company, "shopper": shopper, "key": uuid4(), "store": self.store})
        self.restrict_order_reads()
        with self.session() as db:
            result = _order(db, str(self.company), str(order))
            self.assertEqual(result["shopper_id"], shopper)
            self.assertNotIn("credentials", result)
        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
             patch.object(shop_checkout.providers, "captured_payment"), \
             self.session() as db, Session(self.engine) as identity:
            result = shop_checkout.confirm_payment(db, identity, str(self.company), str(order),
                                                   "pay_synthetic", shopper_id=str(shopper))
            self.assertEqual(result["status"], "paid")
            self.assertIsNotNone(result["advance_transaction_id"])
