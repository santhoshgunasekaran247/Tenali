"""Create (or reuse) the sample "tenali-demo" workspace that the tutorial screens are captured from.

Run it only against a local API that is connected to the TEST database. It is safe to re-run:
records are only added when the workspace has no products yet.
"""
from __future__ import annotations

import datetime as dt
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

API = os.environ.get("TENALI_TUTORIAL_API", "http://127.0.0.1:8011").rstrip("/")
WEB = os.environ.get("TENALI_TUTORIAL_WEB", "http://127.0.0.1:5180").rstrip("/")
SLUG = os.environ.get("TENALI_DEMO_SLUG", "tenali-demo")
EMAIL = os.environ.get("TENALI_DEMO_EMAIL", "demo.owner@tenali-test.com")
PASSWORD = os.environ.get("TENALI_DEMO_PASSWORD", "")


class Client:
    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def csrf(self) -> str:
        return next((c.value for c in self.jar if c.name == "tenali_csrf"), "")

    def call(self, method: str, path: str, body=None, tenant: bool = True, ok=(200, 201)):
        headers = {"Origin": API, "Content-Type": "application/json", "Accept": "application/json"}
        if tenant:
            headers["X-Tenant-Slug"] = SLUG
        if self.csrf():
            headers["X-CSRF-Token"] = self.csrf()
        data = json.dumps(body).encode() if body is not None else (b"" if method != "GET" else None)
        request = urllib.request.Request(API + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")
            if error.code in ok:
                return json.loads(detail) if detail else None
            raise RuntimeError(f"{method} {path} -> {error.code}: {detail[:600]}") from None


def sign_in(client: Client) -> None:
    try:
        client.call("POST", "/auth/login", {"email": EMAIL, "password": PASSWORD})
    except RuntimeError as error:
        if "404" in str(error):
            sys.exit(f"Workspace {SLUG} does not exist yet. Run create_demo_workspace.py first.")
        raise
    client.call("GET", "/auth/session")

HSN = {"7323": ("Steel kitchen and household articles", 12), "7419": ("Brass and copper household articles", 12),
       "6302": ("Bed, bath and kitchen linen", 12), "4602": ("Bamboo and cane basketwork", 12),
       "6912": ("Ceramic tableware", 12), "6304": ("Furnishing articles", 12)}
PRODUCTS = [
    # name, selling price, purchase rate, reorder level, best seller, HSN
    ("Steel water bottle 1 L", 449, 260, 10, True, "7323"),
    ("Brass diya (pair)", 349, 190, 8, True, "7419"),
    ("Cotton bath towel", 399, 220, 12, False, "6302"),
    ("Copper tumbler set of 2", 899, 540, 6, True, "7419"),
    ("Bamboo storage basket", 549, 300, 5, False, "4602"),
    ("Ceramic coffee mug", 249, 120, 15, False, "6912"),
    ("Handloom table runner", 699, 380, 4, False, "6304"),
    ("Stainless steel lunch box", 599, 350, 8, True, "7323"),
]
CUSTOMERS = ["Priya Raman", "Kavitha Stores", "Arjun Traders"]
SUPPLIERS = ["Sri Balaji Wholesale", "Chennai Steel Mart"]


def items(response):
    return response.get("items", response) if isinstance(response, dict) else response


def key() -> str:
    return str(uuid.uuid4())


def open_books(client: Client) -> None:
    steps = {"open": "/company/books/open", "prepare": "/company/books/prepare", "finish": "/company/books/finish"}
    for _ in range(4):
        status = client.call("GET", "/company/books")
        if status.get("books_on"):
            print("Books are on")
            return
        step = status.get("next_step")
        if step == "start_from_today":
            # Opening balances already exist, so the books start from today with those balances.
            client.call("GET", "/company/books/start-preview")
            client.call("POST", "/company/books/start", {"confirmation": "START MY BOOKS FROM TODAY"})
            continue
        if step not in steps:
            sys.exit(f"Open the books in the app first (next step: {step}).")
        client.call("POST", steps[step])
    sys.exit("The books did not switch on")


def account(client: Client, kind: str, nickname: str, store_id=None, opening=0, company=False):
    """Find a money account by its name (stores get a cash drawer, card machine and UPI account automatically)."""
    for row in items(client.call("GET", "/accounts")):
        if row.get("nickname") == nickname:
            return row
    return client.call("POST", "/accounts", {"nickname": nickname, "account_type": kind, "store_id": store_id,
                                              "opening_balance": opening, "is_company_account": company})


def line(product: dict, quantity: int, rate, gst: int = 0) -> dict:
    return {"product_id": product["id"], "description": product["name"], "hsn": product.get("hsn_code") or "",
            "quantity": quantity, "rate": rate, "gst_rate": gst, "price_includes_gst": False}


COMPANY_FIELDS = ("company_name", "nickname", "address", "gst_number", "gst_registered", "whatsapp_number",
                  "udyam_number", "phone", "email", "website", "logo_url", "social_links", "invoice_settings",
                  "site_theme", "storefront_template", "storefront_content", "storefront_enabled",
                  "workflow_guidance_enabled")


def ensure_company_address(client: Client) -> None:
    company = client.call("GET", "/company")
    if company.get("address") and (company.get("gst_number") or not company.get("gst_registered")):
        return
    body = {name: company.get(name) for name in COMPANY_FIELDS if company.get(name) is not None}
    body.update({"address": "12, Usman Road, T. Nagar, Chennai, Tamil Nadu 600017", "phone": "+91 98400 12345",
                 # A small shop below the GST threshold issues Bills of Supply, so no GSTIN is needed.
                 "gst_registered": bool(company.get("gst_number"))})
    client.call("PUT", "/company", body)


def sell(client: Client, defaults: dict, store, customer, lines, *, paid: bool, account_id=None, mode=None, received=None):
    total = sum(entry["quantity"] * entry["rate"] for entry in lines)
    body = {"idempotency_key": key(), "store_id": store, "stock_store_id": store, "customer_party_id": customer["id"],
            "invoice_date": dt.date.today().isoformat(), "subtotal": total, "gst_total": 0, "total": total,
            "lines": lines, "amount_received": total if paid else (received or 0),
            "auto_create_receivable": not paid, "place_of_supply": "33 - Tamil Nadu",
            "billing_address": customer.get("address") or "Chennai, Tamil Nadu"}
    if paid or received:
        body.update({"payment_mode": mode, "account_id": account_id})
    if not paid:
        body["due_date"] = (dt.date.today() + dt.timedelta(days=15)).isoformat()
    # Same ledger posting the Billing screen uses once the books are on.
    return client.call("POST", "/general-ledger/product-sales", {
        "invoice": body, "mapping_id": defaults["mapping_id"], "inventory_account_id": defaults["inventory_account_id"],
        "cogs_account_id": defaults["cogs_account_id"], "confirmation": "POST SALE AND ISSUE GOODS"})


def main() -> None:
    host = urllib.parse.urlparse(API).hostname
    if host not in {"127.0.0.1", "localhost"}:
        sys.exit("Refusing to seed: point TENALI_TUTORIAL_API at a local API that uses the TEST database.")
    if len(PASSWORD) < 12:
        sys.exit("Set TENALI_DEMO_PASSWORD (12+ characters) for the demo owner account.")
    client = Client()
    sign_in(client)
    stores = items(client.call("GET", "/stores"))
    main_store = next(store for store in stores if store.get("is_default"))["id"]
    if not any(store.get("code") == "ANNA" for store in stores):
        client.call("POST", "/stores", {"code": "ANNA", "name": "Anna Nagar branch", "kind": "offline", "state_code": "33"})
    open_books(client)
    bank = account(client, "bank", "HDFC current account", company=True)
    if not any(row.get("category") == "capital" for row in items(client.call("GET", "/accounts/transactions"))):
        # Same as Setup > "Money put in by the owner": the owner starts the shop bank account with capital.
        capital = next(row["id"] for row in client.call("GET", "/company/books")["standard_ledgers"]
                       if row.get("code") == "CAPITAL")
        client.call("POST", "/accounts/transactions", {
            "to_account_id": bank["id"], "amount": 250000, "category": "capital",
            "description": "Owner's money put into the business", "transaction_date": dt.date.today().isoformat(),
            "counterpart_ledger_account_id": capital})
    cash = account(client, "cash", "Main store cash drawer", store_id=main_store)
    upi = account(client, "bank", "Main store UPI", store_id=main_store)

    known = {row.get("code") for row in items(client.call("GET", "/masters/hsn"))}
    for code, (description, rate) in HSN.items():
        if code not in known:
            client.call("POST", "/masters/hsn", {"code": code, "description": description, "gst_rate": rate, "is_active": True})
    existing = {row["name"]: row for row in items(client.call("GET", "/inventory/products?page_size=100"))}
    products = {}
    for name, price, _cost, reorder, best, hsn in PRODUCTS:
        products[name] = existing.get(name) or client.call("POST", "/inventory/products", {
            "name": name, "item_name": name, "selling_price": price, "reorder_level": reorder, "reorder_target": reorder * 3,
            "hsn_code": hsn,
            "reorder_enabled": True, "best_seller": best, "catalog_visible": True, "is_active": True})
    existing = {row["legal_name"]: row for row in items(client.call("GET", "/parties?page_size=100"))}
    parties = {}
    for kind, names in (("customer", CUSTOMERS), ("vendor", SUPPLIERS)):
        for name in names:
            parties[name] = existing.get(name) or client.call(
                "POST", "/parties", {"party_type": kind, "legal_name": name, "phone": "9840000000"})

    bought = {str(row.get("vendor_party_id")) for row in items(client.call("GET", "/purchases?page_size=100"))}

    def buy(supplier, rows, paid: bool):
        if str(parties[supplier]["id"]) in bought:
            return None
        client.call("POST", "/inventory/products/vendor-mappings", {
            "vendor_id": parties[supplier]["id"], "product_ids": [products[name]["id"] for name, _q, _c in rows]})
        lines = [line(products[name], quantity, cost, 12) for name, quantity, cost in rows]
        subtotal = sum(entry["quantity"] * entry["rate"] for entry in lines)
        half = round(subtotal * 0.06, 2)
        total = round(subtotal + 2 * half, 2)
        purchase = {
            "idempotency_key": key(), "store_id": main_store, "vendor_party_id": parties[supplier]["id"],
            "purchase_date": dt.date.today().isoformat(), "bill_number": f"SB-{uuid.uuid4().hex[:5].upper()}",
            "subtotal": subtotal, "gst_total": 2 * half, "total": total, "amount_paid": total if paid else 0,
            "payment_mode": "bank_transfer" if paid else None, "account_id": bank["id"] if paid else None,
            "due_date": (dt.date.today() + dt.timedelta(days=30)).isoformat(),
            "receipt_type": "PRODUCT", "received_now": True, "lines": lines,
            "gst_review": {"treatment": "nonrecoverable_cost", "cgst": f"{half:.2f}", "sgst": f"{half:.2f}", "igst": "0"}}
        # With the books on, goods purchases are posted to the ledger exactly as the Purchases screen does.
        return client.call("POST", "/general-ledger/product-purchases", {
            "purchase": purchase, "payable_account_id": None, "inventory_account_id": None, "cgst_account_id": None,
            "sgst_account_id": None, "igst_account_id": None, "confirmation": "POST PURCHASE AND RECEIVE GOODS"})

    costs = {row[0]: row[2] for row in PRODUCTS}
    buy("Sri Balaji Wholesale", [(n, q, costs[n]) for n, q in [
        ("Brass diya (pair)", 30), ("Cotton bath towel", 40), ("Bamboo storage basket", 4),
        ("Ceramic coffee mug", 60), ("Handloom table runner", 15)]], paid=False)
    steel = [(n, q, costs[n]) for n, q in [("Steel water bottle 1 L", 50), ("Copper tumbler set of 2", 20),
                                          ("Stainless steel lunch box", 7)]]
    buy("Chennai Steel Mart", steel, paid=False)
    print("Bought stock from two suppliers")
    ensure_company_address(client)
    if items(client.call("GET", "/billing/invoices?page_size=1")):
        print("Sales already recorded; the demo workspace is ready.")
        return

    defaults = (client.call("GET", "/general-ledger/product-sales/defaults") or {}).get("defaults")
    if not defaults:
        sys.exit("Sales defaults are not ready. Finish Accounting > Setup in the demo workspace, then re-run.")
    price = {row[0]: row[1] for row in PRODUCTS}
    sale = lambda name, quantity: line(products[name], quantity, price[name])
    sell(client, defaults, main_store, parties["Priya Raman"], [sale("Steel water bottle 1 L", 2), sale("Brass diya (pair)", 3)], paid=True,
         account_id=cash["id"], mode="cash")
    sell(client, defaults, main_store, parties["Priya Raman"], [sale("Copper tumbler set of 2", 1), sale("Ceramic coffee mug", 4)],
         paid=True, account_id=upi["id"], mode="upi")
    sell(client, defaults, main_store, parties["Kavitha Stores"], [sale("Cotton bath towel", 12), sale("Ceramic coffee mug", 20)],
         paid=False)
    credit = sell(client, defaults, main_store, parties["Arjun Traders"], [sale("Steel water bottle 1 L", 10),
                                                                 sale("Stainless steel lunch box", 4)], paid=False)
    sell(client, defaults, main_store, parties["Priya Raman"], [sale("Handloom table runner", 2)], paid=True,
         account_id=upi["id"], mode="upi")
    sell(client, defaults, main_store, parties["Kavitha Stores"], [sale("Cotton bath towel", 20),
                                                                   sale("Steel water bottle 1 L", 15)],
         paid=True, account_id=bank["id"], mode="bank_transfer")
    print("Recorded six sales")

    ledgers = [row for row in items(client.call("GET", "/accounts/cash-gl/counterparts"))
               if row.get("account_type") == "expense"]
    def ledger(*words):
        found = next((row for word in words for row in ledgers if word in str(row.get("name", "")).lower()),
                     ledgers[0])
        review = client.call("GET", "/accounts/expense-gl/review")
        if not any(str(row["ledger_account_id"]) == str(found["id"]) for row in review.get("category_approvals", [])):
            reviewed = client.call("POST", "/accounts/expense-gl/review/categories", {
                "category": found["name"], "ledger_account_id": found["id"],
                "notes": "Approved for the tutorial demo shop"})
            client.call("POST", "/accounts/expense-gl/review/approvals", {"review_id": reviewed["id"]})
        return found["id"]
    client.call("POST", "/accounts/business-payments", {"idempotency_key": key(), "from_account_id": bank["id"],
                "amount": 8000, "purpose": "expense", "payment_mode": "bank_transfer",
                "notes": "Shop rent for this month", "expense_ledger_account_id": ledger("rent")})
    client.call("POST", "/accounts/business-payments", {"idempotency_key": key(), "from_account_id": cash["id"],
                "amount": 350, "purpose": "expense", "payment_mode": "cash",
                "notes": "Tea and snacks for staff", "expense_ledger_account_id": ledger("staff", "general", "office")})
    receivable = next((row for row in items(client.call("GET", "/collections/receivables"))
                       if str(row.get("invoice_id")) == str(credit.get("id"))), None)
    if receivable:
        client.call("POST", f"/collections/receivables/{receivable['id']}/payments", {
            "amount": 2000, "account_id": upi["id"], "payment_mode": "upi", "idempotency_key": key()})
    print("Recorded expenses and a customer payment. The demo workspace is ready.")


if __name__ == "__main__":
    main()
