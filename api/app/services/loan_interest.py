"""Loan terms (interest rate and monthly instalment) and recording a month's instalment as principal + interest."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.services import books_setup, cash_gl
from app.services.borrowing_ledger import available_repayment

CENT = Decimal("0.01")
SIDES = {"borrow": ("repay", "INTEREST-PAID"), "lend": ("collect", "INTEREST-RECEIVED")}


def _context(db, *, write: bool = False) -> str:
    context = db.info.get("tenant_context") or {}
    if write and context.get("role") not in {"owner", "admin", "accountant"}:
        raise HTTPException(403, "Only the owner, an administrator or the accountant can change loan terms")
    return str(context.get("company_id"))


def monthly_interest(outstanding: Decimal, annual_rate: Decimal) -> Decimal:
    """Simple monthly interest on the amount still outstanding (reducing balance)."""
    if outstanding <= 0 or annual_rate <= 0:
        return Decimal("0.00")
    return (outstanding * annual_rate / Decimal(1200)).quantize(CENT, rounding=ROUND_HALF_UP)


def split_instalment(outstanding: Decimal, annual_rate: Decimal, instalment: Decimal) -> tuple[Decimal, Decimal]:
    """Return (principal, interest) for one instalment; interest is paid first, principal never exceeds what is owed."""
    interest = min(monthly_interest(outstanding, annual_rate), instalment)
    principal = min(instalment - interest, max(outstanding, Decimal("0")))
    return principal.quantize(CENT), interest.quantize(CENT)


def list_terms(db) -> dict:
    company = _context(db)
    today = db.execute(text("select current_date")).scalar_one()
    parties = db.execute(text("""
        select distinct b.party_id,p.legal_name,case when b.direction in ('borrow','repay') then 'borrow' else 'lend' end as side
        from borrowings b join parties p on p.company_id=b.company_id and p.id=b.party_id
        where b.company_id=:company
        union
        select t.party_id,p.legal_name,t.side from loan_terms t
        join parties p on p.company_id=t.company_id and p.id=t.party_id where t.company_id=:company
        order by 2,3"""), {"company": company}).mappings().all()
    terms = {(str(row["party_id"]), row["side"]): dict(row) for row in db.execute(text("""
        select party_id,side,annual_rate,monthly_instalment,start_date,notes,updated_at
        from loan_terms where company_id=:company"""), {"company": company}).mappings().all()}
    items = []
    for party in parties:
        outstanding = Decimal(available_repayment(db, company, str(party["party_id"]), today, party["side"]))
        term = terms.get((str(party["party_id"]), party["side"]))
        rate = Decimal(term["annual_rate"]) if term else Decimal("0")
        instalment = Decimal(term["monthly_instalment"]) if term and term["monthly_instalment"] else None
        principal, interest = split_instalment(outstanding, rate, instalment) if instalment else (None, None)
        items.append({"party_id": party["party_id"], "party_name": party["legal_name"], "side": party["side"],
                      "outstanding": outstanding.quantize(CENT), "annual_rate": rate,
                      "monthly_instalment": instalment, "start_date": term["start_date"] if term else None,
                      "notes": term["notes"] if term else None,
                      "interest_this_month": monthly_interest(outstanding, rate),
                      "suggested_principal": principal, "suggested_interest": interest})
    return {"items": items}


def save_terms(db, party_id: UUID, side: str, annual_rate: Decimal, monthly_instalment: Decimal | None,
               start_date: date | None, notes: str | None) -> dict:
    company = _context(db, write=True)
    if side not in SIDES:
        raise HTTPException(422, "Choose borrow (we took the loan) or lend (we gave the loan)")
    if not Decimal("0") <= annual_rate <= Decimal("100"):
        raise HTTPException(422, "Interest rate must be between 0 and 100 percent a year")
    if not db.execute(text("select 1 from parties where company_id=:company and id=:party"),
                      {"company": company, "party": str(party_id)}).first():
        raise HTTPException(404, "Person or company not found")
    row = db.execute(text("""insert into loan_terms(company_id,party_id,side,annual_rate,monthly_instalment,start_date,notes)
        values(:company,:party,:side,:rate,:instalment,:start,:notes)
        on conflict(company_id,party_id,side) do update set annual_rate=excluded.annual_rate,
            monthly_instalment=excluded.monthly_instalment,start_date=excluded.start_date,notes=excluded.notes,
            updated_at=now()
        returning party_id,side,annual_rate,monthly_instalment,start_date,notes,updated_at"""),
        {"company": company, "party": str(party_id), "side": side, "rate": annual_rate,
         "instalment": monthly_instalment, "start": start_date, "notes": notes}).mappings().one()
    return dict(row)


def record_instalment(db, party_id: UUID, side: str, account_id: UUID, principal: Decimal, interest: Decimal,
                      payment_date: date | None, idempotency_key: str, notes: str | None) -> dict:
    """One instalment = principal (reduces the loan) + interest (an expense we pay, or income we receive)."""
    from app.schemas.accounts import AccountTransactionCreate
    from app.schemas.settlements import BorrowingEntryCreate
    from app.services.accounts_service import AccountsService
    from app.services.settlements_service import SettlementsService

    company = _context(db, write=True)
    if side not in SIDES:
        raise HTTPException(422, "Choose borrow (we took the loan) or lend (we gave the loan)")
    if principal < 0 or interest < 0 or principal + interest <= 0:
        raise HTTPException(422, "Enter the principal and/or interest amount")
    direction, interest_code = SIDES[side]
    name = db.execute(text("select legal_name from parties where company_id=:company and id=:party"),
                      {"company": company, "party": str(party_id)}).scalar_one_or_none()
    if name is None:
        raise HTTPException(404, "Person or company not found")
    result = {"principal": None, "interest": None}
    if principal > 0:
        result["principal"] = SettlementsService(db).create_borrowing(company, BorrowingEntryCreate(
            party_id=party_id, direction=direction, amount=principal, transaction_date=payment_date,
            account_id=account_id, notes=notes or "Loan instalment (principal)",
            idempotency_key=f"{idempotency_key}:principal"), commit=False)
    if interest > 0:
        reference = f"instalment:{idempotency_key}"[:200]
        already = db.execute(text("""select id from account_transactions where company_id=:company
            and category in ('loan_interest','loan_interest_paid','loan_interest_received')
            and reference=:reference"""),
            {"company": company, "reference": reference}).scalar_one_or_none()
        if already:
            result["interest"] = {"id": already, "replayed": True}
            return result
        books_on = cash_gl.active(db, company)
        counterpart = books_setup.ensure_ledgers(db, company)[interest_code] if books_on else None
        description = (f"Interest paid on loan from {name}" if side == "borrow"
                       else f"Interest received on loan given to {name}")
        result["interest"] = AccountsService(db).create_transaction(company, AccountTransactionCreate(
            from_account_id=account_id if side == "borrow" else None,
            to_account_id=account_id if side == "lend" else None,
            counterpart_ledger_account_id=counterpart, amount=interest,
            category="loan_interest_paid" if side == "borrow" else "loan_interest_received",
            reference=reference,
            description=(f"{description} - {notes}" if notes else description)[:500],
            transaction_date=payment_date), commit=False)
    return result
