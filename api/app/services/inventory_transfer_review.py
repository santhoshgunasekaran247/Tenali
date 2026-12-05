"""Persist a non-activating opening review; not a feature enablement API."""
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.services import inventory_valuation as math
from app.services import inventory_valuation_store as valuation
from app.services.reviewer_session_proof import authorize_scoped_reviewer


def record_review(db, company_id, inventory_account_id, reviewed_value, notes):
    company = valuation._scope(db, company_id)
    identity = db.info.get("tenant_context") or {}
    if identity.get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only a tenant owner or administrator may review openings")
    try:
        reviewer = UUID(str(identity.get("user_id")))
        account = UUID(str(inventory_account_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, "A reviewer and inventory ledger account are required") from None
    if not isinstance(notes, str) or not notes.strip() or len(notes.strip()) > 1000:
        raise HTTPException(422, "Review notes are required")
    value = valuation._number(reviewed_value, math.MONEY_SCALE, math.MAX_MONEY, "reviewed value")
    authorize_scoped_reviewer(db, company, reviewer)
    with db.begin_nested():
        valuation._check_isolation(db)
        row = db.execute(text("""insert into inventory_transfer_reviews
            (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
            values(:company,:reviewer,current_date,:account,:value,:notes)
            returning id,company_id,reviewed_by,review_date,inventory_account_id,
                      reviewed_value,notes,state,evidence,created_at"""),
            {"company": company, "reviewer": reviewer, "account": account,
             "value": value, "notes": notes.strip()}).mappings().one()
        return dict(row)


def list_reviews(db, company_id, limit=100):
    company = valuation._scope(db, company_id)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise HTTPException(422, "Limit must be between 1 and 500")
    rows = db.execute(text("""select id,company_id,reviewed_by,review_date,inventory_account_id,
        reviewed_value,notes,state,evidence,created_at from inventory_transfer_reviews
        where company_id=:company order by created_at desc,id limit :limit"""),
        {"company": company, "limit": limit}).mappings().all()
    return [dict(row) for row in rows]


def check_review_snapshot(db, company_id, review_id):
    """Recheck a review for drift; this is not an inventory cutover or activation."""
    company = valuation._scope(db, company_id)
    try:
        review_id = UUID(str(review_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, "Invalid inventory review") from None
    with db.begin_nested():
        valuation._check_isolation(db)
        valuation._lock_period(db, company)
        row = db.execute(text("""
            with review as (
                select * from inventory_transfer_reviews where company_id=:company and id=:review
            ), latest as (
                select distinct on (e.store_id,e.product_id,e.variant_id)
                    e.id,e.company_id,e.store_id,e.product_id,e.variant_id,e.kind,
                    e.effective_date,e.after_quantity,e.after_value
                from inventory_valuation_events e
                where e.company_id=:company
                order by e.store_id,e.product_id,e.variant_id,e.pool_sequence desc
            ), stock_check as (
                select count(*) filter (where v.id is null or v.kind <> 'OPENING'
                    or v.effective_date > current_date
                    or coalesce(b.quantity,0) <> v.after_quantity) as mismatches
                from (select * from stock_balances where company_id=:company) b
                full join latest v on b.company_id=v.company_id and b.store_id=v.store_id
                    and b.product_id=v.product_id and b.variant_id is not distinct from v.variant_id
            ), ledger as (
                select coalesce(sum(l.debit-l.credit) filter (where v.voucher_date <= current_date),0) as value,
                    coalesce(jsonb_agg(l.id order by l.id) filter (where v.voucher_date <= current_date),
                        '[]'::jsonb) as ids,
                    count(*) filter (where v.voucher_date > current_date) as future_count
                from review r join gl_lines l on l.company_id=r.company_id and l.account_id=r.inventory_account_id
                join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id and v.posted
            )
            select r.review_date=current_date as same_day, a.is_active and a.account_type='asset' as account_valid,
                s.mismatches, coalesce((select sum(after_value) from latest),0) as valuation_value,
                coalesce((select jsonb_agg(id order by id) from latest),'[]'::jsonb) as opening_ids,
                l.value as ledger_value,l.ids as ledger_ids,l.future_count,r.reviewed_value,r.evidence
            from review r join gl_accounts a on a.company_id=r.company_id and a.id=r.inventory_account_id
            cross join stock_check s cross join ledger l
        """), {"company": company, "review": review_id}).mappings().first()
        if row is None:
            raise HTTPException(404, "Inventory review not found")
        reasons = []
        if not row["same_day"]:
            reasons.append("review_date_changed")
        if not row["account_valid"]:
            reasons.append("inventory_account_invalid")
        if row["mismatches"]:
            reasons.append("stock_opening_mismatch")
        if row["valuation_value"] != row["reviewed_value"]:
            reasons.append("valuation_value_changed")
        if row["opening_ids"] != row["evidence"].get("opening_event_ids"):
            reasons.append("valuation_evidence_changed")
        if row["ledger_value"] != row["reviewed_value"]:
            reasons.append("ledger_value_changed")
        if row["ledger_ids"] != row["evidence"].get("ledger_line_ids"):
            reasons.append("ledger_evidence_changed")
        if row["future_count"]:
            reasons.append("future_ledger_postings")
        return {"review_id": review_id, "matches_snapshot": not reasons, "reasons": reasons,
                "activation_available": False}
