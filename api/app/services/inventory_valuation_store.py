"""Transaction-owned valuation writer. Not connected to operational stock or GL."""
from dataclasses import dataclass
from datetime import date
import hashlib
import json
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.services.access import allowed_stores
from app.services import inventory_valuation as math


@dataclass(frozen=True)
class Source:
    type: str
    id: str
    line: str

    def __post_init__(self):
        for value, maximum in ((self.type, 80), (self.id, 200), (self.line, 200)):
            if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > maximum:
                raise ValueError("Source fields must be nonempty, trimmed and within their length limits")


def _scope(db, company_id) -> UUID:
    try:
        company = UUID(str(company_id))
        context = db.info.get("tenant_context") or {}
        if UUID(str(context.get("company_id"))) != company:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant scope required") from None
    return company


def _pool(db, pool: math.Pool) -> math.Pool:
    try:
        company = _scope(db, pool.company_id)
        store, product = UUID(str(pool.store_id)), UUID(str(pool.product_id))
        variant = UUID(str(pool.variant_id)) if pool.variant_id is not None else None
        if variant is not None and not variant.int:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, "Invalid valuation pool") from None
    stores = allowed_stores(db.info.get("tenant_context"))
    if stores is not None and str(store) not in stores:
        raise HTTPException(403, "Store access denied")
    return math.Pool(company, store, product, variant)


def _source(source):
    if not isinstance(source, Source):
        raise HTTPException(422, "Explicit valuation source is required")
    return source


def _day(day):
    if type(day) is not date:
        raise HTTPException(422, "Effective date is required")
    return day


def _number(value, scale, maximum, name):
    try:
        return math._number(value, scale, maximum, name)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _payload_hash(operation, pools, day, quantity=None, cost=None, original=None):
    data = {"operation": operation, "pools": [
        [str(p.company_id), str(p.product_id), str(p.variant_id) if p.variant_id else None, str(p.store_id)]
        for p in pools], "date": day.isoformat(), "quantity": str(quantity) if quantity is not None else None,
        "cost": str(cost) if cost is not None else None, "original": str(original) if original else None}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _lock_period(db, company):
    db.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key": f"gl-period:{company}"})


def _check_isolation(db):
    if db.execute(text("show transaction_isolation")).scalar() != "read committed":
        raise HTTPException(422, "Valuation writes require READ COMMITTED transaction isolation")


def _lock_pools(db, pools):
    keys = sorted({f"inventory-pool:{p.company_id}:{p.product_id}:{p.variant_id or '-'}:{p.store_id}" for p in pools})
    for key in keys:
        db.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"), {"key": key})


def _replay(db, company, source, digest):
    row = db.execute(text("""select id,payload_hash from inventory_valuation_requests
        where company_id=:company and source_type=:type and source_id=:source and source_line=:line"""),
        {"company": company, "type": source.type, "source": source.id, "line": source.line}).mappings().first()
    if row:
        if row["payload_hash"] != digest:
            raise HTTPException(409, "Valuation source already used with different values")
        return _request_result(db, company, row["id"], True)
    return None


def _open_period(db, company, day):
    if db.execute(text("""select 1 from accounting_period_locks where company_id=:company and is_active
        and :day between period_start and period_end limit 1"""), {"company": company, "day": day}).scalar():
        raise HTTPException(422, "Accounting period is closed")


def _validate_pool(db, pool):
    valid = db.execute(text("""select 1 from products p join stores s on s.company_id=p.company_id
        where p.company_id=:company and p.id=:product and s.id=:store and s.holds_stock
        and (cast(:variant as uuid) is null or exists(select 1 from product_variants v
             where v.id=cast(:variant as uuid) and v.product_id=p.id))"""),
        {"company": pool.company_id, "store": pool.store_id, "product": pool.product_id,
         "variant": pool.variant_id}).scalar()
    if not valid:
        raise HTTPException(422, "Product, variant or stock-holding store is invalid for this tenant")


def _latest(db, pool):
    row = db.execute(text("""select id,effective_date,after_quantity,after_value,pool_sequence
        from inventory_valuation_events where company_id=:company and store_id=:store and product_id=:product
        and variant_id is not distinct from cast(:variant as uuid) order by pool_sequence desc limit 1"""),
        {"company": pool.company_id, "store": pool.store_id, "product": pool.product_id,
         "variant": pool.variant_id}).mappings().first()
    if not row:
        return math.empty(pool), 0
    return math.Balance(pool, row["after_quantity"], row["after_value"], row["effective_date"], row["id"]), row["pool_sequence"]


def _insert(db, company, source, operation, digest, events, sequences):
    request_id = uuid4()
    db.execute(text("""insert into inventory_valuation_requests
        (id,company_id,source_type,source_id,source_line,operation,payload_hash,event_count,created_by)
        values(:id,:company,:type,:source,:line,:operation,:hash,:count,:actor)"""),
        {"id": request_id, "company": company, "type": source.type, "source": source.id,
         "line": source.line, "operation": operation, "hash": digest, "count": len(events),
         "actor": (db.info.get("tenant_context") or {}).get("user_id") or None})
    for event, sequence in zip(events, sequences):
        p = event.before.pool
        db.execute(text("""insert into inventory_valuation_events
            (id,company_id,store_id,product_id,variant_id,effective_date,kind,request_id,pool_sequence,
             previous_event_id,quantity,value,before_quantity,before_value,after_quantity,after_value,reversal_of,created_by)
            values(:id,:company,:store,:product,:variant,:day,:kind,:request,:sequence,:previous,
                   :quantity,:value,:before_quantity,:before_value,:after_quantity,:after_value,:reversal,:actor)"""),
            {"id": event.id, "company": company, "store": p.store_id, "product": p.product_id,
             "variant": p.variant_id, "day": event.effective_date, "kind": event.kind, "request": request_id,
             "sequence": sequence + 1, "previous": event.before.last_event_id, "quantity": event.quantity,
             "value": event.value, "before_quantity": event.before.quantity, "before_value": event.before.value,
             "after_quantity": event.after.quantity, "after_value": event.after.value,
             "reversal": event.reversal_of, "actor": (db.info.get("tenant_context") or {}).get("user_id") or None})
    return _request_result(db, company, request_id, False)


def _request_result(db, company, request_id, replayed):
    rows = db.execute(text("""select e.* from inventory_valuation_events e
        where e.company_id=:company and e.request_id=:request order by e.store_id,e.id"""),
        {"company": company, "request": request_id}).mappings().all()
    return {"id": request_id, "replayed": replayed, "events": [dict(row) for row in rows]}


def _post(db, operation, pool, source, day, quantity, total_cost=None, target=None):
    pool, source, day = _pool(db, pool), _source(source), _day(day)
    pools = [pool] if target is None else [pool, _pool(db, target)]
    if target is not None and pools[1].company_id != pool.company_id:
        raise HTTPException(403, "Tenant scope required")
    qty = _number(quantity, math.QTY_SCALE, math.MAX_QTY, "quantity")
    cost = _number(total_cost, math.MONEY_SCALE, math.MAX_MONEY, "total cost") if operation in ("OPENING", "RECEIPT") else None
    digest = _payload_hash(operation, pools, day, qty, cost)
    with db.begin_nested():
        _check_isolation(db)
        _lock_period(db, pool.company_id)
        _lock_pools(db, pools)
        replay = _replay(db, pool.company_id, source, digest)
        if replay:
            return replay
        _open_period(db, pool.company_id, day)
        for p in pools:
            _validate_pool(db, p)
        balances = [_latest(db, p) for p in pools]
        try:
            if operation == "OPENING":
                events = [math.opening(balances[0][0], uuid4(), day, qty, cost)]
            elif operation == "RECEIPT":
                events = [math.receipt(balances[0][0], uuid4(), day, qty, cost)]
            elif operation == "ISSUE":
                events = [math.issue(balances[0][0], uuid4(), day, qty)]
            else:
                events = list(math.transfer(balances[0][0], balances[1][0], uuid4(), uuid4(), day, qty))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return _insert(db, pool.company_id, source, operation, digest, events, [item[1] for item in balances])


def post_opening(db, pool, source, effective_date, quantity, total_cost):
    return _post(db, "OPENING", pool, source, effective_date, quantity, total_cost)


def post_receipt(db, pool, source, effective_date, quantity, total_cost):
    return _post(db, "RECEIPT", pool, source, effective_date, quantity, total_cost)


def post_issue(db, pool, source, effective_date, quantity):
    return _post(db, "ISSUE", pool, source, effective_date, quantity)


def post_transfer(db, source_pool, target_pool, source, effective_date, quantity):
    return _post(db, "TRANSFER", source_pool, source, effective_date, quantity, target=target_pool)


def reverse_request(db, company_id, original_request_id, source, effective_date):
    company, source, day = _scope(db, company_id), _source(source), _day(effective_date)
    try:
        original_id = UUID(str(original_request_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, "Invalid original valuation request") from None
    with db.begin_nested():
        _check_isolation(db)
        _lock_period(db, company)
        original = db.execute(text("""select r.operation,e.*,p.effective_date as previous_date
            from inventory_valuation_requests r
            join inventory_valuation_events e on e.company_id=r.company_id and e.request_id=r.id
            left join inventory_valuation_events p on p.company_id=e.company_id and p.id=e.previous_event_id
            where r.company_id=:company and r.id=:request order by e.store_id,e.id"""),
            {"company": company, "request": original_id}).mappings().all()
        if not original:
            raise HTTPException(404, "Valuation request not found")
        if original[0]["operation"] not in ("RECEIPT", "ISSUE", "TRANSFER"):
            raise HTTPException(422, "Opening and reversal requests cannot be reversed")
        if len(original) != (2 if original[0]["operation"] == "TRANSFER" else 1):
            raise HTTPException(409, "Original valuation request is incomplete")
        pools = [_pool(db, math.Pool(company, row["store_id"], row["product_id"], row["variant_id"]))
                 for row in original]
        _lock_pools(db, pools)
        digest = _payload_hash("REVERSAL", pools, day, original=original_id)
        replay = _replay(db, company, source, digest)
        if replay:
            return replay
        _open_period(db, company, day)
        events, sequences = [], []
        for row, pool in zip(original, pools):
            _validate_pool(db, pool)
            current, sequence = _latest(db, pool)
            before = math.Balance(pool, row["before_quantity"], row["before_value"],
                                  row["previous_date"], row["previous_event_id"])
            after = math.Balance(pool, row["after_quantity"], row["after_value"],
                                 row["effective_date"], row["id"])
            old = math.Event(row["id"], row["kind"], row["effective_date"], before, after,
                             row["quantity"], row["value"], row["reversal_of"])
            try:
                events.append(math.reverse(current, old, uuid4(), day))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            sequences.append(sequence)
        return _insert(db, company, source, "REVERSAL", digest, events, sequences)


def get_balance(db, pool):
    pool = _pool(db, pool)
    _validate_pool(db, pool)
    balance, sequence = _latest(db, pool)
    return {"pool": pool, "quantity": balance.quantity, "value": balance.value,
            "last_date": balance.last_date, "last_event_id": balance.last_event_id, "sequence": sequence,
            "opened": balance.last_event_id is not None}


def list_events(db, pool, limit=100):
    pool = _pool(db, pool)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise HTTPException(422, "Limit must be between 1 and 500")
    _validate_pool(db, pool)
    rows = db.execute(text("""select e.*,r.source_type,r.source_id,r.source_line,r.operation
        from inventory_valuation_events e join inventory_valuation_requests r
          on r.company_id=e.company_id and r.id=e.request_id
        where e.company_id=:company and e.store_id=:store and e.product_id=:product
          and e.variant_id is not distinct from cast(:variant as uuid)
        order by e.pool_sequence desc limit :limit"""),
        {"company": pool.company_id, "store": pool.store_id, "product": pool.product_id,
         "variant": pool.variant_id, "limit": limit}).mappings().all()
    return [dict(row) for row in rows]
