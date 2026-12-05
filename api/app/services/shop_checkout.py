import hashlib
import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.services import checkout_providers as providers
from app.services.inventory_pricing import resolve_catalog_price
from app.services.shop_stock import reserved_stock

logger = logging.getLogger(__name__)
ORDER_COLUMNS = """id,status,items,address,subtotal_paise,shipping_paise,total_paise,provider_key_id,
    razorpay_order_id,razorpay_payment_id,shiprocket_order_id,shipment_id,awb,courier,shipping_error,created_at,paid_at,
    channel,payment_method,fulfilment_method,store_id,pickup_store_id,ship_from_store_id,invoice_id,advance_transaction_id,expires_at,
    approved_at,dispatched_at,delivered_at,ready_at,collected_at,cancelled_at,cancellation_reason,review_reason,shipping_provider"""
PREPAID_LIMIT_PAISE = 100_000_000


def settings_for(db, company_id: str, require_enabled=True):
    row = db.execute(text("select * from checkout_settings where company_id=:company"), {"company": company_id}).mappings().first()
    if not row or (require_enabled and not row["enabled"]):
        raise HTTPException(409, "Online checkout is not enabled for this store")
    return dict(row)


POLICY_COLUMNS = """company_id, enabled, shipping_paise, pickup_location, prepaid_enabled, shipping_sac, shipping_gst_rate, cod_enabled,
    cod_limit, cod_approval_hours, cod_overdue_days, cod_serviceable_pincodes, pickup_enabled, pickup_hold_hours,
    pickup_reminder_hours, prepaid_hold_minutes, shipping_provider"""
POLICY_KEYS = frozenset(column.strip() for column in POLICY_COLUMNS.split(","))


def checkout_policy(db, company_id: str, *, require_enabled=False) -> dict:
    """Policy columns only; safe to read with the tenant runtime role (credentials are not granted)."""
    row = db.execute(text(f"select {POLICY_COLUMNS} from checkout_settings where company_id=:company"),
                     {"company": company_id}).mappings().first()
    if require_enabled and (not row or not row["enabled"]):
        raise HTTPException(409, "Online checkout is not enabled for this store")
    if not row:
        raise HTTPException(409, "Online checkout has not been set up for this store")
    return dict(row)


def find_online_store(db, company_id: str) -> dict | None:
    row = db.execute(text("""select o.id, o.code, o.name, o.state_code, o.gst_number, o.settlement_account_id,
            o.fulfilment_store_id, w.code as warehouse_code, w.state_code as warehouse_state
        from stores o join stores w on w.id=o.fulfilment_store_id
        where o.company_id=:company and o.kind='online' and o.is_active and w.is_active and w.holds_stock
        order by o.created_at limit 1"""), {"company": company_id}).mappings().first()
    return dict(row) if row else None


def checkout_availability(db, company_id: str, settings) -> dict:
    online_ready = find_online_store(db, company_id) is not None
    reason = ("Online checkout has not been set up." if not settings else
              "Online checkout is switched off." if not settings["enabled"] else
              "Configure an active Online store with an active fulfilment warehouse or shop in Stores." if not online_ready else None)
    return {"enabled": reason is None, "disabled_reason": reason, "online_store_ready": online_ready}


def online_store(db, company_id: str) -> dict:
    """The company's online channel store and the warehouse it fulfils from."""
    row = find_online_store(db, company_id)
    if not row:
        raise HTTPException(409, "Online checkout needs an active online store with a fulfilment warehouse in Company Setup")
    return row


def pickup_store(db, company_id: str, store_id: str) -> dict:
    row = db.execute(text("""select id, code, name, address, state_code, gst_number, pincode, whatsapp_number
        from stores where company_id=:company and id=:id and is_active and holds_stock and allows_pickup"""),
        {"company": company_id, "id": store_id}).mappings().first()
    if not row:
        raise HTTPException(422, "Choose an active store that offers pickup")
    return dict(row)


def price_item(db, company_id: str, item, stock_store_id: str):
    product_id = str(item.product_id)
    product = db.execute(text("""select * from products where id=:id and company_id=:company
        and is_active=true and catalog_visible=true for update"""),
        {"id": product_id, "company": company_id}).mappings().first()
    if not product:
        raise HTTPException(422, "Choose an active product from this store")
    if item.quantity < product["minimum_order_quantity"]:
        raise HTTPException(422, f"Minimum order for {product['name']} is {product['minimum_order_quantity']} units per size / colour.")
    variant = None
    if item.variant_id:
        variant = db.execute(text("select * from product_variants where id=:id and product_id=:product and is_active=true"),
                             {"id": item.variant_id, "product": product_id}).mappings().first()
        if not variant:
            raise HTTPException(422, "Choose a variant belonging to this product")
    elif db.execute(text("select 1 from product_variants where product_id=:product and is_active=true limit 1"),
                    {"product": product_id}).first():
        raise HTTPException(422, "Select a product variant before checkout")
    if not product["hsn_code"] and db.execute(
        text("select gst_registered from companies where id=:company"), {"company": company_id}
    ).scalar_one():
        raise HTTPException(422, f"{product['name']} needs an HSN/SAC code before it can be sold online")
    selected = variant if variant and variant["pricing_mode"] != "inherit" else product
    vendor_id = (variant["preferred_vendor_id"] if variant else None) or product["preferred_vendor_id"]
    mrp = variant["mrp"] if variant else product["mrp"]
    if vendor_id:
        mrp = db.execute(text("""select offer.mrp from vendor_contributions offer join parties vendor on vendor.id=offer.vendor_id
            where offer.product_id=:product and offer.variant_id is not distinct from cast(:variant as uuid)
            and offer.vendor_id=:vendor and offer.is_active=true and vendor.is_active=true and vendor.company_id=:company
            order by offer.created_at,offer.id limit 1"""),
            {"product": product_id, "variant": item.variant_id, "vendor": vendor_id, "company": company_id}).scalar_one_or_none()
    price = resolve_catalog_price(mrp, selected["selling_price"], selected["discount_percent"], selected["pricing_mode"])["catalog_price"]
    if price is None or price <= 0:
        raise HTTPException(422, "This item requires a quote and cannot be purchased online")
    paise = int((price * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    variant_id = str(item.variant_id) if item.variant_id else None
    stock = db.execute(text("""select coalesce(sum(quantity),0) from stock_balances where company_id=:company
        and store_id=:store and product_id=:product and variant_id is not distinct from cast(:variant as uuid)"""),
        {"company": company_id, "store": stock_store_id, "product": product_id, "variant": variant_id}).scalar_one()
    if stock - reserved_stock(db, company_id, product_id, variant_id, stock_store_id) < item.quantity:
        raise HTTPException(409, "Not enough available stock for " + product["name"])
    return {"product_id": product_id, "variant_id": variant_id,
            "name": product["name"] + (f" - {variant['variant_name']}" if variant else ""),
            "sku": (variant["sku"] if variant else product["sku"]) or str(item.variant_id or item.product_id),
            "hsn": product["hsn_code"], "quantity": item.quantity, "unit_paise": paise}


def quote_order(db, settings: dict, company_id: str, payload):
    """Price the cart against the store that will actually hold the stock for this order mode."""
    channel = online_store(db, company_id)
    if payload.fulfilment_method == "pickup":
        pickup = pickup_store(db, company_id, str(payload.pickup_store_id))
        if payload.payment_method == "cod":
            raise HTTPException(422, "Cash on delivery applies to delivery orders; choose pay at pickup instead")
        if not settings["pickup_enabled"]:
            raise HTTPException(409, "Store pickup is not enabled")
    else:
        pickup = None
        if payload.payment_method == "pay_at_pickup":
            raise HTTPException(422, "Pay at pickup requires a pickup order")
    if payload.payment_method == "prepaid" and not settings["prepaid_enabled"]:
        raise HTTPException(409, "Online payment is not enabled")
    if payload.payment_method == "cod" and not settings["cod_enabled"]:
        raise HTTPException(409, "Cash on delivery is not enabled")
    # Pay-at-pickup sells the chosen shop's own stock; prepaid and COD are fulfilled from the warehouse.
    stock_store_id = str(pickup["id"]) if payload.payment_method == "pay_at_pickup" else str(channel["fulfilment_store_id"])
    keys = [(str(item.product_id), str(item.variant_id or "")) for item in payload.items]
    if len(set(keys)) != len(keys):
        raise HTTPException(422, "Combine duplicate cart entries into a single quantity")
    items = [price_item(db, company_id, item, stock_store_id)
             for item in sorted(payload.items, key=lambda item: (str(item.product_id), str(item.variant_id or "")))]
    subtotal = sum(item["unit_paise"] * item["quantity"] for item in items)
    shipping = 0 if payload.fulfilment_method == "pickup" else settings["shipping_paise"]
    total = subtotal + shipping
    if payload.payment_method == "cod":
        if Decimal(total) / 100 > Decimal(settings["cod_limit"]):
            raise HTTPException(422, f"Cash on delivery is limited to INR {Decimal(settings['cod_limit']):.2f} per order")
        serviceable = settings.get("cod_serviceable_pincodes") or []
        if serviceable and payload.address.pincode not in serviceable:
            raise HTTPException(422, "Cash on delivery is not available for this pincode")
    return {"store": channel, "pickup": pickup, "items": items, "subtotal_paise": subtotal, "shipping_paise": shipping,
            "total_paise": total, "stock_store_id": stock_store_id}


def create_order(db, identity_db, company_id: str, shopper_id: str, payload):
    # Serialize retries for the same shopper as well as stock allocation across shoppers.
    db.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"), {"key": company_id + ":" + shopper_id})
    request_hash = hashlib.sha256(payload.model_dump_json(exclude={"request_key"}).encode()).hexdigest()
    existing = db.execute(text(f"select {ORDER_COLUMNS},request_hash from shop_orders where company_id=:company and shopper_id=:shopper and request_key=:key"),
                          {"company": company_id, "shopper": shopper_id, "key": payload.request_key}).mappings().first()
    if existing:
        if existing["request_hash"] != request_hash:
            raise HTTPException(409, "This checkout request was already used with different details")
        return public_order(existing)
    settings = settings_for(identity_db, company_id)
    quote = quote_order(db, {key: value for key, value in settings.items() if key in POLICY_KEYS},
                        company_id, payload)
    total = quote["total_paise"]
    if payload.expected_total_paise != total:
        raise HTTPException(409, "The order total changed. Refresh the quote before paying.")
    if total > PREPAID_LIMIT_PAISE:
        raise HTTPException(422, "Order total exceeds the online checkout limit")
    order_id = str(uuid4())
    now = datetime.now(timezone.utc)
    values = {"id": order_id, "company": company_id, "shopper": shopper_id, "key": payload.request_key, "hash": request_hash,
              "items": json.dumps(quote["items"]), "address": payload.address.model_dump_json(),
              "subtotal": quote["subtotal_paise"], "shipping": quote["shipping_paise"], "total": total,
              "key_id": None, "credentials": None, "pickup": settings["pickup_location"], "provider_id": None,
              "status": None, "payment": payload.payment_method, "fulfilment": payload.fulfilment_method,
              "store": str(quote["store"]["id"]), "pickup_store": str(quote["pickup"]["id"]) if quote["pickup"] else None,
              "expires": None, "shipping_provider": settings["shipping_provider"]}
    if payload.payment_method == "prepaid":
        credentials = providers.decrypt_credentials(company_id, settings["credentials"])
        provider_order = providers.provider_request("razorpay", "POST", "/orders", credentials,
            {"amount": total, "currency": "INR", "receipt": order_id, "notes": {"tenali_order_id": order_id}})
        if (not isinstance(provider_order.get("id"), str) or not provider_order["id"].startswith("order_")
                or provider_order.get("amount") != total or provider_order.get("currency") != "INR"):
            raise HTTPException(502, "Razorpay returned an invalid order")
        values.update(key_id=credentials["razorpay_key_id"], credentials=settings["credentials"], provider_id=provider_order["id"],
                      status="awaiting_payment", expires=now + timedelta(minutes=settings["prepaid_hold_minutes"]))
    elif payload.payment_method == "cod":
        values.update(status="cod_requested", expires=now + timedelta(hours=settings["cod_approval_hours"]))
    else:
        values.update(status="confirmed", expires=now + timedelta(hours=settings["pickup_hold_hours"]))
    row = db.execute(text(f"""insert into shop_orders(id,company_id,shopper_id,request_key,request_hash,items,address,
        subtotal_paise,shipping_paise,total_paise,provider_key_id,credentials,pickup_location,razorpay_order_id,
        status,payment_method,fulfilment_method,store_id,pickup_store_id,expires_at,shipping_provider)
        values(:id,:company,:shopper,:key,:hash,cast(:items as jsonb),cast(:address as jsonb),:subtotal,:shipping,:total,
        :key_id,:credentials,:pickup,:provider_id,:status,:payment,:fulfilment,:store,:pickup_store,:expires,:shipping_provider) returning {ORDER_COLUMNS}"""),
        values).mappings().one()
    db.commit()
    identity_db.commit()
    return public_order(row)


def public_order(row):
    return {key: row[key] for key in [part.strip() for part in ORDER_COLUMNS.replace("\n", "").split(",")]}


def _payment_order(db, company_id: str, order_id: str, shopper_id: str | None = None, *, lock=False):
    query = f"select {ORDER_COLUMNS},shopper_id from shop_orders where company_id=:company and id=:id"
    params = {"company": company_id, "id": order_id}
    if shopper_id is not None:
        query += " and shopper_id=:shopper"
        params["shopper"] = shopper_id
    if lock:
        query += " for update"
    row = db.execute(text(query), params).mappings().first()
    if not row:
        raise HTTPException(404, "Order not found")
    return row


def _require_identity_read_committed(identity_db, action: str):
    if identity_db.execute(text("show transaction_isolation")).scalar_one() != "read committed":
        raise HTTPException(422, f"{action} requires READ COMMITTED identity isolation")


def _payment_credentials(identity_db, company_id: str, order_id: str, *, action="Online payment"):
    _require_identity_read_committed(identity_db, action)
    row = identity_db.execute(text("""select credentials from shop_orders
        where company_id=:company and id=:id"""), {"company": company_id, "id": order_id}).mappings().first()
    if not row:
        raise HTTPException(404, "Order not found")
    return row["credentials"]


def confirm_payment(db, identity_db, company_id: str, order_id: str, payment_id: str,
                    signature: str | None = None, *, shopper_id: str | None = None,
                    expected_order_id: str | None = None,
                    expected_provider: tuple[str, str] | None = None):
    from app.services.shop_orders_service import post_prepaid_advance
    if db is identity_db:
        raise HTTPException(500, "Payment verification requires separate database sessions")
    row = _payment_order(db, company_id, order_id, shopper_id)
    if row["payment_method"] != "prepaid" or not row["razorpay_order_id"]:
        raise HTTPException(409, "This order is not paid online")
    if expected_order_id is not None and row["razorpay_order_id"] != expected_order_id:
        raise HTTPException(409, "Order payment details changed during verification; retry reconciliation")
    snapshot = _payment_credentials(identity_db, company_id, order_id)
    if expected_provider is not None and (row["razorpay_order_id"], snapshot) != expected_provider:
        raise HTTPException(409, "Order payment details changed during verification; retry reconciliation")
    credentials = providers.decrypt_credentials(company_id, snapshot)
    if signature:
        providers.verify_signature(credentials["razorpay_key_secret"], (row["razorpay_order_id"] + "|" + payment_id).encode(), signature)
    providers.captured_payment(credentials, row["razorpay_order_id"], payment_id, row["total_paise"])
    verified = {key: row[key] for key in ("payment_method", "razorpay_order_id", "total_paise")}
    from app.services.period_lock_service import lock_period_for_write
    lock_period_for_write(db, company_id, "Online payment")
    row = _payment_order(db, company_id, order_id, shopper_id, lock=True)
    # Other transactions cannot change the locked row; READ COMMITTED sees their latest committed snapshot.
    if (any(row[key] != value for key, value in verified.items())
            or _payment_credentials(identity_db, company_id, order_id) != snapshot):
        raise HTTPException(409, "Order payment details changed during verification; retry reconciliation")
    if row["razorpay_payment_id"]:
        if row["razorpay_payment_id"] != payment_id:
            raise HTTPException(409, "Order already has a different payment; contact the store")
        return public_order(row)
    if row["status"] not in {"awaiting_payment", "expired", "cancelled"}:
        raise HTTPException(409, "This order can no longer accept a payment")
    for product_id in sorted({str(item["product_id"]) for item in row["items"]}):
        db.execute(text("select id from products where company_id=:company and id=:id for update"),
                   {"company": company_id, "id": product_id})
    # Money has been captured: record it as a customer advance in the online store's clearing account.
    # Stock is booked and the invoice is created at dispatch, when the ship-from store is known.
    result = db.execute(text(f"""update shop_orders set
        review_reason=case when status in ('expired','cancelled') or (expires_at is not null and expires_at<=now())
            then 'Payment arrived after the stock hold ended or the order was cancelled. Review stock and fulfilment before dispatch or refund.'
            else review_reason end,
        status=case when status in ('expired','cancelled') or (expires_at is not null and expires_at<=now())
            then 'fulfilment_review' else 'paid' end,
        razorpay_payment_id=:payment,paid_at=now(),expires_at=null
        where company_id=:company and id=:id returning {ORDER_COLUMNS}"""),
        {"company": company_id, "id": order_id, "payment": payment_id}).mappings().one()
    post_prepaid_advance(db, company_id, dict(result))
    db.commit()
    return public_order(_payment_order(db, company_id, order_id, shopper_id))


def reconcile_payment(db, identity_db, company_id: str, order_id: str, *, shopper_id: str | None = None):
    if db is identity_db:
        raise HTTPException(500, "Payment verification requires separate database sessions")
    row = _payment_order(db, company_id, order_id, shopper_id)
    if row["razorpay_payment_id"]:
        return public_order(row)
    snapshot = _payment_credentials(identity_db, company_id, order_id)
    credentials = providers.decrypt_credentials(company_id, snapshot)
    response = providers.provider_request("razorpay", "GET", "/orders/" + row["razorpay_order_id"] + "/payments", credentials)
    payments = response.get("items")
    if not isinstance(payments, list):
        raise HTTPException(502, "Razorpay returned an invalid payment list")
    captured = [payment for payment in payments if payment.get("status") == "captured"]
    if len(captured) != 1 or not isinstance(captured[0].get("id"), str):
        raise HTTPException(409, "No single captured payment was confirmed. Check Razorpay before paying again.")
    payment_id = captured[0]["id"]
    if not payment_id.startswith("pay_") or not payment_id[4:].isalnum():
        raise HTTPException(502, "Razorpay returned an invalid payment ID")
    return confirm_payment(db, identity_db, company_id, order_id, payment_id, shopper_id=shopper_id,
                           expected_provider=(row["razorpay_order_id"], snapshot))


AFTER_DISPATCH = {"dispatched", "delivered"}
PENDING_MARKER = "Shiprocket submission in progress. If this persists, recover it in Shiprocket using the Tenali order ID."
UNCERTAIN_MARKER = "Provider response uncertain. Reconcile in Shiprocket using the Tenali order ID."
# Only these markers mean a shipment may exist; other shipping errors record a definite Shiprocket rejection.
UNCERTAIN_MARKERS = {PENDING_MARKER, UNCERTAIN_MARKER}


def _shipment_lock_key(company_id: str, order_id: str) -> str:
    return f"shiprocket-submission:{company_id}:{order_id}"


@contextmanager
def _shipment_submission_guard(db, identity_db, company_id: str, order_id: str):
    if identity_db is None or db is identity_db:
        raise HTTPException(500, "Shipment submission requires separate database sessions")
    connection = identity_db.connection()
    key = _shipment_lock_key(company_id, order_id)
    if not connection.execute(text("select pg_try_advisory_lock(hashtextextended(:key,0))"),
                              {"key": key}).scalar_one():
        raise HTTPException(409, "A Shiprocket operation is already in progress for this order")
    try:
        yield
    finally:
        try:
            if not connection.execute(text("select pg_advisory_unlock(hashtextextended(:key,0))"),
                                      {"key": key}).scalar_one():
                raise RuntimeError("Shipment submission lock was lost")
        except BaseException:
            connection.invalidate()
            raise


def _shipment_transaction_guard(db, company_id: str, order_id: str):
    if not db.execute(text("select pg_try_advisory_xact_lock(hashtextextended(:key,0))"),
                      {"key": _shipment_lock_key(company_id, order_id)}).scalar_one():
        raise HTTPException(409, "A Shiprocket operation is already in progress for this order")


def _shipment_order(db, company_id: str, order_id: str):
    return db.execute(text(f"""select {ORDER_COLUMNS},shopper_id,pickup_location from shop_orders
        where company_id=:company and id=:id for update"""),
        {"company": company_id, "id": order_id}).mappings().first()


def _late_shipment(row) -> bool:
    """A Shiprocket order dispatched (or marked delivered) before it was ever booked with Shiprocket."""
    return (row["status"] in AFTER_DISPATCH and not row.get("shiprocket_order_id") and row["fulfilment_method"] == "delivery"
            and row["payment_method"] in {"prepaid", "cod"})


def create_shipment(db, identity_db, company_id: str, order_id: str, package):
    with _shipment_submission_guard(db, identity_db, company_id, order_id):
        return _create_shipment(db, identity_db, company_id, order_id, package)


def _create_shipment(db, identity_db, company_id: str, order_id: str, package):
    row = _shipment_order(db, company_id, order_id)
    if not row:
        raise HTTPException(404, "Order not found")
    if row["shipping_provider"] != "shiprocket":
        raise HTTPException(409, "This order uses self-shipping. Dispatch it with your own courier instead.")
    if row["status"] == "shipment_booked" or (row["status"] in AFTER_DISPATCH and row.get("shiprocket_order_id")):
        return public_order(row)
    late = _late_shipment(row)
    if late and row.get("shipping_error") in UNCERTAIN_MARKERS:
        raise HTTPException(409, "A previous Shiprocket submission is unconfirmed. Find the order in Shiprocket using the Tenali order ID and recover it instead of resubmitting.")
    if not late and (row["fulfilment_method"] != "delivery" or row["status"] not in {"paid", "confirmed"} or (row["status"] == "confirmed" and row["payment_method"] != "cod")):
        raise HTTPException(409, "Only paid or approved cash-on-delivery delivery orders can be submitted. Reconcile any pending shipment before retrying.")
    if (row["provider_key_id"] or "").startswith("rzp_test_"):
        raise HTTPException(409, "This is a Razorpay test payment. Test orders cannot create real Shiprocket shipments.")
    snapshot = _payment_credentials(identity_db, company_id, order_id, action="Shiprocket")
    credentials = providers.decrypt_credentials(company_id, snapshot or settings_for(identity_db, company_id, False)["credentials"])
    if not credentials.get("shiprocket_email") or not credentials.get("shiprocket_password"):
        raise HTTPException(409, "Save Shiprocket API-user credentials before booking this order.")
    shopper_email = identity_db.execute(text("select email from shopper_accounts where company_id=:company and id=:shopper"),
                                        {"company": company_id, "shopper": row["shopper_id"]}).scalar_one()
    address = row["address"]
    payload = {
        "order_id": str(row["id"]), "order_date": row["created_at"].strftime("%Y-%m-%d %H:%M"),
        "pickup_location": row["pickup_location"], "billing_customer_name": address["name"],
        "billing_last_name": "", "billing_address": address["address"], "billing_city": address["city"],
        "billing_pincode": address["pincode"], "billing_state": address["state"], "billing_country": "India",
        "billing_email": shopper_email, "billing_phone": address["phone"], "shipping_is_billing": True,
        "order_items": [{"name": item["name"], "sku": item["sku"], "units": item["quantity"],
                         "selling_price": item["unit_paise"] / 100} for item in row["items"]],
        "payment_method": "COD" if row["payment_method"] == "cod" else "Prepaid", "sub_total": row["subtotal_paise"] / 100,
        "shipping_charges": row["shipping_paise"] / 100,
        # Shiprocket's adhoc API names the package width "breadth".
        "weight": float(package.weight), "length": float(package.length), "breadth": float(package.width), "height": float(package.height),
    }
    token = providers.provider_request("shiprocket", "POST", "/auth/login", {}, {
        "email": credentials["shiprocket_email"], "password": credentials["shiprocket_password"]}).get("token")
    if not isinstance(token, str) or not token:
        raise HTTPException(502, "Shiprocket authentication failed")
    # Persist uncertainty before the external side effect; never automatically duplicate a shipment.
    # Late orders stay dispatched (an unconfirmed "delivered" is undone); the marker blocks blind resubmission.
    db.execute(text("""update shop_orders set status=:status,delivered_at=case when :late then null else delivered_at end,
        shipping_error=:marker,credentials=:credentials where company_id=:company and id=:id"""),
               {"company": company_id, "id": order_id, "late": late, "status": "dispatched" if late else "shipping_pending",
                "marker": PENDING_MARKER if late else None,
                "credentials": providers.encrypt_credentials(company_id, credentials)})
    db.commit()
    try:
        shipment = providers.provider_request("shiprocket", "POST", "/orders/create/adhoc", {"token": token}, payload)
        if not shipment.get("order_id") or not shipment.get("shipment_id"):
            raise HTTPException(502, "Shiprocket did not confirm the shipment. Reconcile it before retrying.")
    except HTTPException as error:
        if getattr(error, "provider_status", None) in providers.DEFINITE_REJECTIONS:
            # Shiprocket refused the request, so nothing was created: restore the order and keep its reason for staff.
            db.execute(text("""update shop_orders set status=:status,shipping_error=:reason where company_id=:company and id=:id"""),
                       {"company": company_id, "id": order_id, "status": "dispatched" if late else row["status"],
                        "reason": str(error.detail)[:1000]})
        else:
            db.execute(text("update shop_orders set shipping_error=:marker where company_id=:company and id=:id"),
                       {"company": company_id, "id": order_id, "marker": UNCERTAIN_MARKER})
        db.commit()
        raise
    result = db.execute(text(f"""update shop_orders set status=:status,
        shiprocket_order_id=:provider,shipment_id=:shipment,shipping_error=null where company_id=:company and id=:id returning {ORDER_COLUMNS}"""),
        {"company": company_id, "id": order_id, "status": "dispatched" if late else "shipment_booked",
         "provider": shipment["order_id"], "shipment": shipment["shipment_id"]}).mappings().one()
    db.commit()
    return public_order(result)


def reconcile_shipment(db, company_id: str, order_id: str, provider_order_id: int, identity_db=None):
    _shipment_transaction_guard(db, company_id, order_id)
    row = _shipment_order(db, company_id, order_id)
    if not row or row["shipping_provider"] != "shiprocket" or row["fulfilment_method"] != "delivery" \
            or row["status"] not in {"shipping_pending", "shipment_booked", *AFTER_DISPATCH}:
        raise HTTPException(409, "No shipment is pending reconciliation")
    if identity_db is None or db is identity_db:
        raise HTTPException(500, "Shipment recovery requires separate database sessions")
    saved = _payment_credentials(identity_db, company_id, order_id, action="Shiprocket")
    saved = saved or settings_for(identity_db, company_id, False)["credentials"]
    credentials = providers.decrypt_credentials(company_id, saved) if saved else {}
    if not credentials.get("shiprocket_email") or not credentials.get("shiprocket_password"):
        raise HTTPException(409, "Save Shiprocket API-user credentials before recovering this shipment.")
    token = providers.provider_request("shiprocket", "POST", "/auth/login", {}, {
        "email": credentials["shiprocket_email"], "password": credentials["shiprocket_password"]}).get("token")
    if not isinstance(token, str) or not token:
        raise HTTPException(502, "Shiprocket authentication failed")
    remote = providers.provider_request("shiprocket", "GET", f"/orders/show/{provider_order_id}", {"token": token}).get("data", {})
    if str(remote.get("channel_order_id")) != str(row["id"]):
        raise HTTPException(409, "The Shiprocket order does not belong to this Tenali order")
    shipments = remote.get("shipments") or []
    shipment = shipments[0] if isinstance(shipments, list) and shipments else shipments
    if not isinstance(shipment, dict) or not shipment.get("id"):
        raise HTTPException(409, "Shiprocket has not confirmed a shipment")
    late = _late_shipment(row)
    status = "dispatched" if late else row["status"] if row["status"] in AFTER_DISPATCH else "shipment_booked"
    result = db.execute(text(f"""update shop_orders set status=:status,delivered_at=case when :late then null else delivered_at end,
        shiprocket_order_id=:provider,shipment_id=:shipment,awb=:awb,courier=:courier,shipping_error=null
        where company_id=:company and id=:id returning {ORDER_COLUMNS}"""),
        {"company": company_id, "id": order_id, "status": status, "late": late, "provider": provider_order_id, "shipment": shipment["id"],
         "awb": shipment.get("awb"), "courier": shipment.get("courier")}).mappings().one()
    db.commit()
    return public_order(result)


TRACKING_SYNC_SECONDS = 120
_tracking_synced_at: dict[str, datetime] = {}


def _shipment_tracking(remote: dict) -> tuple[str | None, str | None]:
    shipments = remote.get("shipments") or []
    shipment = shipments[0] if isinstance(shipments, list) and shipments else shipments
    shipment = shipment if isinstance(shipment, dict) else {}
    awb_data = remote.get("awb_data") if isinstance(remote.get("awb_data"), dict) else {}
    awb = shipment.get("awb") or awb_data.get("awb")
    courier = shipment.get("courier") or remote.get("courier_name")
    return (str(awb)[:120] if awb else None), (str(courier)[:120] if courier else None)


def sync_tracking(db, identity_db, company_id: str, limit: int = 10):
    """Pull AWB/courier from Shiprocket for booked orders still waiting on them; throttled per workspace."""
    now = datetime.now(timezone.utc)
    last = _tracking_synced_at.get(company_id)
    if last and (now - last).total_seconds() < TRACKING_SYNC_SECONDS:
        return {"checked": 0, "updated": 0, "throttled": True}
    _tracking_synced_at[company_id] = now
    rows = db.execute(text("""select id,shiprocket_order_id,shipment_id from shop_orders where company_id=:company
        and shipping_provider='shiprocket' and shiprocket_order_id is not null and coalesce(awb,'')=''
        and status in ('shipment_booked','dispatched') order by created_at desc limit :limit"""),
        {"company": company_id, "limit": limit}).mappings().all()
    if not rows:
        return {"checked": 0, "updated": 0, "throttled": False}
    if identity_db is None or db is identity_db:
        raise HTTPException(500, "Shipment tracking requires separate database sessions")
    _require_identity_read_committed(identity_db, "Shipment tracking")
    saved = settings_for(identity_db, company_id, False)["credentials"]
    credentials = providers.decrypt_credentials(company_id, saved) if saved else {}
    if not credentials.get("shiprocket_email") or not credentials.get("shiprocket_password"):
        return {"checked": 0, "updated": 0, "throttled": False}
    try:
        token = providers.provider_request("shiprocket", "POST", "/auth/login", {}, {
            "email": credentials["shiprocket_email"], "password": credentials["shiprocket_password"]}).get("token")
    except HTTPException:
        logger.warning("Shiprocket tracking sync login failed for company %s", company_id)
        return {"checked": 0, "updated": 0, "throttled": False}
    if not isinstance(token, str) or not token:
        return {"checked": 0, "updated": 0, "throttled": False}
    updated = 0
    settings_locked = False
    for row in rows:
        try:
            remote = providers.provider_request("shiprocket", "GET", f"/orders/show/{row['shiprocket_order_id']}", {"token": token}).get("data") or {}
        except HTTPException:
            logger.warning("Shiprocket tracking sync failed for order %s", row["id"])
            continue
        if not isinstance(remote, dict) or str(remote.get("channel_order_id")) != str(row["id"]):
            continue
        awb, courier = _shipment_tracking(remote)
        if not awb:
            continue
        if not settings_locked:
            current = identity_db.execute(text("""select credentials from checkout_settings
                where company_id=:company for share"""), {"company": company_id}).scalar_one_or_none()
            if current != saved:
                raise HTTPException(409, "Shiprocket settings changed during tracking; retry synchronization")
            settings_locked = True
        updated += db.execute(text("""update shop_orders set awb=:awb,courier=coalesce(:courier,courier)
            where company_id=:company and id=:id and coalesce(awb,'')=''
              and shipping_provider='shiprocket' and shiprocket_order_id=:provider
              and shipment_id is not distinct from :shipment
              and status in ('shipment_booked','dispatched')"""),
            {"company": company_id, "id": row["id"], "provider": row["shiprocket_order_id"],
             "shipment": row["shipment_id"], "awb": awb, "courier": courier}).rowcount or 0
    db.commit()
    return {"checked": len(rows), "updated": updated, "throttled": False}


def release_shipment(db, company_id: str, order_id: str):
    """Staff confirmed the Tenali order is absent in Shiprocket, so an unconfirmed submission may be retried."""
    _shipment_transaction_guard(db, company_id, order_id)
    row = _shipment_order(db, company_id, order_id)
    if not row or row["shipping_provider"] != "shiprocket" or row.get("shiprocket_order_id"):
        raise HTTPException(409, "No unconfirmed Shiprocket submission to release")
    late = _late_shipment(row)
    if late and row.get("shipping_error") in UNCERTAIN_MARKERS:
        status = "dispatched"
    elif row["status"] == "shipping_pending":
        status = "confirmed" if row["payment_method"] == "cod" else "paid"
    else:
        raise HTTPException(409, "No unconfirmed Shiprocket submission to release")
    result = db.execute(text(f"""update shop_orders set status=:status,shipping_error=null,
        delivered_at=case when :late then null else delivered_at end where company_id=:company and id=:id returning {ORDER_COLUMNS}"""),
        {"company": company_id, "id": order_id, "status": status, "late": late}).mappings().one()
    db.commit()
    return public_order(result)
