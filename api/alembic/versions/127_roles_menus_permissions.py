"""Role-based screen permissions and a home store for each team member.

* ``access_menus`` lists every portal screen (one row per menu item) and which actions make sense on it.
* ``access_roles`` holds each workspace's roles: Owner, Admin, Accountant, Sales, Purchase, User and any
  custom role. ``base_role`` is the built-in access level the role runs on (owner/admin/accountant/staff), so
  the existing database guards keep working unchanged.
* ``access_role_permissions`` says, for each role and screen, whether the role may view, add, edit or delete.
* ``tenant_memberships.access_role_id`` assigns the role; ``default_store_id`` is the member's home store,
  selected automatically after login.

Owner and Admin always have full access. Members without an ``access_role_id`` (old Staff / Read-only
members) keep their previous module-based access until an administrator gives them a role.
"""
from alembic import op

revision = "127_roles_menus_permissions"
down_revision = "126_store_close_company_money"
branch_labels = None
depends_on = None

# (key, label, group, path, module, admin_only, operations, sort)
MENUS = [
    ("dashboard", "Dashboard", "My Workspace", "/portal/dashboard", None, False, "view", 10),
    ("ai", "Tenali AI", "My Workspace", "/portal/ai", None, False, "view", 20),
    ("sales", "Sales & Quotations", "Operations", "/portal/billing", "billing", False, "view,create,update,delete", 100),
    ("purchases", "Purchases", "Operations", "/portal/purchases", "purchases", False, "view,create,update,delete", 110),
    ("purchase_requests", "Store Purchase Requests", "Operations", "/portal/purchase-requests", "purchases", False, "view,create,update,delete", 120),
    ("inventory", "Product Inventory", "Operations", "/portal/inventory", "inventory", False, "view,create,update,delete", 130),
    ("brands", "Brands", "Operations", "/portal/masters/brands", "inventory", False, "view,create,update", 140),
    ("categories", "Categories", "Operations", "/portal/masters/categories", "inventory", False, "view,create,update", 150),
    ("hsn", "HSN / GST", "Operations", "/portal/masters/hsn", "masters", False, "view,create,update", 160),
    ("contacts", "Contacts", "Operations", "/portal/parties", "parties", False, "view,create,update", 170),
    ("online_orders", "Online Orders", "Operations", "/portal/checkout", "orders", True, "view,create,update,delete", 180),
    ("bulk_upload", "Bulk Upload", "Operations", "/portal/bulk-upload", None, True, "view,create,update,delete", 190),
    ("acc_dashboard", "Accounting Dashboard", "Accounting", "/portal/accounting", "accounts", False, "view", 200),
    ("acc_guide", "Getting Started Guide", "Accounting", "/portal/accounting/guide", "accounts", False, "view", 205),
    ("cash_bank", "Cash & Bank (Money In/Out)", "Accounting", "/portal/accounts", "accounts", False, "view,create,update,delete", 210),
    ("bank_accounts", "Bank Accounts Setup & Opening Balances", "Accounting", "/portal/accounting/bank-accounts", "accounts", False, "view,create,update", 215),
    ("expenses", "Expenses", "Accounting", "/portal/business-payments", "accounts", False, "view,create,update,delete", 220),
    ("card_settlements", "Card & Online Payment Settlements", "Accounting", "/portal/accounting/card-settlements", "accounts", False, "view,create,update,delete", 225),
    ("collections", "Customer Collections", "Accounting", "/portal/receivables", "receivables", False, "view,create,update,delete", 230),
    ("borrowing", "Borrowing & Lending", "Accounting", "/portal/settlements", "settlements", False, "view,create,update,delete", 235),
    ("refunds", "Refunds", "Accounting", "/portal/settlements/refunds", "settlements", False, "view,create,update,delete", 240),
    ("store_close", "Store Daily Close", "Accounting", "/portal/accounting/store-close", "accounts", False, "view,create,delete", 245),
    ("sales_returns", "Sales Returns", "Accounting", "/portal/accounting/returns", "accounts", False, "view,create", 250),
    ("ledgers", "Ledgers", "Accounting", "/portal/accounting/ledgers", "accounts", False, "view", 255),
    ("chart", "Chart of Accounts", "Accounting", "/portal/accounting/chart", "accounts", False, "view,create,update", 260),
    ("journal", "Journal Entries & Day Book", "Accounting", "/portal/accounting/vouchers", "accounts", False, "view,create,delete", 265),
    ("statements", "Balance Sheet & Profit", "Accounting", "/portal/accounting/statements", "accounts", False, "view", 270),
    ("gl_setup", "Accounting Setup & Checks", "Accounting", "/portal/general-ledger", "accounts", False, "view,create,update,delete", 275),
    ("reports", "Reports & Exports", "Accounting", "/portal/reports", "reports", False, "view", 280),
    ("company_setup", "Company Setup", "Admin", "/portal/company", None, True, "view,create,update,delete", 300),
    ("stores", "Stores & Warehouses", "Admin", "/portal/stores", None, True, "view,create,update", 305),
    ("team", "Users & Roles", "Admin", "/portal/team", None, True, "view,create,update,delete", 310),
    ("storefront_design", "Storefront Design", "Admin", "/portal/storefront-design", None, True, "view,update", 315),
    ("domains", "Storefront Domains", "Admin", "/portal/domains", None, True, "view,create,delete", 320),
    ("policies", "Store Policies", "Admin", "/portal/policies", None, True, "view,update", 325),
    ("checkout_setup", "Payments & Delivery Setup", "Admin", "/portal/checkout-setup", None, True, "view,update", 330),
    ("online_customers", "Online Customers", "Admin", "/portal/online-customers", None, True, "view,update", 335),
    ("audit", "Audit Events", "Admin", "/portal/audit", None, True, "view", 340),
]

ACCOUNTING = ["acc_dashboard", "acc_guide", "cash_bank", "bank_accounts", "expenses", "card_settlements", "collections",
              "borrowing", "refunds", "store_close", "sales_returns", "ledgers", "chart", "journal", "statements",
              "gl_setup", "reports"]
# role -> {menu: "vcud" letters}. Letters outside a menu's operations are ignored when seeding.
DEFAULTS = {
    "accountant": {**{menu: "vcud" for menu in ACCOUNTING}, "dashboard": "v", "ai": "v", "sales": "v",
                   "purchases": "vcu", "purchase_requests": "vu", "inventory": "v", "hsn": "vcu", "contacts": "vcu"},
    "sales": {"dashboard": "v", "ai": "v", "sales": "vcu", "inventory": "v", "contacts": "vcu", "collections": "vc",
              "purchase_requests": "vc", "store_close": "v", "sales_returns": "vc"},
    "purchase": {"dashboard": "v", "ai": "v", "purchases": "vcu", "purchase_requests": "vcu", "inventory": "vcu",
                 "brands": "vcu", "categories": "vcu", "hsn": "vcu", "contacts": "vcu", "expenses": "v"},
    "user": {"dashboard": "v", "ai": "v", "sales": "v", "inventory": "v", "contacts": "v"},
}
ROLES = [
    ("owner", "Owner", "Owns the business. Full access to everything, always.", "owner"),
    ("admin", "Admin", "Runs the workspace. Full access to everything, including users and settings.", "admin"),
    ("accountant", "Accountant", "Keeps the books: cash, bank, expenses, collections, loans, store close and reports.", "accountant"),
    ("sales", "Sales", "Counter staff: makes bills, adds customers and takes payments at their store.", "staff"),
    ("purchase", "Purchase", "Buys stock: purchases, supplier details, products and store purchase requests.", "staff"),
    ("user", "User", "Can look at sales, products and contacts but cannot change anything.", "staff"),
]


def _menu_values() -> str:
    rows = []
    for key, label, group, path, module, admin_only, operations, sort in MENUS:
        module_sql = f"'{module}'" if module else "null"
        ops = "{" + operations + "}"
        rows.append(f"('{key}',$${label}$$,'{group}','{path}',{module_sql},{str(admin_only).lower()},'{ops}',{sort})")
    return ",\n            ".join(rows)


def _default_values() -> str:
    rows = []
    for role, menus in DEFAULTS.items():
        for menu, letters in menus.items():
            rows.append(f"('{role}','{menu}',{'v' in letters},{'c' in letters},{'u' in letters},{'d' in letters})")
    return ",\n                ".join(rows)


def _role_values() -> str:
    return ",\n                ".join(f"('{key}',$${name}$$,$${text}$$,'{base}',{index})"
                                     for index, (key, name, text, base) in enumerate(ROLES))


def upgrade():
    op.execute(f"""
        create table public.access_menus (
            menu_key text primary key check (menu_key ~ '^[a-z0-9_]{{2,40}}$'),
            label text not null,
            group_name text not null,
            path text not null unique,
            module text,
            admin_only boolean not null default false,
            operations text[] not null check (operations <@ array['view','create','update','delete']::text[]
                                              and 'view' = any(operations)),
            sort_order integer not null
        );
        insert into public.access_menus(menu_key,label,group_name,path,module,admin_only,operations,sort_order) values
            {_menu_values()};

        create table public.access_roles (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id) on delete cascade,
            role_key text not null check (role_key ~ '^[a-z0-9_]{{2,40}}$'),
            name text not null check (length(btrim(name)) between 1 and 60),
            description text not null default '' check (length(description) <= 300),
            base_role text not null check (base_role in ('owner','admin','accountant','staff')),
            is_system boolean not null default false,
            sort_order integer not null default 100,
            created_at timestamptz not null default now(),
            unique (company_id, role_key),
            unique (company_id, id)
        );
        create unique index access_roles_name_unique on public.access_roles(company_id, lower(btrim(name)));

        create table public.access_role_permissions (
            company_id uuid not null,
            role_id uuid not null,
            menu_key text not null references public.access_menus(menu_key) on update cascade on delete cascade,
            can_view boolean not null default false,
            can_create boolean not null default false,
            can_update boolean not null default false,
            can_delete boolean not null default false,
            primary key (role_id, menu_key),
            foreign key (company_id, role_id) references public.access_roles(company_id, id) on delete cascade,
            check (can_view or not (can_create or can_update or can_delete))
        );

        alter table public.tenant_memberships add column access_role_id uuid,
            add column default_store_id uuid,
            add constraint tenant_memberships_access_role_fk foreign key (company_id, access_role_id)
                references public.access_roles(company_id, id),
            add constraint tenant_memberships_default_store_fk foreign key (company_id, default_store_id)
                references public.stores(company_id, id);

        -- Seeds the standard roles for one workspace; safe to call again.
        create function public.tenali_seed_access_roles(company uuid) returns void
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $fn$
        begin
            insert into public.access_roles(company_id,role_key,name,description,base_role,is_system,sort_order)
            select company, r.role_key, r.name, r.description, r.base_role, true, r.sort_order
            from (values
                {_role_values()}
            ) as r(role_key,name,description,base_role,sort_order)
            on conflict (company_id, role_key) do nothing;

            insert into public.access_role_permissions(company_id,role_id,menu_key,can_view,can_create,can_update,can_delete)
            select company, role.id, d.menu_key, d.v,
                   d.c and 'create' = any(m.operations), d.u and 'update' = any(m.operations),
                   d.d and 'delete' = any(m.operations)
            from (values
                {_default_values()}
            ) as d(role_key,menu_key,v,c,u,d)
            join public.access_roles role on role.company_id = company and role.role_key = d.role_key
            join public.access_menus m on m.menu_key = d.menu_key
            on conflict (role_id, menu_key) do nothing;
        end $fn$;
        revoke all on function public.tenali_seed_access_roles(uuid) from public;

        select public.tenali_seed_access_roles(id) from public.companies;

        update public.tenant_memberships member set access_role_id = role.id
        from public.access_roles role
        where role.company_id = member.company_id and member.access_role_id is null
          and member.role in ('owner','admin','accountant') and role.role_key = member.role;

        -- Only the API's privileged connection reads or changes these tables.
        alter table public.access_menus enable row level security;
        alter table public.access_roles enable row level security;
        alter table public.access_role_permissions enable row level security;
        create policy access_menus_read on public.access_menus for select to tenali_runtime using (true);
        create policy access_roles_read on public.access_roles for select to tenali_runtime
            using (company_id = tenali_current_company());
        create policy access_role_permissions_read on public.access_role_permissions for select to tenali_runtime
            using (company_id = tenali_current_company());
        grant select on public.access_menus, public.access_roles, public.access_role_permissions to tenali_runtime;
    """)


def downgrade():
    op.execute("""
        alter table public.tenant_memberships drop constraint if exists tenant_memberships_default_store_fk,
            drop constraint if exists tenant_memberships_access_role_fk,
            drop column if exists default_store_id, drop column if exists access_role_id;
        drop function if exists public.tenali_seed_access_roles(uuid);
        drop table if exists public.access_role_permissions;
        drop table if exists public.access_roles;
        drop table if exists public.access_menus;
    """)
