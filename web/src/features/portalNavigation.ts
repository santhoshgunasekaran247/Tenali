import type { Identity } from "./auth";
import { ledgerScreensOn } from "./booksMode";

type PortalGroup = "Operations" | "Accounting" | "Admin" | "My Workspace";
type PortalEntry = { label: string; path: string; key?: string; module?: string; admin?: boolean; group?: PortalGroup; ledger?: boolean; section?: string };
export const portalGroups: PortalGroup[] = ["Operations", "Accounting", "Admin", "My Workspace"];

export const portalEntries: PortalEntry[] = [
  { label: "Operations Portal", path: "/portal", group: "My Workspace" },
  { label: "Dashboard", path: "/portal/dashboard", key: "dashboard" },
  { label: "Tenali AI", path: "/portal/ai", key: "ai" },
  { label: "Online Orders", path: "/portal/checkout", key: "online_orders", admin: true, group: "Operations" },
  { label: "Sales & Quotations", path: "/portal/billing", key: "sales", module: "billing", group: "Operations" },
  { label: "Purchases", path: "/portal/purchases", key: "purchases", module: "purchases", group: "Operations" },
  { label: "Store Purchase Requests", path: "/portal/purchase-requests", key: "purchase_requests", module: "purchases", group: "Operations" },
  { label: "Product Inventory", path: "/portal/inventory", key: "inventory", module: "inventory", group: "Operations" },
  { label: "Bulk Upload", path: "/portal/bulk-upload", key: "bulk_upload", admin: true, group: "Operations" },
  { label: "Brands", path: "/portal/masters/brands", key: "brands", module: "inventory", group: "Operations" },
  { label: "Categories", path: "/portal/masters/categories", key: "categories", module: "inventory", group: "Operations" },
  { label: "HSN / GST", path: "/portal/masters/hsn", key: "hsn", module: "masters", group: "Operations" },
  { label: "Contacts", path: "/portal/parties", key: "contacts", module: "parties", group: "Operations" },
  { label: "Cash & Bank (Money In/Out)", path: "/portal/accounts", key: "cash_bank", module: "accounts", group: "Accounting", section: "Record entries" },
  { label: "Expenses", path: "/portal/business-payments", key: "expenses", module: "accounts", group: "Accounting", section: "Record entries" },
  { label: "Customer Collections", path: "/portal/receivables", key: "collections", module: "receivables", group: "Accounting", section: "Record entries" },
  { label: "Card & Online Payment Settlements", path: "/portal/accounting/card-settlements", key: "card_settlements", module: "accounts", group: "Accounting", section: "Record entries" },
  { label: "Borrowing & Lending", path: "/portal/settlements", key: "borrowing", module: "settlements", group: "Accounting", section: "Record entries" },
  { label: "Refunds", path: "/portal/settlements/refunds", key: "refunds", module: "settlements", group: "Accounting", section: "Record entries" },
  { label: "Sales Returns", path: "/portal/accounting/returns", key: "sales_returns", module: "accounts", group: "Accounting", ledger: true, section: "Record entries" },
  { label: "Purchase Returns", path: "/portal/accounting/purchase-returns", key: "purchase_returns", module: "accounts", group: "Accounting", ledger: true, section: "Record entries" },
  { label: "Stock Write-offs", path: "/portal/accounting/stock-writeoffs", key: "stock_writeoffs", module: "accounts", group: "Accounting", ledger: true, section: "Record entries" },
  { label: "Store Daily Close", path: "/portal/accounting/store-close", key: "store_close", module: "accounts", group: "Accounting", ledger: true, section: "Record entries" },
  { label: "Journal Entries & Day Book", path: "/portal/accounting/vouchers", key: "journal", module: "accounts", group: "Accounting", ledger: true, section: "Record entries" },
  { label: "Accounting Dashboard", path: "/portal/accounting", key: "acc_dashboard", module: "accounts", group: "Accounting", ledger: true, section: "Reports (view only)" },
  { label: "Balance Sheet & Profit", path: "/portal/accounting/statements", key: "statements", module: "accounts", group: "Accounting", ledger: true, section: "Reports (view only)" },
  { label: "Ledgers", path: "/portal/accounting/ledgers", key: "ledgers", module: "accounts", group: "Accounting", ledger: true, section: "Reports (view only)" },
  { label: "Chart of Accounts", path: "/portal/accounting/chart", key: "chart", module: "accounts", group: "Accounting", ledger: true, section: "Reports (view only)" },
  { label: "Reports & Exports", path: "/portal/reports", key: "reports", module: "reports", group: "Accounting", section: "Reports (view only)" },
  { label: "Getting Started Guide", path: "/portal/accounting/guide", key: "acc_guide", module: "accounts", group: "Accounting", section: "Setup & help" },
  { label: "Bank Accounts Setup & Opening Balances", path: "/portal/accounting/bank-accounts", key: "bank_accounts", module: "accounts", group: "Accounting", section: "Setup & help" },
  { label: "Accounting Setup & Checks", path: "/portal/general-ledger", key: "gl_setup", module: "accounts", group: "Accounting", ledger: true, section: "Setup & help" },
  { label: "Company Setup", path: "/portal/company", key: "company_setup", admin: true, group: "Admin" },
  { label: "Stores & Warehouses", path: "/portal/stores", key: "stores", admin: true, group: "Admin" },
  { label: "Users & Roles", path: "/portal/team", key: "team", admin: true, group: "Admin" },
  { label: "Storefront Design", path: "/portal/storefront-design", key: "storefront_design", admin: true, group: "Admin" },
  { label: "Storefront Domains", path: "/portal/domains", key: "domains", admin: true, group: "Admin" },
  { label: "Store Policies", path: "/portal/policies", key: "policies", admin: true, group: "Admin" },
  { label: "Payments & Delivery Setup", path: "/portal/checkout-setup", key: "checkout_setup", admin: true, group: "Admin" },
  { label: "Online Customers", path: "/portal/online-customers", key: "online_customers", admin: true, group: "Admin" },
  { label: "Audit Events", path: "/portal/audit", key: "audit", admin: true, group: "Admin" },
  { label: "Queries", path: "/portal/queries", admin: true, group: "Admin" },
  { label: "Tickets", path: "/portal/support", admin: true, group: "Admin" },
  { label: "Notifications", path: "/portal/notifications", group: "My Workspace" },
  { label: "Help & Guides", path: "/portal/help", group: "My Workspace" },
  { label: "My Account", path: "/portal/account", group: "My Workspace" },
  { label: "New Workspace", path: "/portal/new-workspace", group: "My Workspace" },
];

export type PermissionOperation = "view" | "create" | "update" | "delete";

function isAdmin(user: Identity) {
  return user.role === "owner" || user.role === "admin";
}

/** Whether the signed-in member may view/add/edit/delete on a menu screen. Owners and admins may do everything. */
export function can(user: Identity | null | undefined, key: string, operation: PermissionOperation = "view") {
  if (!user) return false;
  if (isAdmin(user)) return true;
  if (!user.permissions) return operation === "view" || user.role !== "viewer";
  return Boolean(user.permissions[key]?.[operation]);
}

export function canSeePortalEntry(user: Identity, entry: { key?: string; path?: string; module?: string; admin?: boolean; ledger?: boolean }) {
  const admin = isAdmin(user);
  // Ledger-only screens appear when this workspace keeps full books; simple accounting does not show them.
  if (entry.ledger && !ledgerScreensOn()) return false;
  if (entry.admin && !admin) return false;
  if (admin) return true;
  const key = entry.key ?? (entry.path ? portalEntries.find(item => item.path === entry.path)?.key : undefined);
  if (user.permissions && key) return can(user, key, "view");
  return !entry.module || !user.modules || user.modules.includes(entry.module);
}

/** The menu screen a portal URL belongs to (longest matching path), if any. */
export function entryForPath(pathname: string) {
  const path = pathname.replace(/\/+$/, "");
  return portalEntries
    .filter(entry => entry.key && (path === entry.path || path.startsWith(entry.path + "/")))
    .sort((left, right) => right.path.length - left.path.length)[0];
}

export function visiblePortalEntries(user: Identity) {
  return portalEntries.filter(entry => canSeePortalEntry(user, entry));
}
