"""Cost arithmetic for a future, explicitly enabled perpetual inventory ledger.

This module does not read or modify operational stock, post GL vouchers, or
persist events. Callers must not use it as an accounting integration on its own.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from uuid import UUID

QTY_SCALE = Decimal("0.001")
MONEY_SCALE = Decimal("0.01")
MAX_QTY = Decimal("99999999999.999")
MAX_MONEY = Decimal("999999999999.99")
ZERO_QTY = Decimal("0.000")
ZERO_MONEY = Decimal("0.00")


def _number(value, scale: Decimal, maximum: Decimal, label: str) -> Decimal:
    if isinstance(value, (float, bool)):
        raise ValueError(f"{label} must be an exact decimal, not a float")
    try:
        number = Decimal(value)
        if not number.is_finite() or number < 0 or number > maximum:
            raise ValueError(f"Invalid {label}")
        with localcontext() as ctx:
            ctx.prec = 50
            rounded = number.quantize(scale)
        if rounded != number:
            raise ValueError(f"Too many decimal places in {label}")
        return abs(rounded) if not rounded else rounded
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"Invalid {label}") from exc


@dataclass(frozen=True)
class Pool:
    company_id: UUID
    store_id: UUID
    product_id: UUID
    variant_id: UUID | None = None

    def __post_init__(self):
        if any(not isinstance(value, UUID) for value in (self.company_id, self.store_id, self.product_id)):
            raise ValueError("Pool company, store and product identities must be UUIDs")
        if self.variant_id is not None and not isinstance(self.variant_id, UUID):
            raise ValueError("Pool variant identity must be a UUID")


@dataclass(frozen=True)
class Balance:
    pool: Pool
    quantity: Decimal
    value: Decimal
    last_date: date | None
    last_event_id: UUID | None

    def __post_init__(self):
        quantity = _number(self.quantity, QTY_SCALE, MAX_QTY, "quantity")
        value = _number(self.value, MONEY_SCALE, MAX_MONEY, "value")
        if not quantity and value:
            raise ValueError("An empty pool cannot retain value")
        if (self.last_date is None) != (self.last_event_id is None):
            raise ValueError("Event date and identity must both be present")
        if self.last_event_id is None and (quantity or value):
            raise ValueError("Opening quantity and value require an explicit event")
        object.__setattr__(self, "quantity", quantity)
        object.__setattr__(self, "value", value)


@dataclass(frozen=True)
class Event:
    id: UUID
    kind: str
    effective_date: date
    before: Balance
    after: Balance
    quantity: Decimal
    value: Decimal
    reversal_of: UUID | None = None


def empty(pool: Pool) -> Balance:
    return Balance(pool, ZERO_QTY, ZERO_MONEY, None, None)


def _check(balance: Balance, event_id: UUID, effective_date: date) -> None:
    if not isinstance(event_id, UUID) or type(effective_date) is not date:
        raise ValueError("An event UUID and effective date are required")
    if balance.last_date and effective_date < balance.last_date:
        raise ValueError("Backdated inventory valuation requires a controlled rebuild")
    if balance.last_event_id == event_id:
        raise ValueError("Event identity already used")


def _event(balance: Balance, event_id: UUID, effective_date: date, kind: str,
           quantity: Decimal, value: Decimal, new_quantity: Decimal,
           new_value: Decimal, reversal_of: UUID | None = None) -> Event:
    after = Balance(balance.pool, new_quantity, new_value, effective_date, event_id)
    return Event(event_id, kind, effective_date, balance, after, quantity, value, reversal_of)


def opening(balance: Balance, event_id: UUID, effective_date: date,
            quantity, total_cost) -> Event:
    _check(balance, event_id, effective_date)
    if balance.last_event_id is not None:
        raise ValueError("Opening can only be recorded once")
    qty = _number(quantity, QTY_SCALE, MAX_QTY, "quantity")
    cost = _number(total_cost, MONEY_SCALE, MAX_MONEY, "total cost")
    return _event(balance, event_id, effective_date, "OPENING", qty, cost, qty, cost)


def receipt(balance: Balance, event_id: UUID, effective_date: date,
            quantity, total_cost) -> Event:
    _check(balance, event_id, effective_date)
    if balance.last_event_id is None:
        raise ValueError("An explicit opening is required")
    qty = _number(quantity, QTY_SCALE, MAX_QTY, "quantity")
    cost = _number(total_cost, MONEY_SCALE, MAX_MONEY, "total cost")
    if not qty:
        raise ValueError("Receipt quantity must be positive")
    with localcontext() as ctx:
        ctx.prec = 50
        return _event(balance, event_id, effective_date, "RECEIPT", qty, cost,
                      balance.quantity + qty, balance.value + cost)


def issue(balance: Balance, event_id: UUID, effective_date: date, quantity) -> Event:
    _check(balance, event_id, effective_date)
    if balance.last_event_id is None:
        raise ValueError("An explicit opening is required")
    qty = _number(quantity, QTY_SCALE, MAX_QTY, "quantity")
    if not qty or qty > balance.quantity:
        raise ValueError("Issue quantity must be positive and no greater than stock")
    with localcontext() as ctx:
        ctx.prec = 50
        cost = (balance.value if qty == balance.quantity else
                (balance.value * qty / balance.quantity).quantize(MONEY_SCALE, rounding=ROUND_HALF_UP))
        return _event(balance, event_id, effective_date, "ISSUE", qty, cost,
                      balance.quantity - qty, balance.value - cost)


def transfer(source: Balance, target: Balance, out_id: UUID, in_id: UUID,
             effective_date: date, quantity) -> tuple[Event, Event]:
    a, b = source.pool, target.pool
    if (a.company_id, a.product_id, a.variant_id) != (b.company_id, b.product_id, b.variant_id):
        raise ValueError("Transfer pools must belong to the same company and item")
    if a.store_id == b.store_id or out_id == in_id:
        raise ValueError("Transfer requires different stores and event identities")
    outgoing = issue(source, out_id, effective_date, quantity)
    incoming = receipt(target, in_id, effective_date, outgoing.quantity, outgoing.value)
    return outgoing, incoming


def _validate_reversible_event(original: Event) -> None:
    if (not isinstance(original, Event)
            or original.kind not in ("RECEIPT", "ISSUE")
            or original.reversal_of is not None
            or not isinstance(original.id, UUID)
            or type(original.effective_date) is not date
            or not isinstance(original.before, Balance)
            or not isinstance(original.after, Balance)
            or original.before.pool != original.after.pool
            or original.after.last_event_id != original.id
            or original.after.last_date != original.effective_date
            or original.before.last_event_id is None
            or original.before.last_event_id == original.id
            or (original.before.last_date is not None
                and original.effective_date < original.before.last_date)):
        raise ValueError("Only a valid latest receipt or issue can be reversed")

    quantity = _number(original.quantity, QTY_SCALE, MAX_QTY, "quantity")
    value = _number(original.value, MONEY_SCALE, MAX_MONEY, "value")
    if not quantity:
        raise ValueError("Reversible event quantity must be positive")

    with localcontext() as ctx:
        ctx.prec = 50
        if original.kind == "RECEIPT":
            valid = (original.after.quantity == original.before.quantity + quantity
                     and original.after.value == original.before.value + value)
        else:
            if quantity > original.before.quantity:
                raise ValueError("Reversible issue exceeds its original stock")
            expected_value = (
                original.before.value if quantity == original.before.quantity else
                (original.before.value * quantity / original.before.quantity)
                .quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)
            )
            valid = (value == expected_value
                     and original.after.quantity == original.before.quantity - quantity
                     and original.after.value == original.before.value - value)
    if not valid:
        raise ValueError("Reversible event does not match its before and after balances")


def reverse(current: Balance, original: Event, event_id: UUID, effective_date: date) -> Event:
    _check(current, event_id, effective_date)
    _validate_reversible_event(original)
    if current != original.after:
        raise ValueError("Only the latest event in a pool can be reversed safely")
    return _event(current, event_id, effective_date, "REVERSAL",
                  original.quantity, original.value, original.before.quantity,
                  original.before.value, original.id)
