"""Open a company's books from Company setup, or start them from today for a company that already trades."""
import os
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.general_ledger import LedgerAccountCreate, LedgerLine, VoucherCreate
from app.services import books_access, cash_gl, general_ledger
from app.services.reviewer_session_proof import authorize_scoped_reviewer

ZERO = Decimal("0")
CENT = Decimal("0.01")
START_CONFIRMATION = "START MY BOOKS FROM TODAY"

# (code, plain-English name, type, group). Codes are stable; existing ledgers with the same code are reused.
STANDARD_LEDGERS = (
    ("CAPITAL", "Owner's capital (money the owners put in)", "equity", "capital_account"),
    ("OPENING-BALANCES", "Opening balances (money already in accounts at start)", "equity", "capital_account"),
    ("SALES", "Sales of goods", "income", "sales_accounts"),
    ("SERVICE-INCOME", "Service income", "income", "direct_incomes"),
    ("INTEREST-RECEIVED", "Interest received on loans we gave", "income", "indirect_incomes"),
    ("INVENTORY", "Stock in hand (goods for sale)", "asset", "stock_in_hand"),
    ("CUSTOMERS-OWE", "Customers who owe us", "asset", "sundry_debtors"),
    ("OLD-CUSTOMER-DUES", "Customer dues from before the books started", "asset", "sundry_debtors"),
    ("FURNITURE", "Furniture, fittings and equipment", "asset", "fixed_assets"),
    ("GST-IN-CGST", "GST we paid on purchases - CGST", "asset", "tax_receivable"),
    ("GST-IN-SGST", "GST we paid on purchases - SGST", "asset", "tax_receivable"),
    ("GST-IN-IGST", "GST we paid on purchases - IGST", "asset", "tax_receivable"),
    ("SUPPLIERS-OWED", "Suppliers we owe", "liability", "sundry_creditors"),
    ("OLD-SUPPLIER-DUES", "Supplier dues from before the books started", "liability", "sundry_creditors"),
    ("GST-OUT-CGST", "GST collected on sales - CGST", "liability", "duties_and_taxes"),
    ("GST-OUT-SGST", "GST collected on sales - SGST", "liability", "duties_and_taxes"),
    ("GST-OUT-IGST", "GST collected on sales - IGST", "liability", "duties_and_taxes"),
    ("COGS", "Cost of goods sold", "expense", "direct_expenses"),
    ("INTEREST-PAID", "Interest paid on loans we took", "expense", "indirect_expenses"),
    ("BANK-CHARGES", "Bank charges", "expense", "indirect_expenses"),
    ("RENT", "Rent", "expense", "indirect_expenses"),
    ("SALARIES", "Salaries and wages", "expense", "indirect_expenses"),
    ("ELECTRICITY", "Electricity and water", "expense", "indirect_expenses"),
    ("OFFICE-EXPENSES", "Office expenses", "expense", "indirect_expenses"),
    ("STORE-EXPENSES", "Store running expenses", "expense", "indirect_expenses"),
)
# Everyday spending heads that become business-payment choices once the books are on.
EXPENSE_HEADS = (("Rent", "RENT"), ("Salaries and wages", "SALARIES"), ("Electricity and water", "ELECTRICITY"),
                 ("Office expenses", "OFFICE-EXPENSES"), ("Store running expenses", "STORE-EXPENSES"))

HISTORY_SQL = """
    select exists(select 1 from account_transactions where company_id=:company)
        or exists(select 1 from invoices where company_id=:company)
        or exists(select 1 from purchases where company_id=:company)
        or exists(select 1 from stock_movements where company_id=:company)
        or exists(select 1 from stock_balances where company_id=:company and quantity<>0)
        or exists(select 1 from borrowings where company_id=:company)
        or exists(select 1 from receivables where company_id=:company)
        or exists(select 1 from expenses where company_id=:company)
        or exists(select 1 from accounts where company_id=:company and opening_balance<>0)
"""


def self_serve_enabled() -> bool:
    return os.getenv("TENALI_BOOKS_SELF_SERVE_ENABLED", "").strip().lower() == "true"


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() == "true"


def _identity(db) -> tuple[str, UUID]:
    if not self_serve_enabled() or not cash_gl.available():
        raise HTTPException(404, "Opening the books from Company setup is not available on this server")
    context = db.info.get("tenant_context") or {}
    if context.get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only the workspace owner or an administrator can open the books")
    try:
        company, actor = str(UUID(str(context.get("company_id")))), UUID(str(context.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Workspace identity is required") from None
    if not platform_allowed(db, company) and not _company(db, company)["cash_gl_active"]:
        raise HTTPException(403, "The books are not available for this workspace yet. Use Request the books in "
                                 "Company Setup → First-day setup to ask the Tenali team.")
    authorize_scoped_reviewer(db, UUID(company), actor)
    return company, actor


def _company(db, company: str) -> dict:
    return dict(db.execute(text("""select cash_gl_active,borrowing_gl_active,books_self_serve_at,
        books_started_at,books_start_date from companies where id=:company"""),
        {"company": company}).mappings().one())


def _ledgers(db, company: str) -> dict[str, str]:
    rows = db.execute(text("select code,id from gl_accounts where company_id=:company and code = any(:codes)"),
                      {"company": company, "codes": [row[0] for row in STANDARD_LEDGERS]}).all()
    return {code: str(identity) for code, identity in rows}


def ensure_ledgers(db, company: str) -> dict[str, str]:
    found = _ledgers(db, company)
    for code, name, kind, group in STANDARD_LEDGERS:
        if code not in found:
            found[code] = str(general_ledger.create_account(db, company, LedgerAccountCreate(
                code=code, name=name, account_type=kind, account_group=group))["id"])
    return found


def _enrol(db, company: str) -> None:
    db.execute(text("select public.books_self_serve_enrol(:company)"), {"company": company})
    books_access.forget(db, company)


def _money_accounts(db, company: str) -> list[dict]:
    rows = db.execute(text("""
        select a.id,a.nickname,a.account_type,a.payment_channel,a.store_id,s.name as store_name,
               a.is_company_account,a.holder_name,a.opening_balance,m.ledger_account_id,g.code as ledger_code,
               g.name as ledger_name,
               a.opening_balance
                 + coalesce((select sum(t.amount) from account_transactions t
                             where t.company_id=a.company_id and t.to_account_id=a.id),0)
                 - coalesce((select sum(t.amount) from account_transactions t
                             where t.company_id=a.company_id and t.from_account_id=a.id),0) as balance,
               exists(select 1 from account_transactions t where t.company_id=a.company_id
                      and (t.from_account_id=a.id or t.to_account_id=a.id)) as has_activity
        from accounts a
        left join stores s on s.company_id=a.company_id and s.id=a.store_id
        left join cash_gl_mappings m on m.company_id=a.company_id and m.account_id=a.id
        left join gl_accounts g on g.company_id=a.company_id and g.id=m.ledger_account_id
        where a.company_id=:company and a.is_active and a.party_id is null and a.account_type in ('cash','bank')
        order by s.is_default desc nulls first,s.name nulls first,a.nickname
    """), {"company": company}).mappings().all()
    return [dict(row) for row in rows]


def _main_store(db, company: str) -> dict | None:
    row = db.execute(text("""select id,name,kind,holds_stock from stores where company_id=:company
        and is_default and is_active"""), {"company": company}).mappings().first()
    return dict(row) if row else None


def _ensure_main_office_accounts(db, company: str) -> None:
    """Give every shop its cash drawer, UPI and card accounts, and every online store its online-payments account."""
    from app.services.stores_service import StoresService

    StoresService(db, company).ensure_store_accounts()


def _link_fresh_accounts(db, company: str) -> None:
    for account in _money_accounts(db, company):
        if account["ledger_account_id"] is None:
            db.execute(text("select public.link_money_account_ledger(:company,:account)"),
                       {"company": company, "account": account["id"]})


def _has_history(db, company: str) -> bool:
    return bool(db.execute(text(HISTORY_SQL), {"company": company}).scalar())


TRADING_SQL = """select exists(select 1 from invoices where company_id=:company)
    or exists(select 1 from purchase_items i join purchases p on p.id=i.purchase_id where p.company_id=:company)"""


def _is_trading(db, company: str) -> bool:
    return bool(db.execute(text(TRADING_SQL), {"company": company}).scalar())


def platform_allowed(db, company: str) -> bool:
    """The Tenali team can keep the books switched off for a workspace that has not started using them."""
    allowed = db.execute(text("""select platform_allowed from tenant_feature_controls
        where company_id=:company and feature_key='books'"""), {"company": company}).scalar()
    return allowed is not False


MODES = ("simple", "books")


def mode_choice(db, company: str) -> str | None:
    return db.execute(text("select mode from company_accounting_mode where company_id=:company"),
                      {"company": company}).scalar_one_or_none()


def record_mode(db, company: str, mode: str, actor) -> None:
    db.execute(text("""insert into company_accounting_mode(company_id,mode,chosen_by) values(:company,:mode,:actor)
        on conflict(company_id) do update set mode=excluded.mode,chosen_at=now(),chosen_by=excluded.chosen_by"""),
               {"company": company, "mode": mode, "actor": str(actor) if actor else None})


def choose_mode(db, mode: str) -> dict:
    """The owner or an admin decides, before the first entry, to keep simple accounting or to use the full books."""
    if mode not in MODES:
        raise HTTPException(422, "Choose simple accounting or the full books")
    context = db.info.get("tenant_context") or {}
    if context.get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only the workspace owner or an administrator can choose how the accounts are kept")
    try:
        company = str(UUID(str(context.get("company_id"))))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Workspace identity is required") from None
    if mode == "books" and not (self_serve_enabled() and cash_gl.available()):
        raise HTTPException(404, "The full books are not offered on this server")
    row = _company(db, company)
    if mode == "simple" and row["cash_gl_active"]:
        raise HTTPException(409, "The books are already on. To stop them, raise a 'stop using the books' request "
                                 "from Company Setup → First-day setup.")
    if mode == "books" and not row["cash_gl_active"] and not platform_allowed(db, company):
        raise HTTPException(403, "The books are not available for this workspace yet. Use Request the books.")
    record_mode(db, company, mode, context.get("user_id"))
    return status(db)


def prepare(db) -> dict:
    """Before the books open: give the main office its cash drawer, UPI and card accounts so their cash can be entered."""
    company, _ = _identity(db)
    if not _company(db, company)["cash_gl_active"]:
        _ensure_main_office_accounts(db, company)
    return {"step": "prepared"}


def _inventory_value(db, company: str) -> Decimal:
    return Decimal(db.execute(text("""select coalesce(sum(e.after_value),0) from inventory_valuation_events e
        where e.company_id=:company and e.pool_sequence=(select max(x.pool_sequence) from inventory_valuation_events x
            where x.company_id=e.company_id and x.store_id=e.store_id and x.product_id=e.product_id
              and x.variant_id is not distinct from e.variant_id)"""), {"company": company}).scalar_one())


def _switch_on(db, company: str, actor: UUID) -> None:
    """Second step: once balances are in, put sales, stock, spending and loans through the books."""
    ledgers = ensure_ledgers(db, company)
    cash_gl.activate(db, company, cash_gl.BOOKS_ON_CONFIRMATION)
    if not db.execute(text("select public.test_inventory_is_fenced(:company)"), {"company": company}).scalar():
        review = db.execute(text("""insert into inventory_transfer_reviews(company_id,reviewed_by,review_date,
                inventory_account_id,reviewed_value,notes)
            values(:company,:actor,current_date,:inventory,:value,'Stock value carried into the books from Company setup')
            returning id"""), {"company": company, "actor": actor, "inventory": ledgers["INVENTORY"],
                               "value": _inventory_value(db, company)}).scalar_one()
        db.execute(text("select public.books_self_serve_inventory_fence(:company,:review,:inventory)"),
                   {"company": company, "review": review, "inventory": ledgers["INVENTORY"]})
    if _flag("TENALI_LEDGER_SALES_ENABLED"):
        from app.services import product_sale_ledger

        if product_sale_ledger.get_defaults(db, company) is None:
            mapping = db.execute(text("""insert into public.sales_gst_mapping_reviews
                (company_id,receivable_account_id,revenue_account_id,cgst_account_id,sgst_account_id,
                 igst_account_id,reviewed_by,notes)
                values(:company,:receivable,:revenue,:cgst,:sgst,:igst,:actor,
                       'Standard sales ledgers chosen when the books were opened from Company setup')
                returning id"""), {"company": company, "receivable": ledgers["CUSTOMERS-OWE"],
                "revenue": ledgers["SALES"], "cgst": ledgers["GST-OUT-CGST"], "sgst": ledgers["GST-OUT-SGST"],
                "igst": ledgers["GST-OUT-IGST"], "actor": actor}).scalar_one()
            product_sale_ledger.set_defaults(db, company, mapping, ledgers["INVENTORY"], ledgers["COGS"])
    if _flag("TENALI_EXPENSE_GL_REVIEW_ENABLED"):
        from app.services import expense_gl_review

        approved = {str(row[0]) for row in db.execute(text("""select ledger_account_id
            from expense_gl_category_approvals where company_id=:company"""), {"company": company}).all()}
        for category, code in EXPENSE_HEADS:
            if ledgers[code] not in approved:
                review = expense_gl_review.review_category(db, SimpleNamespace(
                    category=category, ledger_account_id=UUID(ledgers[code]),
                    notes="Standard spending head created when the books were opened"))
                expense_gl_review.approve_category(db, review["id"])
    from app.services import borrowing_gl

    if (borrowing_gl.available() and not _company(db, company)["borrowing_gl_active"]
            and db.execute(text("select 1 from borrowing_gl_mappings where company_id=:company limit 1"),
                           {"company": company}).first()):
        borrowing_gl.activate(db, company, cash_gl.BOOKS_ON_CONFIRMATION)


def status(db) -> dict:
    context = db.info.get("tenant_context") or {}
    company = str(context.get("company_id"))
    row = _company(db, company)
    ledgers = _ledgers(db, company)
    store = _main_store(db, company)
    accounts = _money_accounts(db, company)
    loans = db.execute(text("""select m.party_id,p.legal_name as party_name,m.side,g.code as ledger_code,
            g.name as ledger_name,t.annual_rate,t.monthly_instalment
        from borrowing_gl_mappings m join parties p on p.company_id=m.company_id and p.id=m.party_id
        join gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
        left join loan_terms t on t.company_id=m.company_id and t.party_id=m.party_id
             and t.side=case m.side when 'liability' then 'borrow' else 'lend' end
        where m.company_id=:company order by p.legal_name,m.side"""), {"company": company}).mappings().all()
    started = row["books_started_at"] is not None
    history = _has_history(db, company)
    available = self_serve_enabled() and cash_gl.available()
    allowed = platform_allowed(db, company)
    choice = "books" if row["cash_gl_active"] else mode_choice(db, company)
    return {
        "available": available,
        "platform_allowed": allowed,
        # "simple" (sales, stock, money and expenses only) or "books" (full double-entry accounts); None = not chosen yet.
        "mode": "books" if row["cash_gl_active"] else "simple",
        "mode_choice": choice,
        "needs_choice": choice is None and available and allowed and not started,
        "can_manage": context.get("role") in {"owner", "admin"},
        "books_on": bool(row["cash_gl_active"]),
        "loans_in_books": bool(row["borrowing_gl_active"]),
        "opened_from_setup": row["books_self_serve_at"] is not None,
        "started_from": row["books_start_date"] if started else None,
        "has_history": history,
        "trading": _is_trading(db, company),
        "next_step": ("done" if row["cash_gl_active"] else "finish" if started
                      else "start_from_today" if history else "open"),
        "standard_ledgers": [{"id": ledgers.get(code), "code": code, "name": name, "type": kind, "ready": code in ledgers}
                             for code, name, kind, _ in STANDARD_LEDGERS],
        "main_store": {"id": store["id"], "name": store["name"]} if store else None,
        "money_accounts": [{
            "id": item["id"], "name": item["nickname"], "kind": item["payment_channel"] or item["account_type"],
            "store_name": item["store_name"], "is_main_bank": item["is_company_account"],
            "ledger_name": item["ledger_name"], "linked": item["ledger_account_id"] is not None,
            "balance": item["balance"],
        } for item in accounts],
        "loan_accounts": [dict(item) for item in loans],
    }


def open_books(db) -> dict:
    """Step 1 for a company with no history: enrol, create the standard ledgers and link every money account."""
    company, actor = _identity(db)
    row = _company(db, company)
    if row["cash_gl_active"]:
        return {"step": "done"}
    if row["books_started_at"] is None and _has_history(db, company):
        raise HTTPException(422, "This company already has sales, purchases, stock or money entries. "
                                 "Use 'Start my books from today' instead, so the balances are carried in.")
    _enrol(db, company)
    record_mode(db, company, "books", actor)
    ensure_ledgers(db, company)
    _ensure_main_office_accounts(db, company)
    _link_fresh_accounts(db, company)
    return {"step": "switch_on"}


def switch_on(db) -> dict:
    """Step 2 (separate transaction): switch the books on once step 1 is committed."""
    company, actor = _identity(db)
    row = _company(db, company)
    if row["cash_gl_active"] and not row["books_self_serve_at"]:
        return {"step": "done"}
    if not row["books_self_serve_at"]:
        raise HTTPException(422, "Open the accounts first")
    _link_fresh_accounts(db, company)
    _switch_on(db, company, actor)
    return {"step": "done"}


def _unit_costs(db, company: str) -> tuple[dict, dict]:
    # The latest buying price per product, from simple purchases (purchase_items) and from goods purchases recorded
    # while the books were on (purchases.line_items, cost before GST = taxable / quantity).
    rows = db.execute(text("""
        select distinct on (product_id,variant_id) product_id,variant_id,price from (
            select i.product_id,i.variant_id,i.buying_price as price,p.created_at
            from purchase_items i join purchases p on p.id=i.purchase_id
            where p.company_id=:company and coalesce(p.status,'')<>'CANCELLED' and i.buying_price>0
            union all
            select (l->>'product_id')::uuid,nullif(l->>'variant_id','')::uuid,
                   round((l->>'taxable')::numeric/(l->>'quantity')::numeric,4),p.created_at
            from purchases p
            cross join lateral jsonb_array_elements(case when jsonb_typeof(p.line_items)='array'
                then p.line_items else '[]'::jsonb end) l
            where p.company_id=:company and coalesce(p.status,'')<>'CANCELLED'
              and coalesce(l->>'product_id','') ~ '^[0-9a-fA-F-]{36}$'
              and coalesce(l->>'variant_id','') ~ '^([0-9a-fA-F-]{36})?$'
              and coalesce(l->>'quantity','') ~ '^[0-9]+([.][0-9]+)?$' and (l->>'quantity')::numeric>0
              and coalesce(l->>'taxable','') ~ '^[0-9]+([.][0-9]+)?$' and (l->>'taxable')::numeric>0
        ) prices order by product_id,variant_id,created_at desc
    """), {"company": company}).all()
    costs = {(str(product), str(variant) if variant else None): Decimal(price) for product, variant, price in rows}
    # A cost typed in with "stock in" is what the owner says the shelf stock is worth; it wins.
    counted = db.execute(text("""
        select distinct on (m.product_id,m.variant_id) m.product_id,m.variant_id,m.unit_value
        from stock_movements m where m.company_id=:company and m.reference_type='manual_inventory'
          and m.unit_value>0
        order by m.product_id,m.variant_id,m.created_at desc
    """), {"company": company}).all()
    costs.update({(str(product), str(variant) if variant else None): Decimal(price)
                  for product, variant, price in counted})
    offers = db.execute(text("""
        select distinct on (v.product_id) v.product_id,v.buying_price
        from vendor_contributions v join products p on p.id=v.product_id
        where p.company_id=:company and v.buying_price>0 order by v.product_id,v.updated_at desc
    """), {"company": company}).all()
    return costs, {str(product): Decimal(price) for product, price in offers}


def start_preview(db) -> dict:
    """What will be carried into the books if they start today. Nothing is written."""
    from app.services.borrowing_ledger import available_repayment

    context = db.info.get("tenant_context") or {}
    company = str(context.get("company_id"))
    today = db.execute(text("select current_date")).scalar_one()
    problems: list[str] = []
    row = _company(db, company)
    if row["cash_gl_active"]:
        problems.append("The books are already switched on.")
    if row["books_started_at"] is not None:
        problems.append("The books were already started. Use 'Finish switching on'.")
    money = []
    for item in _money_accounts(db, company):
        balance = Decimal(item["balance"]).quantize(CENT)
        if balance < 0:
            problems.append(f"{item['nickname']} shows minus {abs(balance)}. Correct it before starting.")
        # Linked accounts keep working; unlinked ones with history, and any account holding a typed-in
        # starting balance (e.g. cash already in a drawer), are carried into a fresh linked twin.
        replace = bool(item["opening_balance"]) or (
            item["ledger_account_id"] is None and bool(item["has_activity"]))
        money.append({"id": str(item["id"]), "name": item["nickname"], "store_name": item["store_name"],
                      "balance": balance, "replace": replace})
    if db.execute(text("select 1 from inventory_valuation_events where company_id=:company limit 1"),
                  {"company": company}).first():
        problems.append("Stock already has values in the books, so it cannot be carried in again.")
    costs, offers = _unit_costs(db, company)
    stock = []
    for line in db.execute(text("""select b.store_id,s.name as store_name,s.holds_stock,b.product_id,
            p.name as product_name,b.variant_id,b.quantity
        from stock_balances b join stores s on s.company_id=b.company_id and s.id=b.store_id
        join products p on p.company_id=b.company_id and p.id=b.product_id
        where b.company_id=:company order by s.name,p.name"""), {"company": company}).mappings().all():
        quantity = Decimal(line["quantity"])
        if quantity < 0:
            problems.append(f"{line['product_name']} at {line['store_name']} has minus stock. Count it and correct it first.")
        if quantity != 0 and not line["holds_stock"]:
            problems.append(f"{line['store_name']} does not hold stock but shows {line['product_name']}.")
        unit = costs.get((str(line["product_id"]), str(line["variant_id"]) if line["variant_id"] else None)) \
            or offers.get(str(line["product_id"])) or ZERO
        if quantity > 0 and unit <= 0:
            problems.append(f"{line['product_name']} at {line['store_name']} has {quantity.normalize():f} in stock but no "
                            "buying price, so it would go into the books at zero. Open Products, choose this product and "
                            "add the price you paid under Suppliers (Buying Price).")
        stock.append({**{key: line[key] for key in ("store_id", "store_name", "product_id", "product_name",
                                                     "variant_id")},
                      "quantity": quantity, "unit_cost": unit, "value": (max(quantity, ZERO) * unit).quantize(CENT)})
    # Only bills still open: a cancelled invoice's receivable is closed as SETTLED without any money received.
    customer_dues = Decimal(db.execute(text("""select coalesce(sum(greatest(r.amount_due-r.amount_received,0)),0)
        from receivables r left join invoices i on i.company_id=r.company_id and i.id=r.invoice_id
        where r.company_id=:company and r.status in ('UNPAID','PARTIAL')
          and coalesce(i.status,'')<>'CANCELLED'"""), {"company": company}).scalar_one()).quantize(CENT)
    supplier_dues = Decimal(db.execute(text("""select coalesce(sum(greatest(total-amount_paid,0)),0)
        from purchases where company_id=:company and coalesce(status,'')<>'CANCELLED'"""),
        {"company": company}).scalar_one()).quantize(CENT)
    loans = []
    for party in db.execute(text("""select distinct b.party_id,p.legal_name,
            bool_or(b.direction in ('borrow','repay')) over (partition by b.party_id) as borrowed,
            bool_or(b.direction in ('lend','collect')) over (partition by b.party_id) as lent
        from borrowings b join parties p on p.company_id=b.company_id and p.id=b.party_id
        where b.company_id=:company"""), {"company": company}).mappings().all():
        for side, flag in (("borrow", "borrowed"), ("lend", "lent")):
            if party[flag]:
                amount = Decimal(available_repayment(db, company, str(party["party_id"]), today, side)).quantize(CENT)
                if amount < 0:
                    problems.append(f"Loan with {party['legal_name']} shows a minus balance. Correct it first.")
                loans.append({"party_id": str(party["party_id"]), "party_name": party["legal_name"],
                              "side": side, "outstanding": amount})
    owned = sum((item["balance"] for item in money), ZERO) + sum((item["value"] for item in stock), ZERO) \
        + customer_dues + sum((item["outstanding"] for item in loans if item["side"] == "lend"), ZERO)
    owed = supplier_dues + sum((item["outstanding"] for item in loans if item["side"] == "borrow"), ZERO)
    return {"start_date": today, "money_accounts": money, "stock": stock, "customer_dues": customer_dues,
            "supplier_dues": supplier_dues, "loans": loans, "what_we_own": owned, "what_we_owe": owed,
            "owners_share": owned - owed, "problems": problems, "can_start": not problems,
            "confirmation": START_CONFIRMATION}


def _replace_account(db, company: str, account: dict, today: date) -> None:
    """Retire an account that has history and carry its balance into a fresh one linked to the books."""
    from app.schemas.accounts import AccountCreate, AccountTransactionCreate
    from app.services.accounts_service import AccountsService

    old = str(account["id"])
    # An account linked while empty and then given yesterday's balance keeps its ledger: the link moves to the fresh twin.
    linked = db.execute(text("select 1 from cash_gl_mappings where company_id=:company and account_id=:id"),
                        {"company": company, "id": old}).first() is not None
    db.execute(text("""update accounts set nickname=left(nickname,100) || ' (before books)',is_company_account=false
        where company_id=:company and id=:id"""), {"company": company, "id": old})
    service = AccountsService(db)
    created = service.create_account(company, AccountCreate(
        nickname=account["nickname"], account_type=account["account_type"],
        payment_channel=account["payment_channel"], store_id=account["store_id"],
        holder_name=account["holder_name"], is_company_account=account["is_company_account"]),
        commit=False, link_ledger=not linked)
    new = str(created["id"])
    if linked:
        db.execute(text("update cash_gl_mappings set account_id=:new where company_id=:company and account_id=:old"),
                   {"company": company, "new": new, "old": old})
    balance = Decimal(account["balance"]).quantize(CENT)
    if balance > 0:
        service.create_transaction(company, AccountTransactionCreate(
            from_account_id=old, to_account_id=new, amount=balance, category="transfer",
            description="Balance moved into the books", transaction_date=today), commit=False)
    db.execute(text("update stores set settlement_account_id=:new where company_id=:company and settlement_account_id=:old"),
               {"company": company, "new": new, "old": old})
    db.execute(text("update accounts set is_active=false where company_id=:company and id=:id"),
               {"company": company, "id": old})


def ensure_loan_party(db, company: str, party_id: str, side: str) -> str:
    """Give a lender (side 'liability') or borrower (side 'asset') its own ledger and link it to the books."""
    from app.services import borrowing_gl, borrowing_gl_review

    found = db.execute(text("""select ledger_account_id from borrowing_gl_mappings
        where company_id=:company and party_id=:party and side=:side"""),
        {"company": company, "party": party_id, "side": side}).scalar_one_or_none()
    if found:
        return str(found)
    name = db.execute(text("select legal_name from parties where company_id=:company and id=:party"),
                      {"company": company, "party": party_id}).scalar_one()
    prefix, label, group = (("LOAN-FROM", "Loan from", "unsecured_loans") if side == "liability"
                            else ("LOAN-TO", "Loan given to", "loans_and_advances"))
    ledger = general_ledger.create_account(db, company, LedgerAccountCreate(
        code=f"{prefix}-{str(party_id).replace('-', '')[:12].upper()}", name=f"{label} {name}"[:160],
        account_type=side, account_group=group))
    review = borrowing_gl_review.record_review(db, UUID(str(party_id)), ledger["id"], side,
                                               "Linked automatically when the loan was put into the books")
    borrowing_gl.add_mapping(db, company, review["id"])
    return str(ledger["id"])


def post_old_due(db, company: str, transaction, source_type: str, source_id) -> None:
    """Money received/paid against a bill from before the books started settles the carried-in dues ledger."""
    if not db.execute(text("""select (to_jsonb(c)->>'books_started_at') is not null and c.cash_gl_active
            from companies c where c.id=:company"""), {"company": company}).scalar():
        return
    if not db.execute(text("select public.books_start_old_due(:company,:type,:source,:amount,:day,:from,:to)"), {
            "company": company, "type": source_type, "source": str(source_id), "amount": transaction["amount"],
            "day": transaction["transaction_date"], "from": transaction["from_account_id"],
            "to": transaction["to_account_id"]}).scalar():
        return
    code = "OLD-CUSTOMER-DUES" if source_type == "receivable_payment" else "OLD-SUPPLIER-DUES"
    cash_gl.post(db, company, transaction, ensure_ledgers(db, company)[code])


def start_books(db, confirmation: str) -> dict:
    """Step 1 for an existing company: carry today's balances into the books. Step 2 is switch_on."""
    from app.services import inventory_valuation as math
    from app.services.inventory_valuation_store import Source, post_opening

    if confirmation != START_CONFIRMATION:
        raise HTTPException(422, f"Type {START_CONFIRMATION} to start the books")
    company, actor = _identity(db)
    general_ledger.lock_ledger_period(db, company)
    preview = start_preview(db)
    if not preview["can_start"]:
        raise HTTPException(422, " ".join(preview["problems"]))
    today = preview["start_date"]
    _enrol(db, company)
    record_mode(db, company, "books", actor)
    ledgers = ensure_ledgers(db, company)
    _ensure_main_office_accounts(db, company)
    replaced = {item["id"] for item in preview["money_accounts"] if item["replace"]}
    for account in _money_accounts(db, company):
        if str(account["id"]) in replaced:
            _replace_account(db, company, account, today)
    _link_fresh_accounts(db, company)
    # Marking the start first lets parties with earlier loans be linked to their loan ledgers.
    db.execute(text("select public.books_start_mark(:company,:day)"), {"company": company, "day": today})
    loan_ledgers = {}
    for loan in preview["loans"]:
        side = "liability" if loan["side"] == "borrow" else "asset"
        loan_ledgers[(loan["party_id"], loan["side"])] = ensure_loan_party(db, company, loan["party_id"], side)
    for loan in preview["loans"]:
        if loan["outstanding"] > 0:
            db.execute(text("select public.books_start_seed_loan(:company,:party,:side,:amount,:day)"), {
                "company": company, "party": loan["party_id"], "amount": loan["outstanding"], "day": today,
                "side": "liability" if loan["side"] == "borrow" else "asset"})
    stock_value = ZERO
    for line in preview["stock"]:
        quantity = max(line["quantity"], ZERO)
        variant = UUID(str(line["variant_id"])) if line["variant_id"] else None
        post_opening(db, math.Pool(UUID(company), UUID(str(line["store_id"])), UUID(str(line["product_id"])), variant),
                     Source("books_start", company, f"{line['store_id']}:{line['product_id']}:{line['variant_id'] or '-'}"),
                     today, quantity, line["value"])
        stock_value += line["value"]
    lines: list[LedgerLine] = []

    def add(ledger: str, amount: Decimal) -> None:
        if amount > 0:
            lines.append(LedgerLine(account_id=ledger, debit=amount))
        elif amount < 0:
            lines.append(LedgerLine(account_id=ledger, credit=-amount))

    for account in _money_accounts(db, company):
        add(str(account["ledger_account_id"]), Decimal(account["balance"]).quantize(CENT))
    add(ledgers["INVENTORY"], stock_value)
    add(ledgers["OLD-CUSTOMER-DUES"], preview["customer_dues"])
    add(ledgers["OLD-SUPPLIER-DUES"], -preview["supplier_dues"])
    for loan in preview["loans"]:
        ledger = loan_ledgers[(loan["party_id"], loan["side"])]
        add(ledger, loan["outstanding"] if loan["side"] == "lend" else -loan["outstanding"])
    net = sum((line.debit - line.credit for line in lines), ZERO)
    add(ledgers["OPENING-BALANCES"], -net)
    if len(lines) >= 2:
        general_ledger.post_voucher(db, company, VoucherCreate(
            voucher_date=today, description="Books started: balances carried in on the start date",
            source_type="books_start", source_id=company, lines=lines))
    return {"step": "switch_on", "start_date": today}
