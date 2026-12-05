"""Exercise the unwired GST planner against three real synthetic purchase documents."""
from datetime import date
from dataclasses import replace
from decimal import Decimal
import os
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import text

import test_three_tenant_gst_review_owned_postgres as support


class ThreeTenantGstPlan091Tests(support.ThreeTenantGstReviewOwnedPostgresTests):
    revision_target = "091_purchase_retry_integrity"

    def test_sales_candidates_match_registered_and_unregistered_invoices(self):
        from app.schemas.billing import InvoiceCreate
        from app.services.billing_service import BillingService
        from app.services.sales_gl_plan import Account, Invoice, Line, Policy, plan_invoice
        from app.services.sales_gst_plan import GstSalesInvoice, GstSalesLine, GstSalesPolicy, plan_service_invoice

        with self.engine.begin() as conn:
            for index, item in enumerate(self.tenants):
                item["registered"] = index != 2
                conn.execute(text("""update companies set gst_registered=:registered,gst_number=:gst,
                    address='Synthetic seller',prices_include_gst=false where id=:company"""),
                    {"company": item["company"], "registered": item["registered"],
                     "gst": "33ABCDE1234F1Z5" if item["registered"] else None})
                item["accounts"] = {}
                for code, kind in (("AR", "asset"), ("REV", "income"), ("CGST", "liability"),
                                   ("SGST", "liability"), ("IGST", "liability")):
                    account_id = uuid4()
                    conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                        values(:id,:company,:code,:code,:kind)"""),
                        {"id": account_id, "company": item["company"], "code": code, "kind": kind})
                    item["accounts"][code] = Account(account_id, item["company"], kind, True)

        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": ""}):
            for index, item in enumerate(self.tenants):
                with self.session(item["company"], item["owner"]) as db:
                    invoice = BillingService(db).create_invoice(str(item["company"]), InvoiceCreate(
                        customer_party_id=item["party"], invoice_date=date(2026, 1, 1),
                        billing_address="Synthetic buyer", place_of_supply="29 - Karnataka" if index == 1
                        else "33 - Tamil Nadu", idempotency_key=str(uuid4()),
                        lines=[{"description": "Synthetic service", "hsn": "9983", "quantity": "1", "rate": "100"}]),
                        commit=False)
                    document = invoice["document_data"]
                    line = document["lines"][0]
                    accounts = item["accounts"]
                    if item["registered"]:
                        policy = GstSalesPolicy(item["company"], accounts["AR"], accounts["REV"], accounts["CGST"],
                                                accounts["SGST"], accounts["IGST"], item["owner"])
                        facts = GstSalesInvoice(
                            UUID(str(invoice["id"])), item["company"], invoice["invoice_date"],
                            Decimal(invoice["subtotal"]), Decimal(invoice["gst_total"]), Decimal(invoice["total"]),
                            Decimal(invoice["amount_received"]), True, invoice["status"], True,
                            (GstSalesLine(Decimal(line["taxable"]), Decimal(line["cgst"]), Decimal(line["sgst"]),
                                          Decimal(line["igst"]), True),))
                        candidate = plan_service_invoice(policy, facts)
                        amounts = {entry.account_id: (entry.debit, entry.credit) for entry in candidate.lines}
                        for component in ("cgst", "sgst", "igst"):
                            value = Decimal(line[component])
                            if value:
                                self.assertEqual(amounts[accounts[component.upper()].id], (Decimal("0"), value))
                            else:
                                self.assertNotIn(accounts[component.upper()].id, amounts)
                        with self.assertRaises(ValueError):
                            plan_service_invoice(replace(policy, company_id=uuid4()), facts)
                    else:
                        self.assertEqual(document["document_title"], "BILL OF SUPPLY")
                        facts = Invoice(UUID(str(invoice["id"])), item["company"], invoice["invoice_date"],
                                        Decimal(invoice["subtotal"]), Decimal(invoice["gst_total"]),
                                        Decimal(invoice["total"]), Decimal(invoice["amount_received"]),
                                        (Line(Decimal(line["taxable"]), Decimal("0"), True),), invoice["status"], True)
                        candidate = plan_invoice(Policy(item["company"], accounts["AR"], accounts["REV"],
                                                        item["owner"], True, True), facts)
                    self.assertEqual(sum(entry.debit for entry in candidate.lines), Decimal(invoice["total"]))
                    self.assertEqual(sum(entry.credit for entry in candidate.lines), Decimal(invoice["total"]))
                    self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)

    def test_candidate_vouchers_match_scoped_purchase_documents(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchase_gst_plan import (
            GstPolicy, GstPurchase, GstReview, ServiceLine, plan_service_purchase,
        )
        from app.services.purchases_service import PurchasesService
        from app.services.sales_gl_plan import Account

        with self.engine.begin() as conn:
            for index, item in enumerate(self.tenants):
                item["registered"] = index != 1
                conn.execute(text("update companies set gst_registered=:registered where id=:company"),
                             {"company": item["company"], "registered": item["registered"]})
                item["accounts"] = {}
                for code, kind in (("AP", "liability"), ("EXP", "expense"), ("CGST", "asset"),
                                   ("SGST", "asset"), ("IGST", "asset")):
                    account_id = uuid4()
                    conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                        values(:id,:company,:code,:code,:kind)"""),
                        {"id": account_id, "company": item["company"], "code": code, "kind": kind})
                    item["accounts"][code] = Account(account_id, item["company"], kind, True)

        with patch.dict(os.environ, {"TENALI_PURCHASE_GST_REVIEW_ENABLED": "true",
                                     "TENALI_PURCHASE_GL_ENABLED": ""}):
            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    purchase = PurchasesService(db).create_purchase(str(item["company"]), PurchaseCreate(
                        vendor_party_id=item["party"], purchase_date=date(2026, 1, 1),
                        receipt_type="SERVICE", gst_review=item["review"], bill_number="SYNTHETIC-SERVICE-1",
                        lines=[{"description": "Synthetic service", "hsn": "9983", "quantity": "1", "rate": "100"}]),
                        commit=False)
                    review = purchase["gst_review"]
                    accounts = item["accounts"]
                    policy = GstPolicy(item["company"], accounts["AP"], accounts["EXP"], accounts["CGST"],
                                       accounts["SGST"], accounts["IGST"], item["owner"])
                    facts = GstPurchase(
                        UUID(str(purchase["id"])), item["company"], purchase["purchase_date"],
                        Decimal(purchase["subtotal"]), Decimal(purchase["gst_total"]), Decimal(purchase["total"]),
                        Decimal(purchase["amount_paid"]), item["registered"], purchase["status"], True,
                        tuple(ServiceLine(Decimal(line["taxable"]), Decimal(line["gst_amount"]), True)
                              for line in purchase["line_items"]),
                        GstReview(review["treatment"], Decimal(review["cgst"]), Decimal(review["sgst"]),
                                  Decimal(review["igst"]), item["owner"]))
                    candidate = plan_service_purchase(policy, facts)
                    self.assertEqual(candidate.source_id, str(purchase["id"]))
                    self.assertEqual(sum(line.debit for line in candidate.lines), Decimal(purchase["total"]))
                    self.assertEqual(sum(line.credit for line in candidate.lines), Decimal(purchase["total"]))
                    amounts = {line.account_id: (line.debit, line.credit) for line in candidate.lines}
                    self.assertEqual(amounts[accounts["AP"].id], (Decimal("0"), Decimal(purchase["total"])))
                    if review["treatment"] == "nonrecoverable_cost":
                        self.assertEqual(amounts[accounts["EXP"].id], (Decimal(purchase["total"]), Decimal("0")))
                        self.assertEqual(len(amounts), 2)
                    else:
                        self.assertEqual(amounts[accounts["EXP"].id], (Decimal(purchase["subtotal"]), Decimal("0")))
                        for component in ("cgst", "sgst", "igst"):
                            value = Decimal(review[component])
                            if value:
                                self.assertEqual(amounts[accounts[component.upper()].id], (value, Decimal("0")))
                            else:
                                self.assertNotIn(accounts[component.upper()].id, amounts)
                    self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
                    other_policy = replace(policy, company_id=self.tenants[(self.tenants.index(item) + 1) % 3]["company"])
                    with self.assertRaises(ValueError):
                        plan_service_purchase(other_policy, facts)
