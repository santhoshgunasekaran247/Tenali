"""Ledger directory: every posted ledger beside the store, bank, loan or party record it represents."""
from datetime import date
from decimal import Decimal

from sqlalchemy import text

ZERO = Decimal("0")


def _ledger_balances(db, company, as_of: date) -> dict:
    rows = db.execute(text("""
        select a.id,a.code,a.name,a.account_type,a.account_group,a.is_active as active,
               coalesce(sum(l.debit) filter (where v.id is not null),0)
             - coalesce(sum(l.credit) filter (where v.id is not null),0) as net
        from gl_accounts a
        left join gl_lines l on l.company_id=a.company_id and l.account_id=a.id
        left join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
             and v.posted and v.voucher_date<=:as_of
        where a.company_id=:company
        group by a.id order by a.code,a.id
    """), {"company": company, "as_of": as_of}).mappings()
    result = {}
    for row in rows:
        item = dict(row)
        item["balance"] = item["net"] if item["account_type"] in {"asset", "expense"} else -item["net"]
        result[item["id"]] = item
    return result


def _ledger_ref(ledgers: dict, account_id) -> dict | None:
    ledger = ledgers.get(account_id)
    if not ledger:
        return None
    return {key: ledger[key] for key in ("id", "code", "name", "account_type", "account_group", "balance")}


def directory(db, company_id, as_of: date) -> dict:
    company = str(company_id)
    ledgers = _ledger_balances(db, company, as_of)
    params = {"company": company, "as_of": as_of}

    cash_bank = []
    for row in db.execute(text("""
        select a.id,a.nickname,a.account_type,a.is_active,a.store_id,s.name as store_name,m.ledger_account_id
        from accounts a
        left join stores s on s.company_id=a.company_id and s.id=a.store_id
        left join cash_gl_mappings m on m.company_id=a.company_id and m.account_id=a.id
        where a.company_id=:company and a.party_id is null
        order by s.name nulls first,a.nickname
    """), params).mappings():
        cash_bank.append({"id": row["id"], "name": row["nickname"], "kind": row["account_type"],
                          "active": row["is_active"], "store_id": row["store_id"],
                          "store_name": row["store_name"] or "Business (no store)",
                          "ledger": _ledger_ref(ledgers, row["ledger_account_id"])})
    shared = {}
    for item in cash_bank:
        if item["ledger"]:
            shared[item["ledger"]["id"]] = shared.get(item["ledger"]["id"], 0) + 1
    for item in cash_bank:
        item["ledger_shared"] = bool(item["ledger"]) and shared[item["ledger"]["id"]] > 1

    mappings = {}
    for row in db.execute(text("""select party_id,side,ledger_account_id from borrowing_gl_mappings
        where company_id=:company"""), params).mappings():
        mappings[(row["party_id"], row["side"])] = row["ledger_account_id"]
    loans = []
    for row in db.execute(text("""
        select p.id,coalesce(p.nickname,p.legal_name) as name,p.party_type,
               coalesce(sum(b.amount) filter (where b.direction='borrow'),0)
             - coalesce(sum(b.amount) filter (where b.direction='repay'),0) as owed_by_us,
               coalesce(sum(b.amount) filter (where b.direction='lend'),0)
             - coalesce(sum(b.amount) filter (where b.direction='collect'),0) as owed_to_us
        from parties p join borrowings b on b.company_id=p.company_id and b.party_id=p.id
             and b.transaction_date<=:as_of
        where p.company_id=:company group by p.id order by 2
    """), params).mappings():
        loans.append({"party_id": row["id"], "name": row["name"], "party_type": row["party_type"],
                      "owed_by_us": row["owed_by_us"], "owed_to_us": row["owed_to_us"],
                      "liability_ledger": _ledger_ref(ledgers, mappings.get((row["id"], "liability"))),
                      "asset_ledger": _ledger_ref(ledgers, mappings.get((row["id"], "asset")))})

    receivable_control = db.execute(text("""
        select r.receivable_account_id from ledger_sale_defaults d
        join sales_gst_mapping_reviews r on r.company_id=d.company_id and r.id=d.mapping_id
        where d.company_id=:company"""), params).scalar()
    payable_control = db.execute(text("""select payable_account_id from purchase_gl_policies
        where company_id=:company and active order by reviewed_at desc limit 1"""), params).scalar()
    customers = [dict(row) for row in db.execute(text("""
        select p.id as party_id,coalesce(p.nickname,p.legal_name) as name,count(r.id) as open_bills,
               sum(r.amount_due-r.amount_received) as outstanding
        from receivables r join parties p on p.company_id=r.company_id and p.id=r.party_id
        where r.company_id=:company and r.amount_due>r.amount_received
              and r.status not in ('SETTLED','CANCELLED','WRITTEN_OFF')
        group by p.id order by outstanding desc,name
    """), params).mappings()]
    suppliers = [dict(row) for row in db.execute(text("""
        select p.id as party_id,coalesce(p.nickname,p.legal_name) as name,count(b.id) as open_bills,
               sum(b.total-b.amount_paid) as outstanding
        from purchases b join parties p on p.company_id=b.company_id and p.id=b.vendor_party_id
        where b.company_id=:company and b.cancelled_at is null and b.total>b.amount_paid
              and coalesce(b.status,'POSTED')<>'CANCELLED'
        group by p.id order by outstanding desc,name
    """), params).mappings()]

    groups: dict = {}
    for ledger in ledgers.values():
        bucket = groups.setdefault(ledger["account_group"], {"account_group": ledger["account_group"],
                                                             "account_type": ledger["account_type"],
                                                             "balance": ZERO, "ledgers": []})
        bucket["balance"] += ledger["balance"]
        bucket["ledgers"].append(_ledger_ref(ledgers, ledger["id"]) | {"active": ledger["active"]})

    def group_total(*names):
        return sum((groups[name]["balance"] for name in names if name in groups), ZERO)

    return {
        "as_of": as_of,
        "summary": {
            "cash_in_hand": group_total("cash_in_hand"),
            "bank_accounts": group_total("bank_accounts"),
            "receivables": group_total("sundry_debtors"),
            "payables": group_total("sundry_creditors"),
            "loans_taken": group_total("secured_loans", "unsecured_loans"),
            "loans_given": group_total("loans_and_advances"),
            "stock": group_total("stock_in_hand"),
            "tax_payable": group_total("duties_and_taxes"),
            "tax_receivable": group_total("tax_receivable"),
            "customer_outstanding": sum((row["outstanding"] for row in customers), ZERO),
            "supplier_outstanding": sum((row["outstanding"] for row in suppliers), ZERO),
        },
        "cash_bank": cash_bank,
        "loans": loans,
        "customers": {"control_ledger": _ledger_ref(ledgers, receivable_control), "parties": customers},
        "suppliers": {"control_ledger": _ledger_ref(ledgers, payable_control), "parties": suppliers},
        "groups": sorted(groups.values(), key=lambda bucket: (bucket["account_type"], bucket["account_group"])),
    }
