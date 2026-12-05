import { tenantFetch } from "./tenantTransport";

export function generalLedgerEnabled(): boolean {
  return import.meta.env.VITE_GENERAL_LEDGER_ENABLED === "true";
}

export function ledgerReconciliationEnabled(): boolean {
  return import.meta.env.VITE_GL_RECONCILIATION_ENABLED === "true";
}

export function storeDailyCloseEnabled(): boolean {
  return import.meta.env.VITE_STORE_DAILY_CLOSE_ENABLED === "true";
}

export function ledgerPurchasesEnabled(): boolean {
  return generalLedgerEnabled() && import.meta.env.VITE_LEDGER_PURCHASES_ENABLED === "true";
}

export function ledgerSalesEnabled(): boolean {
  return generalLedgerEnabled() && import.meta.env.VITE_LEDGER_SALES_ENABLED === "true";
}

export function testOpeningBalanceEnabled(): boolean {
  return import.meta.env.VITE_TEST_OPENING_BALANCE_ENABLED === "true";
}

export function testSalesGstEnabled(): boolean {
  return import.meta.env.VITE_TEST_SALES_GST_ENABLED === "true";
}

export function testPurchaseGstEnabled(): boolean {
  return import.meta.env.VITE_TEST_PURCHASE_GST_ENABLED === "true";
}

export function testPurchaseGstPaymentsEnabled(): boolean {
  return import.meta.env.VITE_TEST_PURCHASE_GST_PAYMENTS_ENABLED === "true";
}

export function testGstCollectionsEnabled(): boolean {
  return testSalesGstEnabled() && import.meta.env.VITE_TEST_GST_COLLECTION_ENABLED === "true";
}

export type TestSalesGstReview = {
  id: string;
  notes: string;
  created_at: string;
};

export type LedgerAccount = {
  id: string;
  code: string;
  name: string;
  account_type: "asset" | "liability" | "equity" | "income" | "expense";
  account_group?: string | null;
  is_active: boolean;
};

export const ACCOUNT_GROUPS: Record<LedgerAccount["account_type"], Array<[string, string]>> = {
  asset: [["bank_accounts", "Bank Accounts"], ["cash_in_hand", "Cash-in-Hand"],
    ["sundry_debtors", "Sundry Debtors (customers owe us)"], ["stock_in_hand", "Stock-in-Hand"],
    ["loans_and_advances", "Loans & Advances (we lent)"], ["tax_receivable", "GST Input Credit"],
    ["fixed_assets", "Fixed Assets"], ["investments", "Investments"], ["deposits", "Deposits"],
    ["current_assets", "Other Current Assets"]],
  liability: [["sundry_creditors", "Sundry Creditors (we owe suppliers)"], ["secured_loans", "Secured Loans"],
    ["unsecured_loans", "Unsecured Loans"], ["duties_and_taxes", "Duties & Taxes (GST payable)"],
    ["provisions", "Provisions"], ["current_liabilities", "Other Current Liabilities"]],
  equity: [["capital_account", "Capital Account"], ["reserves_and_surplus", "Reserves & Surplus"]],
  income: [["sales_accounts", "Sales Accounts"], ["direct_incomes", "Direct Incomes"],
    ["indirect_incomes", "Indirect Incomes"]],
  expense: [["purchase_accounts", "Purchase Accounts"], ["direct_expenses", "Direct Expenses (incl. cost of goods sold)"],
    ["indirect_expenses", "Indirect Expenses (rent, salary, utilities)"]],
};

export const ACCOUNT_TYPE_LABELS: Record<LedgerAccount["account_type"], string> = {
  asset: "Assets — what the business owns",
  liability: "Liabilities — what the business owes",
  equity: "Capital — the owner's stake",
  income: "Income",
  expense: "Expenses",
};

export function groupLabel(group: string | null | undefined): string {
  if (!group) return "Unclassified";
  for (const groups of Object.values(ACCOUNT_GROUPS)) {
    const found = groups.find(([key]) => key === group);
    if (found) return found[1];
  }
  return group.replace(/_/g, " ");
}

export function formatMoney(value: string | number | null | undefined): string {
  const amount = Number(value ?? 0);
  if (!Number.isFinite(amount)) return String(value ?? "");
  return amount.toLocaleString("en-IN", { style: "currency", currency: "INR", minimumFractionDigits: 2 });
}

export function financialYearStart(today: string): string {
  const year = Number(today.slice(0, 4));
  return Number(today.slice(5, 7)) >= 4 ? `${year}-04-01` : `${year - 1}-04-01`;
}

export type LedgerRef = {
  id: string; code: string; name: string; account_type: LedgerAccount["account_type"];
  account_group: string | null; balance: string;
};

export type LedgerDirectory = {
  as_of: string;
  summary: Record<string, string>;
  cash_bank: Array<{ id: string; name: string; kind: string; active: boolean; store_id: string | null;
    store_name: string; ledger: LedgerRef | null; ledger_shared: boolean }>;
  loans: Array<{ party_id: string; name: string; party_type: string; owed_by_us: string; owed_to_us: string;
    liability_ledger: LedgerRef | null; asset_ledger: LedgerRef | null }>;
  customers: { control_ledger: LedgerRef | null;
    parties: Array<{ party_id: string; name: string; open_bills: number; outstanding: string }> };
  suppliers: { control_ledger: LedgerRef | null;
    parties: Array<{ party_id: string; name: string; open_bills: number; outstanding: string }> };
  groups: Array<{ account_group: string; account_type: LedgerAccount["account_type"]; balance: string;
    ledgers: Array<LedgerRef & { active: boolean }> }>;
};

export type LedgerLineInput = { account_id: string; debit: string; credit: string };
export type ManualVoucherInput = {
  voucher_date: string;
  description: string;
  source_id: string;
  lines: LedgerLineInput[];
};

export async function ledgerRequest<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await tenantFetch(`/api/general-ledger${path}`, {
    ...options,
    headers: { "Content-Type": "application/json", ...options?.headers },
  });
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new Error(`The ledger service returned an invalid response (HTTP ${response.status}).`);
  }
  if (!response.ok) {
    const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
    throw new Error(typeof detail === "string" ? detail : `Ledger request failed (HTTP ${response.status}).`);
  }
  return body as T;
}
