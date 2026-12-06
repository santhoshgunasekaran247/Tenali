"""Roles, menu screens and View/Add/Edit/Delete permissions for team members.

Every member runs on a built-in base role (``tenant_memberships.role``: owner/admin/accountant/staff/viewer) that the
older database guards understand. On top of that, an ``access_roles`` row (Owner, Admin, Accountant, Sales, Purchase,
User or a custom role) decides which menu screens the member sees and what they may do on each.

The permissions are loaded with the session identity on every request, so changes apply immediately.
"""

from __future__ import annotations

import re
import threading

from fastapi import HTTPException
from sqlalchemy import text

from app.services.access import MODULES, SUPER_ROLES

OPERATIONS = ("view", "create", "update", "delete")
OPERATION_WORDS = {"create": "add", "update": "change", "delete": "cancel or delete", "view": "open"}

# Request path prefix (after /api) -> menu screens that cover it. Longest prefix wins; a write is allowed when any
# listed screen grants the operation. Paths not listed keep their existing checks.
WRITE_MENUS: tuple[tuple[str, tuple[str, ...]], ...] = tuple(sorted((
    ("/billing", ("sales",)),
    ("/billing/customers", ("sales", "contacts")),
    ("/billing/sale-returns", ("sales_returns",)),
    ("/general-ledger", ("gl_setup",)),
    ("/general-ledger/accounts", ("chart",)),
    ("/general-ledger/vouchers", ("journal",)),
    ("/general-ledger/stock-writeoffs", ("stock_writeoffs", "journal", "inventory")),
    ("/general-ledger/store-daily-closes", ("store_close",)),
    ("/general-ledger/product-sales", ("sales",)),
    ("/general-ledger/product-sales/defaults", ("gl_setup",)),
    ("/general-ledger/product-sale-returns", ("sales_returns",)),
    ("/general-ledger/product-purchases", ("purchases",)),
    ("/general-ledger/product-purchase-returns", ("purchase_returns",)),
    ("/general-ledger/test-goods-sales-invoices", ("sales",)),
    ("/general-ledger/test-sales-gst-invoices", ("sales",)),
    ("/general-ledger/test-purchase-gst", ("purchases",)),
    ("/general-ledger/test-inventory-receipt-reviews", ("purchases", "gl_setup")),
    ("/general-ledger/test-opening-balances", ("bank_accounts", "gl_setup")),
    ("/general-ledger/test-gst-refund", ("refunds",)),
    ("/general-ledger/test-vendor-refund", ("refunds",)),
    ("/purchases", ("purchases",)),
    ("/purchases/requests", ("purchase_requests",)),
    ("/inventory", ("inventory",)),
    ("/inventory/lookups", ("inventory", "brands", "categories")),
    ("/masters", ("hsn",)),
    ("/parties", ("contacts",)),
    ("/parties/online-customers", ("online_customers",)),
    ("/accounts", ("cash_bank", "bank_accounts")),
    ("/accounts/business-payments", ("expenses",)),
    ("/accounts/expense-gl", ("expenses",)),
    ("/accounts/card-settlements", ("card_settlements",)),
    ("/accounts/period-locks", ("gl_setup",)),
    ("/accounts/cash-gl", ("gl_setup",)),
    ("/collections", ("collections",)),
    ("/settlements", ("borrowing",)),
    ("/settlements/refunds", ("refunds",)),
    ("/reports", ("reports", "gl_setup")),
    ("/checkout-admin", ("online_orders",)),
    ("/bulk", ("bulk_upload",)),
), key=lambda item: -len(item[0])))

_DELETE_ACTIONS = {"cancel", "reverse", "decline-cod"}

# Reads that share a module with another screen but must follow that screen's own "See" permission
# (store purchase requests live under /purchases, yet a salesperson must not read purchase bills).
READ_MENUS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("/purchases/requests", ("purchase_requests",)),
    ("/purchases", ("purchases",)),
)


def _check_read(identity: dict, path: str) -> None:
    permissions = identity.get("permissions")
    if permissions is None:
        return
    for prefix, keys in READ_MENUS:
        if path == prefix or path.startswith(prefix + "/"):
            if any(permissions.get(key, {}).get("view") for key in keys):
                return
            raise HTTPException(403, f"Your role ({identity.get('role_name') or identity.get('role')}) cannot open "
                                     "this screen. Ask an administrator to change it in Users & Roles.")
_CREATE_ACTIONS = {"payments", "purchase", "receive", "partial-payouts", "stock", "variants", "offers", "merge",
                   "attachments", "drafts", "remind", "prepare"}

_menu_cache: list[dict] | None = None
_menu_lock = threading.Lock()


def menus(db) -> list[dict]:
    """The global menu list. It only changes through migrations, so it is cached for the process lifetime."""
    global _menu_cache
    if _menu_cache is None:
        with _menu_lock:
            if _menu_cache is None:
                _menu_cache = [dict(row) for row in db.execute(text("""select menu_key,label,group_name,path,module,
                    admin_only,operations,sort_order from access_menus order by sort_order""")).mappings()]
    return _menu_cache


def _full(menu: dict) -> dict:
    return {operation: operation in menu["operations"] for operation in OPERATIONS}


def _legacy(menu_rows: list[dict], role: str, modules) -> dict:
    """Members without an assigned role keep their old access: allowed modules, read-only for viewers."""
    result = {}
    for menu in menu_rows:
        if menu["admin_only"]:
            continue
        if menu["module"] and modules is not None and menu["module"] not in modules:
            continue
        grant = _full(menu)
        if role == "viewer" or not menu["module"]:
            grant = {"view": True, "create": False, "update": False, "delete": False}
        result[menu["menu_key"]] = grant
    return result


def attach(db, identity: dict) -> dict:
    """Add ``permissions``, ``role_key``, ``role_name`` and role-derived ``modules`` to a session identity."""
    menu_rows = menus(db)
    if identity["role"] in SUPER_ROLES:
        identity["permissions"] = {menu["menu_key"]: _full(menu) for menu in menu_rows}
        identity["role_key"] = identity.get("role_key") or identity["role"]
        identity["role_name"] = identity.get("role_name") or identity["role"].title()
        identity["modules"] = None
        return identity
    if not identity.get("access_role_id"):
        identity["permissions"] = _legacy(menu_rows, identity["role"], identity.get("modules"))
        identity["role_key"] = identity["role"]
        identity["role_name"] = {"staff": "Staff (old)", "viewer": "Read-only (old)"}.get(identity["role"],
                                                                                          identity["role"].title())
        return identity
    by_key = {menu["menu_key"]: menu for menu in menu_rows}
    rows = db.execute(text("""select menu_key,can_view,can_create,can_update,can_delete from access_role_permissions
        where company_id=:company and role_id=:role"""), {"company": str(identity["company_id"]),
                                                          "role": str(identity["access_role_id"])}).mappings()
    permissions = {}
    for row in rows:
        menu = by_key.get(row["menu_key"])
        if not menu or menu["admin_only"] or not row["can_view"]:
            continue
        permissions[row["menu_key"]] = {"view": True, "create": row["can_create"], "update": row["can_update"],
                                        "delete": row["can_delete"]}
    identity["permissions"] = permissions
    identity["modules"] = sorted({by_key[key]["module"] for key in permissions if by_key[key]["module"]})
    return identity


def operation_for(method: str, path: str) -> str:
    if method in {"GET", "HEAD", "OPTIONS"}:
        return "view"
    if method == "DELETE":
        return "delete"
    if method in {"PUT", "PATCH"}:
        return "update"
    last = path.rstrip("/").rsplit("/", 1)[-1]
    if last in _DELETE_ACTIONS:
        return "delete"
    if last in _CREATE_ACTIONS:
        return "create"
    # POST to a collection creates; POST to an action on an existing record (approve, settle, post...) changes it.
    segments = [part for part in path.strip("/").split("/") if part]
    if any(re.fullmatch(r"[0-9a-fA-F-]{32,36}", part) for part in segments[:-1]):
        return "update"
    if last in {"decision", "settle", "activate", "reopen", "default", "publish", "reconcile", "approvals", "post",
                "confirm-receipt", "mappings", "finish", "open", "start"}:
        return "update"
    return "create"


def check_write(identity: dict, path: str, method: str) -> None:
    """Block writes the member's role does not allow. Owners and admins are never blocked here."""
    if identity.get("role") in SUPER_ROLES:
        return
    if method in {"GET", "HEAD", "OPTIONS"}:
        _check_read(identity, path)
        return
    permissions = identity.get("permissions")
    if permissions is None:
        return
    for prefix, keys in WRITE_MENUS:
        if path == prefix or path.startswith(prefix + "/"):
            operation = operation_for(method, path)
            if any(permissions.get(key, {}).get(operation) for key in keys):
                return
            raise HTTPException(403, f"Your role ({identity.get('role_name') or identity.get('role')}) is not allowed "
                                     f"to {OPERATION_WORDS[operation]} here. Ask an administrator to change it in "
                                     "Users & Roles.")


# ---- administration -------------------------------------------------------------------------------------------

def seed_roles(db, company_id: str) -> None:
    db.execute(text("select public.tenali_seed_access_roles(cast(:company as uuid))"), {"company": company_id})


def role_by_id(db, company_id: str, role_id: str) -> dict:
    row = db.execute(text("""select id,role_key,name,description,base_role,is_system from access_roles
        where company_id=:company and id=:id"""), {"company": company_id, "id": role_id}).mappings().first()
    if not row:
        raise HTTPException(422, "Choose a role that belongs to this workspace")
    return dict(row)


def role_by_key(db, company_id: str, role_key: str) -> dict | None:
    row = db.execute(text("""select id,role_key,name,description,base_role,is_system from access_roles
        where company_id=:company and role_key=:key"""), {"company": company_id, "key": role_key}).mappings().first()
    return dict(row) if row else None


def roles_overview(db, company_id: str) -> dict:
    seed_roles(db, company_id)
    db.commit()
    menu_rows = menus(db)
    roles = [dict(row) for row in db.execute(text("""select role.id,role.role_key,role.name,role.description,
        role.base_role,role.is_system,
        (select count(*) from tenant_memberships member where member.company_id=role.company_id
            and member.access_role_id=role.id) as member_count
        from access_roles role where role.company_id=:company order by role.sort_order,role.name"""),
        {"company": company_id}).mappings()]
    grants = {}
    for row in db.execute(text("""select role_id,menu_key,can_view,can_create,can_update,can_delete
        from access_role_permissions where company_id=:company"""), {"company": company_id}).mappings():
        grants.setdefault(str(row["role_id"]), {})[row["menu_key"]] = {
            "view": row["can_view"], "create": row["can_create"], "update": row["can_update"],
            "delete": row["can_delete"]}
    for role in roles:
        role["editable"] = role["base_role"] not in SUPER_ROLES
        role["permissions"] = ({menu["menu_key"]: _full(menu) for menu in menu_rows} if not role["editable"]
                               else grants.get(str(role["id"]), {}))
    return {"roles": roles, "menus": menu_rows}


def save_permissions(db, company_id: str, role_id: str, permissions: dict[str, dict]) -> None:
    role = role_by_id(db, company_id, role_id)
    if role["base_role"] in SUPER_ROLES:
        raise HTTPException(422, "Owner and Admin always have full access and cannot be limited")
    by_key = {menu["menu_key"]: menu for menu in menus(db)}
    rows = []
    for key, grant in permissions.items():
        menu = by_key.get(key)
        if not menu:
            raise HTTPException(422, f"Unknown screen: {key}")
        wanted = {operation: bool(grant.get(operation)) and operation in menu["operations"] for operation in OPERATIONS}
        if menu["admin_only"] and any(wanted.values()):
            raise HTTPException(422, f"{menu['label']} is only for administrators")
        if any(wanted[operation] for operation in ("create", "update", "delete")):
            wanted["view"] = True
        if wanted["view"]:
            rows.append({"company": company_id, "role": role_id, "menu": key, **wanted})
    db.execute(text("delete from access_role_permissions where company_id=:company and role_id=:role"),
               {"company": company_id, "role": role_id})
    for row in rows:
        db.execute(text("""insert into access_role_permissions(company_id,role_id,menu_key,can_view,can_create,
            can_update,can_delete) values(:company,:role,:menu,:view,:create,:update,:delete)"""), row)


def create_role(db, company_id: str, name: str, description: str, copy_from: str | None) -> str:
    source = role_by_id(db, company_id, copy_from) if copy_from else None
    base = source["base_role"] if source and source["base_role"] not in SUPER_ROLES else "staff"
    key_base = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")[:30] or "role"
    key = key_base if len(key_base) >= 2 else f"role_{key_base}"
    suffix = 2
    while role_by_key(db, company_id, key):
        key = f"{key_base[:26]}_{suffix}"
        suffix += 1
    if db.execute(text("select 1 from access_roles where company_id=:company and lower(btrim(name))=lower(btrim(:name))"),
                  {"company": company_id, "name": name}).first():
        raise HTTPException(409, "A role with this name already exists")
    role_id = db.execute(text("""insert into access_roles(company_id,role_key,name,description,base_role,is_system,
        sort_order) values(:company,:key,:name,:description,:base,false,200) returning id"""),
        {"company": company_id, "key": key, "name": name.strip(), "description": description.strip(),
         "base": base}).scalar_one()
    if source and source["base_role"] not in SUPER_ROLES:
        db.execute(text("""insert into access_role_permissions(company_id,role_id,menu_key,can_view,can_create,
            can_update,can_delete) select company_id,:new,menu_key,can_view,can_create,can_update,can_delete
            from access_role_permissions where company_id=:company and role_id=:source"""),
            {"company": company_id, "new": role_id, "source": copy_from})
    return str(role_id)


def delete_role(db, company_id: str, role_id: str) -> None:
    role = role_by_id(db, company_id, role_id)
    if role["is_system"]:
        raise HTTPException(422, "Standard roles cannot be deleted")
    used = db.execute(text("select count(*) from tenant_memberships where company_id=:company and access_role_id=:role"),
                      {"company": company_id, "role": role_id}).scalar_one()
    if used:
        raise HTTPException(422, "Move the people using this role to another role first")
    db.execute(text("delete from access_roles where company_id=:company and id=:role"),
               {"company": company_id, "role": role_id})


__all__ = ["attach", "check_write", "menus", "roles_overview", "save_permissions", "create_role", "delete_role",
           "seed_roles", "role_by_id", "role_by_key", "operation_for", "MODULES"]
