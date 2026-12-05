"""Guarded test-tenant transfer valuation; other stock writers remain fenced."""
from collections import Counter
from datetime import date
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.inventory import StockTransferCreate, StockTransferLine
from app.services import inventory_valuation as math
from app.services import inventory_valuation_store as valuation
from app.services.posting_service import replay_posting
from app.services.stores_service import stock_store


def is_test_inventory_fenced(db, company_id) -> bool:
    company = valuation._scope(db, company_id)
    if not db.execute(text("select to_regprocedure('public.test_inventory_is_fenced(uuid)')")).scalar():
        return False
    return bool(db.execute(text("select public.test_inventory_is_fenced(:company)"),
                           {"company": company}).scalar_one())


def _authorize_transfer_write(db, company, transfer_id):
    db.execute(text("select public.test_inventory_authorize_transfer(:company,:transfer)"),
               {"company": company, "transfer": transfer_id})


def _can_open_empty(db) -> bool:
    return bool(db.execute(text(
        "select to_regprocedure('public.open_empty_inventory_pool(uuid,uuid,uuid,uuid,date)')")).scalar())


def _quantity(db, pool):
    row = db.execute(text("""select quantity from stock_balances where company_id=:company and store_id=:store
        and product_id=:product and variant_id is not distinct from cast(:variant as uuid) for update"""),
        {"company": pool.company_id, "store": pool.store_id, "product": pool.product_id,
         "variant": pool.variant_id}).scalar_one_or_none()
    return row if row is not None else math.ZERO_QTY


def _source(transfer_id, line):
    return valuation.Source("stock_transfer", str(transfer_id), f"{line.product_id}:{line.variant_id or '-'}")


def _pools(company, payload, line):
    variant = line.variant_id
    return (math.Pool(company, payload.from_store_id, line.product_id, variant),
            math.Pool(company, payload.to_store_id, line.product_id, variant))


def _check_movements(db, company, transfer_id, payload):
    movements = db.execute(text("""select store_id,product_id,variant_id,movement_type,quantity
        from stock_movements where company_id=:company and reference_type='stock_transfer' and reference_id=:id"""),
        {"company": company, "id": transfer_id}).all()
    expected = Counter(
        (store, line.product_id, line.variant_id, kind, line.quantity)
        for line in payload.lines
        for store, kind in ((payload.from_store_id, "TRANSFER_OUT"), (payload.to_store_id, "TRANSFER_IN"))
    )
    if Counter(tuple(movement) for movement in movements) != expected:
        raise HTTPException(409, "Original transfer stock movements do not match its lines")


def _replay_valuations(db, company, payload, cached):
    original = db.execute(text("""select transfer_date,from_store_id,to_store_id,reference,notes,lines,
        reversal_of_transfer_id from stock_transfers where company_id=:company and id=cast(:id as uuid)"""),
        {"company": company, "id": cached["id"]}).mappings().first()
    if (original is None or original["from_store_id"] != payload.from_store_id
            or original["to_store_id"] != payload.to_store_id
            or original["reference"] != payload.reference or original["notes"] != payload.notes
            or original["reversal_of_transfer_id"] is not None
            or original["lines"] != [line.model_dump(mode="json") for line in payload.lines]
            or str(original["transfer_date"]) != str(cached.get("transfer_date"))
            or (payload.transfer_date is not None and original["transfer_date"] != payload.transfer_date)):
        raise HTTPException(409, "Existing stock transfer no longer matches the original request")
    _check_movements(db, company, cached["id"], payload)
    valuation_count = db.execute(text("""select count(*) from inventory_valuation_requests
        where company_id=:company and source_type='stock_transfer' and source_id=:id"""),
        {"company": company, "id": str(cached["id"])}).scalar_one()
    if valuation_count != len(payload.lines):
        raise HTTPException(409, "Existing stock transfer valuation evidence is incomplete")
    for line in payload.lines:
        source = _source(cached["id"], line)
        exists = db.execute(text("""select id from inventory_valuation_requests
            where company_id=:company and source_type=:type and source_id=:id and source_line=:line"""),
            {"company": company, "type": source.type, "id": source.id, "line": source.line}).scalar_one_or_none()
        if not exists:
            raise HTTPException(409, "Existing stock transfer has no valuation evidence; reconcile before retrying")
        src, dst = _pools(company, payload, line)
        replay = valuation.post_transfer(db, src, dst, source, original["transfer_date"], line.quantity)
        if not replay["replayed"]:
            raise HTTPException(409, "Existing stock transfer could not be verified")
        for pool in (src, dst):
            valued = valuation.get_balance(db, pool)
            if not valued["opened"] or valued["quantity"] != _quantity(db, pool):
                raise HTTPException(409, "Stock and valuation no longer reconcile")


def transfer_with_valuation(service, payload):
    """Atomically stage one transfer and valuation, leaving commit to the caller.

    For a fenced tenant, database triggers separately guard unsupported writers.
    """
    db = service.db
    company = valuation._scope(db, service.company_id)
    if not payload.idempotency_key:
        raise HTTPException(422, "A transfer idempotency key is required")
    if payload.from_store_id == payload.to_store_id:
        raise HTTPException(422, "Choose two different stores")
    with db.begin_nested():
        valuation._check_isolation(db)
        valuation._lock_period(db, company)
        stock_store(db, str(company), str(payload.from_store_id))
        stock_store(db, str(company), str(payload.to_store_id))
        cached = replay_posting(db, str(company), "stock_transfer", payload)
        for product_id in sorted({str(line.product_id) for line in payload.lines}):
            service._product(product_id, lock=True)
        if cached is not None:
            _replay_valuations(db, company, payload, cached)
            return cached
        ordered = sorted(payload.lines, key=lambda line: (str(line.product_id), str(line.variant_id or "")))
        day = payload.transfer_date or date.today()
        for line in ordered:
            src, dst = _pools(company, payload, line)
            if not valuation.get_balance(db, dst)["opened"] and _can_open_empty(db):
                db.execute(text("select public.open_empty_inventory_pool(:company,:store,:product,:variant,:day)"),
                           {"company": company, "store": dst.store_id, "product": dst.product_id,
                            "variant": dst.variant_id, "day": day})
            for pool in (src, dst):
                valued = valuation.get_balance(db, pool)
                if not valued["opened"] or valued["quantity"] != _quantity(db, pool):
                    raise HTTPException(422, "Explicit opening and reconciled stock quantity are required for both stores")
        authorize = (lambda transfer_id: _authorize_transfer_write(db, company, transfer_id)
                     if is_test_inventory_fenced(db, company) else None)
        result = service.transfer_stock(payload, commit=False, write_authorizer=authorize)
        day = result["transfer_date"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        for line in ordered:
            src, dst = _pools(company, payload, line)
            valuation.post_transfer(db, src, dst, _source(result["id"], line), day, line.quantity)
            for pool in (src, dst):
                if valuation.get_balance(db, pool)["quantity"] != _quantity(db, pool):
                    raise HTTPException(409, "Stock and valuation no longer reconcile")
        return result


def reverse_transfer_with_valuation(service, transfer_id, notes):
    """Stage an exact stock and valuation reversal in the caller's transaction."""
    db = service.db
    company = valuation._scope(db, service.company_id)
    try:
        transfer_id = UUID(str(transfer_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, "Invalid transfer ID") from None
    with db.begin_nested():
        valuation._check_isolation(db)
        valuation._lock_period(db, company)
        row = db.execute(text("""select id from stock_transfers
            where company_id=:company and id=cast(:transfer as uuid) for update"""),
            {"company": company, "transfer": transfer_id}).scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "Transfer not found")
        original = service.transfer_detail(str(row))
        if original["reversal_of_transfer_id"] or original["reversed_by_transfer_id"]:
            raise HTTPException(422, "This transfer cannot be reversed")
        payload = StockTransferCreate(
            from_store_id=original["from_store_id"], to_store_id=original["to_store_id"],
            transfer_date=original["transfer_date"], reference=original["reference"],
            notes=original["notes"], lines=[StockTransferLine(**line) for line in original["lines"]],
        )
        stock_store(db, str(company), str(payload.from_store_id))
        stock_store(db, str(company), str(payload.to_store_id))
        for product_id in sorted({str(line.product_id) for line in payload.lines}):
            service._product(product_id, lock=True)
        ordered = sorted(payload.lines, key=lambda line: (str(line.product_id), str(line.variant_id or "")))
        valuation_count = db.execute(text("""select count(*) from inventory_valuation_requests
            where company_id=:company and source_type='stock_transfer' and source_id=:id"""),
            {"company": company, "id": str(row)}).scalar_one()
        if valuation_count != len(ordered):
            raise HTTPException(409, "Original transfer valuation evidence is incomplete")
        _check_movements(db, company, row, payload)
        requests = []
        for line in ordered:
            for pool in _pools(company, payload, line):
                valued = valuation.get_balance(db, pool)
                if not valued["opened"] or valued["quantity"] != _quantity(db, pool):
                    raise HTTPException(422, "Stock and valuation must reconcile before reversal")
            source = _source(original["id"], line)
            request_id = db.execute(text("""select id from inventory_valuation_requests
                where company_id=:company and source_type=:type and source_id=:id and source_line=:line"""),
                {"company": company, "type": source.type, "id": source.id, "line": source.line}).scalar_one_or_none()
            if request_id is None:
                raise HTTPException(409, "Original transfer has no valuation evidence")
            src, dst = _pools(company, payload, line)
            verified = valuation.post_transfer(db, src, dst, source, original["transfer_date"], line.quantity)
            if not verified["replayed"] or verified["id"] != request_id:
                raise HTTPException(409, "Original transfer valuation could not be verified")
            requests.append((line, request_id))
        authorize = (lambda transfer_id: _authorize_transfer_write(db, company, transfer_id)
                     if is_test_inventory_fenced(db, company) else None)
        reversal = service.reverse_transfer(str(row), notes, commit=False, write_authorizer=authorize)
        day = reversal["transfer_date"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        for line, request_id in requests:
            source = valuation.Source("stock_transfer_reversal", str(reversal["id"]),
                                      f"{line.product_id}:{line.variant_id or '-'}")
            valuation.reverse_request(db, company, request_id, source, day)
            for pool in _pools(company, payload, line):
                if valuation.get_balance(db, pool)["quantity"] != _quantity(db, pool):
                    raise HTTPException(409, "Stock and valuation no longer reconcile")
        return reversal


def transfer_for_company(service, payload):
    if is_test_inventory_fenced(service.db, service.company_id):
        try:
            result = transfer_with_valuation(service, payload)
            service.db.commit()
            return result
        except Exception:
            service.db.rollback()
            raise
    return service.transfer_stock(payload)


def reverse_transfer_for_company(service, transfer_id, notes):
    if is_test_inventory_fenced(service.db, service.company_id):
        try:
            result = reverse_transfer_with_valuation(service, transfer_id, notes)
            service.db.commit()
            return result
        except Exception:
            service.db.rollback()
            raise
    return service.reverse_transfer(transfer_id, notes)
