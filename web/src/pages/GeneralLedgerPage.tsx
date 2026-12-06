import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "../features/auth";
import { cashLedgerEnabled } from "../features/cashLedger";
import {
  ledgerRequest,
  ledgerReconciliationEnabled,
  storeDailyCloseEnabled,
  testOpeningBalanceEnabled,
  testPurchaseGstEnabled,
  testSalesGstEnabled,
  type LedgerAccount,
  type LedgerLineInput,
  type ManualVoucherInput,
  type TestSalesGstReview,
} from "../features/generalLedger";
import { api } from "../api";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { AccountingHelp, type HelpContent } from "../components/AccountingHelp";
import { TestGstRefunds } from "../components/TestGstRefunds";
import { TestVendorRefunds } from "../components/TestVendorRefunds";
import { TestInventoryReceipts } from "../components/TestInventoryReceipts";
import { TestGoodsSalesReview } from "../components/TestGoodsSalesReview";
import { BooksSetupPanels } from "../components/BooksSetupPanels";
import "../styles/general-ledger.css";
import type { Store } from "../types";

type ReportKind = "trial-balance" | "profit-and-loss" | "balance-sheet" | "account-ledger" | "day-book";
type PeriodShortcut = "daily" | "weekly" | "monthly" | "quarterly" | "half-yearly" | "financial-year";
type ReportState = Record<string, unknown> | null;
type ReportScope = {
  manual_only: boolean;
  included_source_type: string;
  excluded_posted_voucher_count: number;
  excluded_posted_source_types: string[];
  included_posted_voucher_count?: number;
  included_posted_source_types?: string[];
  limitation: string;
};
type DraftLine = { account_id: string; side: "debit" | "credit"; amount: string };
type SourceCoverage = {
  as_of: string;
  limitation: string;
  items: Array<{ source: string; total: number; linked_to_posted_voucher: number; without_direct_posted_link: number }>;
};
type CashReconciliation = {
  as_of: string;
  limitation: string;
  items: Array<{
    account_id: string; account_name: string; account_type: string; is_active: boolean;
    ledger_account_id: string | null; ledger_code: string | null; ledger_name: string | null;
    operational_balance: string; ledger_balance: string | null; difference: string | null;
  }>;
};
type TestGstActivity = {
  start: string;
  end: string;
  invoice_count: number;
  voucher_count: number;
  revenue: string;
  cgst: string;
  sgst: string;
  igst: string;
  limitation: string;
};
type TestPurchaseGstActivity = {
  start: string;
  end: string;
  purchase_count: number;
  voucher_count: number;
  expense: string;
  inventory: string;
  payable: string;
  cgst: string;
  sgst: string;
  igst: string;
  limitation: string;
};
type StoreDailyClose = {
  id: string;
  store_id: string;
  store_code: string;
  store_name: string;
  business_date: string;
  attempt: number;
  voucher_id: string | null;
  reversal_voucher_id: string | null;
  status: "closed" | "reversed";
  notes: string;
  source_totals?: Record<string, string> | null;
};

type StoreClosePreview = {
  source_hash: string;
  invoice_count: number;
  unlinked_invoice_count: number;
  payment_count: number;
  posting_required: boolean;
  totals: Record<string, string>;
  lines: LedgerLineInput[];
  store_expenses?: Array<{ id: string; amount: string; category: string; description: string | null; account_name: string; in_books: boolean }>;
  store_expenses_total?: string;
  store_purchases?: Array<{ id: string; voucher_number: string | null; bill_number: string | null; total: string; vendor_name: string | null; in_books: boolean; requested: boolean }>;
  store_purchases_total?: string;
  store_accounts?: Array<{ id: string; nickname: string; channel: string | null; money_in: string; money_out: string; net: string }>;
  before_books?: { invoices: number; payments: number };
};

function parseOpeningCsv(csv: string, accounts: LedgerAccount[]): DraftLine[] {
  if (csv.length > 100000) throw new Error("Opening CSV is too large.");
  const rows = csv.replace(/^\uFEFF/, "").split(/\r?\n/);
  if (rows.shift()?.trim().toLowerCase() !== "account_code,debit,credit") {
    throw new Error("Opening CSV must start with account_code,debit,credit.");
  }
  const lines: DraftLine[] = [];
  const used = new Set<string>();
  let debits = 0n;
  let credits = 0n;
  const cents = (value: string, row: number): bigint => {
    if (!/^(0|[1-9]\d{0,11})(\.\d{1,2})?$/.test(value)) {
      throw new Error(`Opening CSV row ${row} has an invalid amount.`);
    }
    const [whole, fraction = ""] = value.split(".");
    return BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
  };
  rows.forEach((row, index) => {
    if (!row.trim()) return;
    const columns = row.split(",").map(value => value.trim());
    if (columns.length !== 3 || row.includes('"')) {
      throw new Error(`Opening CSV row ${index + 2} must have three unquoted columns.`);
    }
    const [code, debit, credit] = columns;
    const matches = accounts.filter(account => account.code === code);
    if (matches.length !== 1 || used.has(matches[0].id)) {
      throw new Error(`Opening CSV row ${index + 2} needs a distinct active balance-sheet account code.`);
    }
    const debitValue = cents(debit || "0", index + 2);
    const creditValue = cents(credit || "0", index + 2);
    if ((debitValue > 0n) === (creditValue > 0n)) {
      throw new Error(`Opening CSV row ${index + 2} needs exactly one positive debit or credit.`);
    }
    used.add(matches[0].id);
    debits += debitValue;
    credits += creditValue;
    lines.push({ account_id: matches[0].id, side: debitValue > 0n ? "debit" : "credit",
      amount: debitValue > 0n ? debit : credit });
  });
  if (lines.length < 2 || lines.length > 500) throw new Error("Opening CSV needs 2 to 500 account rows.");
  if (debits !== credits) throw new Error("Opening CSV debits and credits must balance.");
  return lines;
}

function isTestGstActivity(value: unknown, start: string, end: string): value is TestGstActivity {
  if (!value || typeof value !== "object") return false;
  const row = value as Record<string, unknown>;
  return row.start === start && row.end === end && typeof row.limitation === "string" && !!row.limitation.trim()
    && Number.isSafeInteger(row.invoice_count) && Number.isSafeInteger(row.voucher_count)
    && Number(row.invoice_count) >= 0 && Number(row.voucher_count) >= 0
    && ["revenue", "cgst", "sgst", "igst"].every(key =>
      typeof row[key] === "string" && /^-?\d+(?:\.\d{1,2})?$/.test(row[key]));
}

function isTestPurchaseGstActivity(value: unknown, start: string, end: string): value is TestPurchaseGstActivity {
  if (!value || typeof value !== "object") return false;
  const row = value as Record<string, unknown>;
  return row.start === start && row.end === end && typeof row.limitation === "string" && !!row.limitation.trim()
    && Number.isSafeInteger(row.purchase_count) && Number.isSafeInteger(row.voucher_count)
    && Number(row.purchase_count) >= 0 && Number(row.voucher_count) >= 0
    && ["expense", "inventory", "payable", "cgst", "sgst", "igst"].every(key =>
      typeof row[key] === "string" && /^-?\d+(?:\.\d{1,2})?$/.test(row[key]));
}

function isSourceCoverage(value: unknown, asOf: string): value is SourceCoverage {
  if (!value || typeof value !== "object" || !("as_of" in value) || value.as_of !== asOf ||
      !("limitation" in value) || typeof value.limitation !== "string" || !value.limitation.trim() ||
      !("items" in value) || !Array.isArray(value.items) || value.items.length !== 3) return false;
  const sources = new Set(["sales_invoices", "purchases", "account_transactions"]);
  for (const item of value.items) {
    if (!item || typeof item !== "object" || typeof item.source !== "string" || !sources.delete(item.source) ||
        !Number.isSafeInteger(item.total) || !Number.isSafeInteger(item.linked_to_posted_voucher) ||
        !Number.isSafeInteger(item.without_direct_posted_link) || item.total < 0 ||
        item.linked_to_posted_voucher < 0 || item.without_direct_posted_link < 0 ||
        item.linked_to_posted_voucher + item.without_direct_posted_link !== item.total) return false;
  }
  return sources.size === 0;
}

function isCashReconciliation(value: unknown, asOf: string): value is CashReconciliation {
  if (!value || typeof value !== "object") return false;
  const report = value as Record<string, unknown>;
  if (report.as_of !== asOf || typeof report.limitation !== "string" || !report.limitation.trim() ||
      !Array.isArray(report.items)) return false;
  const moneyValue = (amount: unknown) => typeof amount === "string" && /^-?\d+(?:\.\d{1,2})?$/.test(amount);
  return report.items.every((item: unknown) => {
    if (!item || typeof item !== "object") return false;
    const row = item as Record<string, unknown>;
    if (typeof row.account_id !== "string" || typeof row.account_name !== "string" ||
        !["cash", "bank"].includes(String(row.account_type)) || typeof row.is_active !== "boolean" ||
        !moneyValue(row.operational_balance)) return false;
    return row.ledger_account_id === null
      ? row.ledger_code === null && row.ledger_name === null && row.ledger_balance === null && row.difference === null
      : typeof row.ledger_account_id === "string" && typeof row.ledger_code === "string" &&
        typeof row.ledger_name === "string" && moneyValue(row.ledger_balance) && moneyValue(row.difference);
  });
}

function isoDate(date: Date): string {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

function shortcutStart(end: string, period: PeriodShortcut): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(end)) return null;
  const [year, month, day] = end.split("-").map(Number);
  const value = new Date(year, month - 1, day);
  if (isoDate(value) !== end) return null;
  if (period === "weekly") value.setDate(value.getDate() - ((value.getDay() + 6) % 7));
  if (period === "monthly") value.setDate(1);
  if (period === "quarterly") value.setFullYear(year, Math.floor((month - 1) / 3) * 3, 1);
  if (period === "half-yearly") value.setFullYear(month < 4 ? year - 1 : year, month < 4 || month >= 10 ? 9 : 3, 1);
  if (period === "financial-year") value.setFullYear(month < 4 ? year - 1 : year, 3, 1);
  return isoDate(value);
}

function money(value: unknown): string {
  if (value === null || value === undefined) return "Unavailable";
  const raw = typeof value === "string" ? value : String(value);
  const parts = /^(-?\d+)(?:\.(\d+))?$/.exec(raw);
  if (!parts) return "Unavailable";
  const fraction = parts[2] ?? "";
  return `${parts[1]}.${fraction.length <= 2 ? fraction.padEnd(2, "0") : fraction}`;
}

function objectRows(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.filter(row => row && typeof row === "object") as Record<string, unknown>[] : [];
}

type LedgerView = "all" | "setup" | "vouchers" | "store-close";

const viewTitles: Record<LedgerView, [string, string]> = {
  all: ["Accounting setup & checks", "Ledger settings, reconciliation and posting tools in one place."],
  setup: ["Accounting setup & checks", "One-time ledger choices, opening balances and the checks that prove the books match operations."],
  vouchers: ["Vouchers & day book", "Every posted entry, account statements, and manual journal vouchers for corrections and non-trading entries."],
  "store-close": ["Store daily close", "Close each store's day: count the cash, check UPI and card totals, and lock the day's sales."],
};

const viewHelp: Record<LedgerView, HelpContent> = {
  all: {
    what: "All ledger tools on one page.",
    when: "Use the Accounting menu for focused screens.",
    steps: ["Pick the screen you need from the tabs above."],
  },
  setup: {
    what: "One-time settings that tell Tenali where sales, GST and purchases go in the books, plus two health checks you can run any time.",
    when: "Once when you start, then once a month for the health checks.",
    steps: [
      "Sales ledger mapping: choose where sales go — 'money customers owe us' (Sundry Debtors), 'sales income', and the GST you collected (CGST/SGST/IGST). Billing then fills the books automatically.",
      "Opening balances: if you were running the business before Tenali, enter what you had on day one (cash, bank, stock, loans, what customers owed you). Do this once.",
      "Do the account balances match the books? Every cash, bank, UPI and card account should show 0 difference.",
      "Is everything in the books? Every sale, purchase and payment should be counted as 'In the books'.",
    ],
    tip: "Confirmation phrases such as POST TEST OPENING ONLY are safety checks that stop accidental postings; type them exactly.",
  },
  vouchers: {
    what: "The day book lists every voucher. A manual journal voucher records entries no other screen creates: owner capital, buying furniture, depreciation, bank charges, or corrections.",
    when: "Use billing, purchases, payments and loans screens first; use a journal only when none of them fits.",
    steps: [
      "Choose Day book or Account ledger and the dates to review entries.",
      "To correct a mistake, reverse the wrong voucher and post the right one — never edit history.",
      "For a journal: give a unique reference, a description, then at least two lines whose debits equal credits.",
    ],
    tip: "Debit what comes in or what you spend on; credit where it came from or what you now owe.",
  },
  "store-close": {
    what: "The end-of-day step for each store. It adds up the day's bills, customer payments, store expenses and store purchases, shows how much should be in each of the store's accounts, and adds anything missing to the books in one entry.",
    when: "Every evening after the last bill, once per store.",
    steps: [
      "Count the cash in the drawer and check today's UPI and card totals in their apps.",
      "Choose the store and today's date. The ledger boxes are already filled from setup; leave them as they are.",
      "Click Work out today's totals. Compare 'What should be in each of this store's accounts' with your count.",
      "Write the cash count and any shortage or excess in Notes, type CLOSE STORE DAY and post. To fix a closed day, reverse the close and close it again.",
    ],
    tip: "Card payments are not cash yet: they sit in the card account as 'money to be received' until the bank settles them. Record each payout (and the bank's fee) in Accounting → Card & Online Payment Settlements.",
  },
};

export function GeneralLedgerPage({ view = "all" }: { view?: LedgerView } = {}) {
  const show = (section: Exclude<LedgerView, "all">) => view === "all" || view === section;
  const { user } = useAuth();
  const reportGeneration = useRef(0);
  const administrator = user?.role === "owner" || user?.role === "admin";
  const accountant = user?.role === "accountant";
  const canPostLedger = administrator || accountant;
  const canReconcile = canPostLedger && ledgerReconciliationEnabled();
  const canCloseStoreDay = canPostLedger && storeDailyCloseEnabled();
  const canOpenTestBalance = administrator && testOpeningBalanceEnabled();
  const canReviewTestGst = administrator && testSalesGstEnabled();
  const canReadTestGst = canPostLedger && testSalesGstEnabled();
  const canReadPurchaseGst = canPostLedger && testPurchaseGstEnabled();
  const today = isoDate(new Date());
  const [accounts, setAccounts] = useState<LedgerAccount[]>([]);
  const [reportKind, setReportKind] = useState<ReportKind>("trial-balance");
  const [reportScopeChoice, setReportScopeChoice] = useState<"manual" | "all_posted">(view !== "all" && canReconcile ? "all_posted" : "manual");
  const [asOf, setAsOf] = useState(today);
  const [start, setStart] = useState(`${today.slice(0, 7)}-01`);
  const [end, setEnd] = useState(today);
  const [reportAccount, setReportAccount] = useState("");
  const [report, setReport] = useState<ReportState>(null);
  const [coverageDate, setCoverageDate] = useState(today);
  const [coverage, setCoverage] = useState<SourceCoverage | null>(null);
  const [cashDate, setCashDate] = useState(today);
  const [cashReport, setCashReport] = useState<CashReconciliation | null>(null);
  const [gstActivityStart, setGstActivityStart] = useState(`${today.slice(0, 7)}-01`);
  const [gstActivityEnd, setGstActivityEnd] = useState(today);
  const [gstActivity, setGstActivity] = useState<TestGstActivity | null>(null);
  const [purchaseActivityStart, setPurchaseActivityStart] = useState(`${today.slice(0, 7)}-01`);
  const [purchaseActivityEnd, setPurchaseActivityEnd] = useState(today);
  const [purchaseActivity, setPurchaseActivity] = useState<TestPurchaseGstActivity | null>(null);
  const [reportCursors, setReportCursors] = useState<Array<string | null>>([null]);
  const [reportPage, setReportPage] = useState(0);
  const [accountForm, setAccountForm] = useState({ code: "", name: "", account_type: "asset" as LedgerAccount["account_type"] });
  const [voucher, setVoucher] = useState({ voucher_date: today, description: "", source_id: "" });
  const [lines, setLines] = useState<DraftLine[]>([
    { account_id: "", side: "debit", amount: "" },
    { account_id: "", side: "credit", amount: "" },
  ]);
  const [openingDate, setOpeningDate] = useState(today);
  const [openingConfirmation, setOpeningConfirmation] = useState("");
  const [openingCsv, setOpeningCsv] = useState("");
  const [openingLines, setOpeningLines] = useState<DraftLine[]>([
    { account_id: "", side: "debit", amount: "" },
    { account_id: "", side: "credit", amount: "" },
  ]);
  const [gstMapping, setGstMapping] = useState({ receivable_account_id: "", revenue_account_id: "",
    cgst_account_id: "", sgst_account_id: "", igst_account_id: "", notes: "" });
  const [gstReviews, setGstReviews] = useState<TestSalesGstReview[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [stores, setStores] = useState<Store[]>([]);
  const [storeId, setStoreId] = useState("");
  const [closeDate, setCloseDate] = useState(today);
  const [closeNotes, setCloseNotes] = useState("");
  const [closeConfirmation, setCloseConfirmation] = useState("");
  const [closeMappings, setCloseMappings] = useState({ receivable_account_id: "", revenue_account_id: "",
    cgst_account_id: "", sgst_account_id: "", igst_account_id: "" });
  const [closePreview, setClosePreview] = useState<StoreClosePreview | null>(null);
  const [storeCloses, setStoreCloses] = useState<StoreDailyClose[]>([]);
  const [reversalReason, setReversalReason] = useState("");

  const usableAccounts = useMemo(() => accounts.filter(account => account.is_active), [accounts]);
  useEffect(() => {
    const byCode = (code: string) => usableAccounts.find(account => account.code === code)?.id || "";
    setCloseMappings(previous => ({
      receivable_account_id: previous.receivable_account_id || byCode("CUSTOMERS-OWE"),
      revenue_account_id: previous.revenue_account_id || byCode("SALES"),
      cgst_account_id: previous.cgst_account_id || byCode("GST-OUT-CGST"),
      sgst_account_id: previous.sgst_account_id || byCode("GST-OUT-SGST"),
      igst_account_id: previous.igst_account_id || byCode("GST-OUT-IGST"),
    }));
  }, [usableAccounts]);
  const openingAccounts = useMemo(() => usableAccounts.filter(account =>
    account.account_type === "asset" || account.account_type === "liability" || account.account_type === "equity"
  ), [usableAccounts]);
  const rangeReport = reportKind === "profit-and-loss" || reportKind === "account-ledger" || reportKind === "day-book";
  const periodError = rangeReport && start > end
    ? "Start date must not be after end date."
    : "";

  async function loadAccounts() {
    const result = await ledgerRequest<LedgerAccount[]>("/accounts");
    setAccounts(result);
  }

  useEffect(() => {
    void loadAccounts().catch(failure => setError(failure instanceof Error ? failure.message : "Could not load ledger accounts."));
  }, []);

  useEffect(() => {
    if (!canCloseStoreDay) return;
    let active = true;
    void api.stores(false).then(result => {
      if (!active) return;
      const selected = result.items.filter(store => store.is_active);
      setStores(selected);
      setStoreId(current => current || selected[0]?.id || "");
    }).catch(failure => {
      if (active) setError(failure instanceof Error ? failure.message : "Could not load stores for daily close.");
    });
    void ledgerRequest<{ items: StoreDailyClose[] }>(`/store-daily-closes?start=${today.slice(0, 4)}-01-01&end=${today}`)
      .then(result => { if (active) setStoreCloses(result.items); })
      .catch(failure => { if (active) setError(failure instanceof Error ? failure.message : "Could not load store closes."); });
    return () => { active = false; };
  }, [canCloseStoreDay, user?.company_id]);

  function resetReport() {
    reportGeneration.current += 1;
    setReport(null);
    setGstActivity(null);
    setPurchaseActivity(null);
    setCoverage(null);
    setCashReport(null);
    setReportCursors([null]);
    setReportPage(0);
  }

  async function runReport(cursor: string | null = null, page = 0, cursors: Array<string | null> = [null]) {
    if (periodError) return;
    const generation = reportGeneration.current;
    setBusy(true);
    setError("");
    setMessage("");
    setReport(null);
    try {
      const query = rangeReport
        ? `?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`
        : `?as_of=${encodeURIComponent(asOf)}`;
      const path = reportKind === "account-ledger"
        ? `/reports/account-ledger/${encodeURIComponent(reportAccount)}`
        : `/reports/${reportKind}`;
      const result = await ledgerRequest<Record<string, unknown>>(`${path}${query}${reportScopeChoice === "all_posted" ? "&scope=all_posted" : ""}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
      if (generation !== reportGeneration.current) return;
      setReport(result);
      setReportCursors(cursors);
      setReportPage(page);
    } catch (failure) {
      if (generation === reportGeneration.current) setError(failure instanceof Error ? failure.message : "Could not load the report.");
    } finally {
      setBusy(false);
    }
  }

  async function loadCoverage() {
    const generation = reportGeneration.current;
    setBusy(true);
    setError("");
    setCoverage(null);
    try {
      const result = await ledgerRequest<unknown>(`/reports/source-coverage?as_of=${encodeURIComponent(coverageDate)}`);
      if (generation !== reportGeneration.current) return;
      if (!isSourceCoverage(result, coverageDate)) throw new Error("Source coverage response is incomplete or invalid.");
      setCoverage(result);
    } catch (failure) {
      if (generation === reportGeneration.current) setError(failure instanceof Error ? failure.message : "Could not load source coverage.");
    } finally {
      setBusy(false);
    }
  }

  async function loadCashReport() {
    const generation = reportGeneration.current;
    setBusy(true);
    setError("");
    setCashReport(null);
    try {
      const result = await ledgerRequest<unknown>(`/reports/cash-reconciliation?as_of=${encodeURIComponent(cashDate)}`);
      if (generation !== reportGeneration.current) return;
      if (!isCashReconciliation(result, cashDate)) throw new Error("Cash comparison response is incomplete or invalid.");
      setCashReport(result);
    } catch (failure) {
      if (generation === reportGeneration.current) setError(failure instanceof Error ? failure.message : "Could not load cash comparison.");
    } finally {
      setBusy(false);
    }
  }

  async function loadGstActivity() {
    const generation = reportGeneration.current;
    setBusy(true);
    setError("");
    setGstActivity(null);
    try {
      const result = await ledgerRequest<unknown>(`/reports/test-sales-gst-activity?start=${encodeURIComponent(gstActivityStart)}&end=${encodeURIComponent(gstActivityEnd)}`);
      if (generation !== reportGeneration.current) return;
      if (!isTestGstActivity(result, gstActivityStart, gstActivityEnd)) throw new Error("GST activity response is incomplete or invalid.");
      setGstActivity(result);
    } catch (failure) {
      if (generation === reportGeneration.current) setError(failure instanceof Error ? failure.message : "Could not load GST activity.");
    } finally {
      setBusy(false);
    }
  }

  async function loadPurchaseActivity() {
    const generation = reportGeneration.current;
    setBusy(true);
    setError("");
    setPurchaseActivity(null);
    try {
      const result = await ledgerRequest<unknown>(`/reports/test-purchase-gst-activity?start=${encodeURIComponent(purchaseActivityStart)}&end=${encodeURIComponent(purchaseActivityEnd)}`);
      if (generation !== reportGeneration.current) return;
      if (!isTestPurchaseGstActivity(result, purchaseActivityStart, purchaseActivityEnd)) throw new Error("Purchase GST activity response is incomplete or invalid.");
      setPurchaseActivity(result);
    } catch (failure) {
      if (generation === reportGeneration.current) setError(failure instanceof Error ? failure.message : "Could not load purchase GST activity.");
    } finally {
      setBusy(false);
    }
  }

  async function createAccount(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setMessage("");
    resetReport();
    try {
      await ledgerRequest("/accounts", { method: "POST", body: JSON.stringify(accountForm) });
      setAccountForm({ code: "", name: "", account_type: "asset" });
      await loadAccounts();
      setMessage("Ledger account created.");
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not create the account.");
    } finally {
      setBusy(false);
    }
  }

  async function postVoucher(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setMessage("");
    resetReport();
    try {
      const payload: ManualVoucherInput = {
        ...voucher,
        lines: lines.map((line): LedgerLineInput => ({
          account_id: line.account_id,
          debit: line.side === "debit" ? line.amount : "0",
          credit: line.side === "credit" ? line.amount : "0",
        })),
      };
      const result = await ledgerRequest<{ id: string; replayed: boolean }>("/vouchers", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setMessage(result.replayed ? "This manual voucher was already posted." : `Manual voucher posted (${result.id}).`);
      setVoucher({ voucher_date: today, description: "", source_id: "" });
      setLines([{ account_id: "", side: "debit", amount: "" }, { account_id: "", side: "credit", amount: "" }]);
    } catch (failure) {
      const detail = failure instanceof Error ? failure.message : "Could not confirm the voucher.";
      setError(`${detail} The voucher may have been posted. Check the day book or retry with the same reference and unchanged details.`);
    } finally {
      setBusy(false);
    }
  }

  function closeSourceInputs() {
    return { store_id: storeId, business_date: closeDate,
      ...Object.fromEntries(Object.entries(closeMappings).map(([key, value]) => [key, value || null])) };
  }

  async function prepareStoreDay() {
    setBusy(true); setError(""); setClosePreview(null); setCloseConfirmation("");
    try {
      const result = await ledgerRequest<StoreClosePreview>("/store-daily-closes/prepare", {
        method: "POST", body: JSON.stringify(closeSourceInputs()),
      });
      if (!result || !/^[0-9a-f]{64}$/.test(result.source_hash) || !Array.isArray(result.lines)
          || !result.totals || typeof result.posting_required !== "boolean") {
        throw new Error("The source close preview was incomplete.");
      }
      setClosePreview(result);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not prepare the store day.");
    } finally { setBusy(false); }
  }

  async function closeStoreDay(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (closeConfirmation !== "CLOSE STORE DAY" || !closePreview) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const result = await ledgerRequest<{ id: string; voucher_id: string; replayed: boolean }>("/store-daily-closes", {
        method: "POST",
        body: JSON.stringify({
          ...closeSourceInputs(),
          notes: closeNotes,
          confirmation: closeConfirmation,
          source_hash: closePreview.source_hash,
        }),
      });
      setMessage(result.voucher_id ? `Store day closed with voucher ${result.voucher_id}.`
        : "Store day reconciled. Already-posted sales were not posted a second time.");
      setClosePreview(null);
      setCloseConfirmation("");
      setCloseNotes("");
      const history = await ledgerRequest<{ items: StoreDailyClose[] }>(
        `/store-daily-closes?start=${closeDate.slice(0, 4)}-01-01&end=${today}`);
      setStoreCloses(history.items);
      resetReport();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not close the store day.");
    } finally {
      setBusy(false);
    }
  }

  async function reverseStoreDay(close: StoreDailyClose) {
    if (!reversalReason.trim()) {
      setError("Enter a reason before reversing a store close.");
      return;
    }
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const result = await ledgerRequest<{ reversal_voucher_id: string; replayed: boolean }>(
        `/store-daily-closes/${close.id}/reverse`,
        { method: "POST", body: JSON.stringify({ voucher_date: today, reason: reversalReason.trim() }) });
      setMessage(result.replayed
        ? `Store close was already reversed (voucher ${result.reversal_voucher_id}).`
        : `Store close reversed (voucher ${result.reversal_voucher_id}).`);
      setReversalReason("");
      setClosePreview(null);
      const history = await ledgerRequest<{ items: StoreDailyClose[] }>(
        `/store-daily-closes?start=${close.business_date.slice(0, 4)}-01-01&end=${today}`);
      setStoreCloses(history.items);
      resetReport();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not reverse the store close.");
    } finally {
      setBusy(false);
    }
  }

  async function postOpeningBalance(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (openingConfirmation !== "POST TEST OPENING ONLY") return;
    setBusy(true);
    setError("");
    setMessage("");
    resetReport();
    try {
      const result = await ledgerRequest<unknown>("/test-opening-balances", {
        method: "POST",
        body: JSON.stringify({
          opening_date: openingDate,
          confirmation: openingConfirmation,
          lines: openingLines.map((line): LedgerLineInput => ({
            account_id: line.account_id,
            debit: line.side === "debit" ? line.amount : "0",
            credit: line.side === "credit" ? line.amount : "0",
          })),
        }),
      });
      if (!result || typeof result !== "object" || !("scope" in result) || result.scope !== "test_only"
          || !("voucher_id" in result) || typeof result.voucher_id !== "string" || !result.voucher_id
          || !("replayed" in result) || typeof result.replayed !== "boolean") {
        throw new Error("The opening response was invalid.");
      }

      setMessage(result.replayed ? "This opening voucher was already posted."
        : `Opening voucher posted (${result.voucher_id}).`);
    } catch (failure) {
      const detail = failure instanceof Error ? failure.message : "Could not confirm the opening voucher.";
      setError(`${detail} The voucher may have been posted. Retry with the same date and unchanged lines; a different opening cannot be posted.`);
    } finally {
      setBusy(false);
    }
  }

  function prepareOpeningCsv() {
    setError("");
    setMessage("");
    setOpeningConfirmation("");
    try {
      const imported = parseOpeningCsv(openingCsv, openingAccounts);
      setOpeningLines(imported);
      setMessage("CSV prepared locally. Review the date and every opening line before confirming.");
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not prepare opening CSV.");
    }
  }

  async function loadGstReviews() {
    setBusy(true);
    setError("");
    try {
      const result = await ledgerRequest<{ items: TestSalesGstReview[] }>("/test-sales-gst-mapping-reviews");
      if (!Array.isArray(result.items) || result.items.some(item =>
        !item || typeof item.id !== "string" || typeof item.notes !== "string" || typeof item.created_at !== "string")) {
        throw new Error("The sales ledger mapping response was invalid.");
      }
      setGstReviews(result.items);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not load sales ledger mappings.");
    } finally {
      setBusy(false);
    }
  }

  async function createGstReview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setMessage("");
    setGstReviews(null);
    try {
      const result = await ledgerRequest<TestSalesGstReview>("/test-sales-gst-mapping-reviews", {
        method: "POST",
        body: JSON.stringify({ ...gstMapping,
          cgst_account_id: gstMapping.cgst_account_id || null,
          sgst_account_id: gstMapping.sgst_account_id || null,
          igst_account_id: gstMapping.igst_account_id || null }),
      });
      if (!result || typeof result.id !== "string" || !result.id) throw new Error("The sales ledger mapping response was invalid.");
      setMessage(`Sales ledger mapping saved (${result.id}). Billing will use it for new ledger invoices.`);
    } catch (failure) {
      const detail = failure instanceof Error ? failure.message : "Could not confirm the sales ledger mapping.";
      setError(`${detail} A mapping may have been recorded. Load mappings before retrying.`);
    } finally {
      setBusy(false);
    }
  }

  const reportRows: Record<string, unknown>[] = reportKind === "trial-balance"
    ? objectRows(report?.items)
    : reportKind === "profit-and-loss"
      ? [...objectRows(report?.income).map(row => ({ ...row, account_type: "income" })),
        ...objectRows(report?.expenses).map(row => ({ ...row, account_type: "expense" }))]
      : [...objectRows(report?.asset).map(row => ({ ...row, account_type: "asset" })),
        ...objectRows(report?.liability).map(row => ({ ...row, account_type: "liability" })),
        ...objectRows(report?.equity).map(row => ({ ...row, account_type: "equity" }))];
  const reportScope = report?.scope as ReportScope | undefined;
  const scopeMatches = reportScopeChoice === "manual"
    ? reportScope?.manual_only === true && reportScope.included_source_type === "manual"
      && Number.isSafeInteger(reportScope.excluded_posted_voucher_count)
      && reportScope.excluded_posted_voucher_count >= 0
      && Array.isArray(reportScope.excluded_posted_source_types)
    : reportScope?.manual_only === false && reportScope.included_source_type === "all_posted"
      && Number.isSafeInteger(reportScope.included_posted_voucher_count)
      && (reportScope.included_posted_voucher_count ?? -1) >= 0
      && Array.isArray(reportScope.included_posted_source_types);
  const displayedAccount = report?.account && typeof report.account === "object"
    ? report.account as Record<string, unknown> : null;

  return (
    <main className="ops-page general-ledger-page">
      <section className="ops-hero">
        <PortalHomeLink />
        <p className="eyebrow">Accounting</p>
        <h1>{viewTitles[view][0]}</h1>
        <p>{viewTitles[view][1]}</p>
      </section>
      <AccountingHelp help={viewHelp[view]} />

      {error ? <p className="ops-error" role="alert">{error}</p> : null}
      {message ? <p className="gl-success" role="status">{message}</p> : null}

      {show("vouchers") ? <section className="ops-card">
        <div className="ops-card-head"><h2>Ledger reports</h2></div>
        <div className="gl-report-controls">
          <label>Report
            <select value={reportKind} disabled={busy} onChange={event => { setReportKind(event.target.value as ReportKind); resetReport(); }}>
              <option value="trial-balance">Trial balance</option>
              <option value="profit-and-loss">Profit &amp; loss</option>
              <option value="balance-sheet">Balance sheet</option>
              <option value="account-ledger">Account ledger</option>
              <option value="day-book">Day book</option>
            </select>
          </label>
          {canReconcile ? <label>Voucher scope
            <select value={reportScopeChoice} disabled={busy} onChange={event => {
              setReportScopeChoice(event.target.value as "manual" | "all_posted");
              resetReport();
            }}>
              <option value="manual">Manual journals only</option>
              <option value="all_posted">All posted vouchers (complete books)</option>
            </select>
          </label> : null}
          {reportKind === "account-ledger" ? <label>Account<select value={reportAccount} disabled={busy}
            onChange={event => { setReportAccount(event.target.value); resetReport(); }}>
            <option value="">Select account</option>
            {accounts.map(account => <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
          </select></label> : null}
          {rangeReport ? <>
            <label>Start date<input type="date" value={start} disabled={busy} onChange={event => { setStart(event.target.value); resetReport(); }} /></label>
            <label>End date<input type="date" value={end} disabled={busy} onChange={event => { setEnd(event.target.value); resetReport(); }} /></label>
            <label>Period shortcut
              <select value="" disabled={busy} onChange={event => {
                const beginning = shortcutStart(end, event.target.value as PeriodShortcut);
                if (!beginning) {
                  setError("Enter a valid end date before choosing a period shortcut.");
                  return;
                }
                setError("");
                setStart(beginning);
                resetReport();
              }}>
                <option value="">Choose period to end date</option>
                <option value="daily">Daily</option>
                <option value="weekly">Weekly (Monday onwards)</option>
                <option value="monthly">Monthly</option>
                <option value="quarterly">Quarterly</option>
                <option value="half-yearly">Half-yearly (Apr–Sep, Oct–Mar)</option>
                <option value="financial-year">Financial year (Apr–Mar)</option>
              </select>
            </label>
          </> : <label>As of date<input type="date" value={asOf} disabled={busy} onChange={event => { setAsOf(event.target.value); resetReport(); }} /></label>}
          <button className="btn" type="button" disabled={busy || !!periodError || (reportKind === "account-ledger" && !reportAccount)} onClick={() => void runReport()}>
            {busy ? "Loading…" : "Run report"}
          </button>
        </div>
        {periodError ? <p role="alert" className="ops-error">{periodError}</p> : null}
        {report ? <>
          <div className="gl-report-scope" role="note">
            <strong>{reportScopeChoice === "manual"
              ? "Scope: manual journal vouchers only."
              : "Scope: all posted vouchers — sales, purchases, payments, loans, store closes and journals."}</strong>
            <p>{reportScope?.limitation ?? "Report scope is unavailable."}</p>
            {!scopeMatches
              ? <p className="gl-excluded-sources" role="alert">
                Scope metadata is missing or unexpected. Do not rely on this report as a complete ledger balance.
              </p>
              : reportScopeChoice === "all_posted"
              ? <p className="gl-excluded-sources" role="alert">
                Includes {reportScope?.included_posted_voucher_count} posted voucher(s)
                {(reportScope?.included_posted_source_types?.length ?? 0) > 0
                  ? ` (${reportScope?.included_posted_source_types?.join(", ")})` : ""}.
                Unposted or unintegrated transactions are missing. Not a complete financial statement.
              </p>
              : (reportScope?.excluded_posted_voucher_count ?? 0) > 0
              ? <p className="gl-excluded-sources" role="alert">
                Excluded from this report: {reportScope?.excluded_posted_voucher_count} other posted voucher(s)
                {(reportScope?.excluded_posted_source_types?.length ?? 0) > 0
                  ? ` (${reportScope?.excluded_posted_source_types.join(", ")})`
                  : ""}. This is not a complete ledger balance.
              </p>
              : <p>No non-manual posted vouchers were found within this report&apos;s date range. Operational workflows remain unintegrated.</p>}
          </div>
          {report.start && report.end ? <p className="ops-copy-note">Period: {String(report.start)} to {String(report.end)}</p>
            : report.as_of ? <p className="ops-copy-note">As of: {String(report.as_of)}</p> : null}
          {report.has_more && typeof report.next_cursor !== "string" ? <p className="ops-error" role="alert">
            More entries exist, but the next page is unavailable. Retry the report.
          </p> : null}
          {reportKind === "account-ledger" ? <div className="gl-table-wrap">
            <p>Account: {String(displayedAccount?.code ?? "")} · {String(displayedAccount?.name ?? "")}</p>
            <p>Opening balance: {money(report.opening_balance)} · Debit minus credit; a negative balance is credit.</p>
            <p>Period totals (all pages): Debits {money(report.period_debit_total)} · Credits {money(report.period_credit_total)}
              {" "}· Closing balance {money(report.closing_balance)}</p>
            <table><thead><tr><th>Date</th>{reportScopeChoice === "all_posted" ? <th>Source</th> : null}<th>Reference</th><th>Description</th><th>Debit</th><th>Credit</th><th>Running balance</th></tr></thead>
              <tbody>{objectRows(report.items).map((row, index) => <tr key={`${String(row.voucher_id)}-${String(row.line_no)}-${index}`}>
                <td>{String(row.voucher_date)}</td>{reportScopeChoice === "all_posted" ? <td>{String(row.source_type)}</td> : null}<td>{String(row.source_id)}</td><td>{String(row.description)}</td>
                <td>{money(row.debit)}</td><td>{money(row.credit)}</td><td>{money(row.running_balance)}</td>
              </tr>)}</tbody></table>
            <p className="gl-total">{report.has_more ? "Balance after this page" : "Closing balance"}: {money(report.displayed_closing_balance)}</p>
          </div> : reportKind === "day-book" ? <div className="gl-table-wrap">
            {objectRows(report.items).map(voucher => <section key={String(voucher.id)} className="gl-day-voucher">
              <h3>{String(voucher.voucher_date)} · {reportScopeChoice === "all_posted" ? `${String(voucher.source_type)} · ` : ""}{String(voucher.source_id)}</h3>
              <p>{String(voucher.description)}{voucher.reversal_of ? " · Reversal" : ""}</p>
              <table><thead><tr><th>Code</th><th>Account</th><th>Debit</th><th>Credit</th></tr></thead>
                <tbody>{objectRows(voucher.lines).map(line => <tr key={String(line.line_no)}>
                  <td>{String(line.code)}</td><td>{String(line.name)}</td><td>{money(line.debit)}</td><td>{money(line.credit)}</td>
                </tr>)}</tbody></table>
            </section>)}
            {!objectRows(report.items).length ? <p>No {reportScopeChoice === "manual" ? "manual " : ""}posted vouchers for this period.</p> : null}
          </div> :
          <div className="gl-table-wrap">
          <table>
            <thead><tr><th>Code</th><th>Account</th>{reportKind === "trial-balance"
              ? <><th>Debit balance</th><th>Credit balance</th></>
              : <><th>Account type</th><th>Amount</th></>}</tr></thead>
            <tbody>{reportRows.map((row, index) => <tr key={`${String(row.id)}-${index}`}>
              <td>{String(row.code ?? "")}</td><td>{String(row.name ?? "")}</td>
              {reportKind === "trial-balance"
                ? <><td>{money(row.debit_balance)}</td><td>{money(row.credit_balance)}</td></>
                : <><td>{String(row.account_type ?? "")}</td><td>{money(row.amount)}</td></>}
            </tr>)}
            {reportKind === "balance-sheet" ? <tr>
              <td></td><td>Unclosed earnings (profit or loss)</td><td>equity</td><td>{money(report.unclosed_earnings)}</td>
            </tr> : null}
            </tbody>
          </table>
          <p className="gl-total">
            {reportKind === "trial-balance"
              ? `Debits ${money(report.debit_total)} · Credits ${money(report.credit_total)}`
              : reportKind === "profit-and-loss"
                ? `Income ${money(report.income_total)} · Expenses ${money(report.expense_total)} · Net ${money(report.net_income)}`
                : `Assets ${money(report.asset_total)} · Liabilities + equity ${money(report.liabilities_and_equity)}`}
          </p>
          </div>}
          {reportKind === "account-ledger" || reportKind === "day-book" ? <div className="gl-report-controls">
            <button type="button" className="btn btn-secondary" disabled={busy || reportPage === 0}
              onClick={() => void runReport(reportCursors[reportPage - 1], reportPage - 1, reportCursors)}>Previous</button>
            <span>Page {reportPage + 1}</span>
            <button type="button" className="btn btn-secondary" disabled={busy || typeof report.next_cursor !== "string"}
              onClick={() => {
                if (typeof report.next_cursor !== "string") return;
                const next = report.next_cursor;
                const cursors = [...reportCursors.slice(0, reportPage + 1), next];
                void runReport(next, reportPage + 1, cursors);
              }}>Next</button>
          </div> : null}
        </> : <p className="ops-copy-note">Run a report to see manually posted general-ledger balances.</p>}
      </section> : null}

      {show("setup") ? <BooksSetupPanels /> : null}

      {show("setup") && canReconcile ? <section className="ops-card">
        <div className="ops-card-head"><h2>Is everything in the books?</h2></div>
        <p>Every bill, purchase and money movement should also appear in the books (the ledger). Pick a date and this
          check counts, for each kind of record up to that date, how many are already in the books and how many are
          not. A non-zero “Not in the books yet” number tells you where to look; it is a pointer, not a full audit.</p>
        <div className="gl-report-controls">
          <label>Check records up to<input type="date" value={coverageDate} disabled={busy}
            onChange={event => { setCoverageDate(event.target.value); setCoverage(null); }} /></label>
          <button type="button" className="btn" disabled={busy || !coverageDate} onClick={() => void loadCoverage()}>
            Check what is in the books
          </button>
        </div>
        {coverage ? <>
          <p role="alert">{coverage.limitation}</p>
          <div className="gl-table-wrap"><table>
            <thead><tr><th>Kind of record</th><th>Total records</th><th>In the books</th><th>Not in the books yet</th></tr></thead>
            <tbody>{coverage.items.map(row => <tr key={row.source}>
              <td>{row.source === "sales_invoices" ? "Sales bills" : row.source === "purchases" ? "Purchase bills" : "Money movements (cash, bank, UPI, card)"}</td>
              <td>{row.total}</td><td>{row.linked_to_posted_voucher}</td><td>{row.without_direct_posted_link}</td>
            </tr>)}</tbody>
          </table></div>
        </> : null}
      </section> : null}

      {show("setup") && canReconcile && cashLedgerEnabled() ? <section className="ops-card">
        <div className="ops-card-head"><h2>Do the account balances match the books?</h2></div>
        <p>For each cash, bank, UPI and card account, this compares the balance shown on the Cash &amp; Bank Accounts
          screen with the balance in the books. They should be equal. A difference usually means an entry was made
          before the account was linked to the books, or was entered on one side only.</p>
        <div className="gl-report-controls">
          <label>Cash comparison date<input type="date" value={cashDate} disabled={busy}
            onChange={event => { setCashDate(event.target.value); setCashReport(null); }} /></label>
          <button type="button" className="btn" disabled={busy || !cashDate} onClick={() => void loadCashReport()}>
            Compare cash balances
          </button>
        </div>
        {cashReport ? <>
          <p role="alert">{cashReport.limitation}</p>
          <div className="gl-table-wrap"><table>
            <thead><tr><th>Account</th><th>Ledger in the books</th><th>Balance on accounts screen</th><th>Balance in the books</th><th>Difference</th></tr></thead>
            <tbody>{cashReport.items.map(row => <tr key={row.account_id}>
              <td>{row.account_name}{row.is_active ? "" : " (inactive)"}</td>
              <td>{row.ledger_account_id ? `${row.ledger_code} · ${row.ledger_name}` : "Not mapped"}</td>
              <td>{money(row.operational_balance)}</td>
              <td>{row.ledger_balance === null ? "Not mapped" : money(row.ledger_balance)}</td>
              <td>{row.difference === null ? "Not mapped" : money(row.difference)}</td>
            </tr>)}</tbody>
          </table></div>
          {!cashReport.items.length ? <p>No cash or bank accounts found.</p> : null}
          <p className="ops-copy-note">Run again after changes; a matching balance does not prove complete accounting.</p>
        </> : null}
      </section> : null}

      {show("setup") && canReadTestGst && canReconcile ? <section className="ops-card">
        <div className="ops-card-head"><h2>GST service activity</h2></div>
        <p role="note">Only ledger-linked service invoices and cancellations are included by voucher date.
          This is not a GST return or a complete tax report.</p>
        <div className="gl-report-controls">
          <label>GST activity start<input type="date" value={gstActivityStart} disabled={busy}
            onChange={event => { setGstActivityStart(event.target.value); setGstActivity(null); }} /></label>
          <label>GST activity end<input type="date" value={gstActivityEnd} disabled={busy}
            onChange={event => { setGstActivityEnd(event.target.value); setGstActivity(null); }} /></label>
          <button type="button" className="btn" disabled={busy || !gstActivityStart || !gstActivityEnd || gstActivityStart > gstActivityEnd}
            onClick={() => void loadGstActivity()}>Show GST activity</button>
        </div>
        {gstActivity ? <>
          <p role="alert">{gstActivity.limitation}</p>
          <p>{gstActivity.invoice_count} invoice(s) · {gstActivity.voucher_count} voucher(s)</p>
          <div className="gl-table-wrap"><table>
            <thead><tr><th>Revenue</th><th>CGST output</th><th>SGST output</th><th>IGST output</th></tr></thead>
            <tbody><tr><td>{money(gstActivity.revenue)}</td><td>{money(gstActivity.cgst)}</td>
              <td>{money(gstActivity.sgst)}</td><td>{money(gstActivity.igst)}</td></tr></tbody>
          </table></div>
        </> : null}
      </section> : null}

      {show("setup") && canReadPurchaseGst && canReconcile ? <section className="ops-card">
        <div className="ops-card-head"><h2>GST purchase activity</h2></div>
        <p role="note">Only linked service and goods purchase vouchers and permitted cancellations are included by voucher date.
          Nonrecoverable tax is included in expense. This is not a GST return or a complete tax report.</p>
        <div className="gl-report-controls">
          <label>Purchase activity start<input type="date" value={purchaseActivityStart} disabled={busy}
            onChange={event => { setPurchaseActivityStart(event.target.value); setPurchaseActivity(null); }} /></label>
          <label>Purchase activity end<input type="date" value={purchaseActivityEnd} disabled={busy}
            onChange={event => { setPurchaseActivityEnd(event.target.value); setPurchaseActivity(null); }} /></label>
          <button type="button" className="btn" disabled={busy || !purchaseActivityStart || !purchaseActivityEnd || purchaseActivityStart > purchaseActivityEnd}
            onClick={() => void loadPurchaseActivity()}>Show purchase GST activity</button>
        </div>
        {purchaseActivity ? <>
          <p role="alert">{purchaseActivity.limitation}</p>
          <p>{purchaseActivity.purchase_count} purchase(s) · {purchaseActivity.voucher_count} voucher(s)</p>
          <div className="gl-table-wrap"><table>
            <thead><tr><th>Expense</th><th>Inventory asset</th><th>Payable</th><th>CGST input</th><th>SGST input</th><th>IGST input</th></tr></thead>
            <tbody><tr><td>{money(purchaseActivity.expense)}</td><td>{money(purchaseActivity.inventory)}</td><td>{money(purchaseActivity.payable)}</td>
              <td>{money(purchaseActivity.cgst)}</td><td>{money(purchaseActivity.sgst)}</td><td>{money(purchaseActivity.igst)}</td></tr></tbody>
          </table></div>
        </> : null}
      </section> : null}

      {show("setup") && canReviewTestGst ? <section className="ops-card">
        <div className="ops-card-head"><h2>Sales ledger mapping</h2></div>
        <p role="note">Choose the customer (Sundry Debtors), sales and GST output ledgers that billing posts to.
          Have your accountant confirm the GST treatment before going live.</p>
        <form className="gl-form" onSubmit={event => void createGstReview(event)}>
          {([
            ["receivable_account_id", "Receivable", "asset", true],
            ["revenue_account_id", "Revenue", "income", true],
            ["cgst_account_id", "CGST output", "liability", false],
            ["sgst_account_id", "SGST output", "liability", false],
            ["igst_account_id", "IGST output", "liability", false],
          ] as const).map(([field, label, type, required]) => <label key={field}>{label}
            <select required={required} disabled={busy} value={gstMapping[field]}
              onChange={event => setGstMapping({ ...gstMapping, [field]: event.target.value })}>
              <option value="">Select account</option>
              {usableAccounts.filter(account => account.account_type === type).map(account =>
                <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
            </select>
          </label>)}
          <label>Mapping review notes<input required maxLength={1000} disabled={busy} value={gstMapping.notes}
            onChange={event => setGstMapping({ ...gstMapping, notes: event.target.value })} /></label>
          <div className="gl-form-actions">
            <button className="btn" disabled={busy}>Save sales ledger mapping</button>
            <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => void loadGstReviews()}>Show saved mappings</button>
          </div>
        </form>
        {gstReviews ? <ul>{gstReviews.map(review => <li key={review.id}>{review.notes} · {review.id}</li>)}</ul> : null}
      </section> : null}

      {show("setup") && canOpenTestBalance ? <section className="ops-card">
        <div className="ops-card-head"><h2>Opening balances</h2></div>
        <div className="gl-critical-warning" role="note">
          <strong>Post opening balances once, when you start using the ledger.</strong>
          <p>One opening voucher is allowed per tenant and it cannot be reversed. This does not import history
            or reconcile cash, receivables, payables or stock. Activate the purchase and cash ledger settings
            before posting an opening on their accounts.</p>
          <p>Financial statements include this voucher. The server checks eligibility again before posting.</p>
        </div>
        <form className="gl-form gl-opening-form" onSubmit={event => void postOpeningBalance(event)}>
          <label>Opening date<input type="date" required max={today} disabled={busy} value={openingDate}
            onChange={event => setOpeningDate(event.target.value)} /></label>
          <label>Opening CSV<textarea disabled={busy} maxLength={100000} rows={5} value={openingCsv}
            onChange={event => setOpeningCsv(event.target.value)}
            placeholder={"account_code,debit,credit\n100,100.00,\n300,,100.00"} /></label>
          <p className="ops-copy-note">Paste unquoted CSV with exact account codes and debit/credit amounts.
            Preparing replaces the lines below but does not post them. After an uncertain posting, do not
            replace the lines: retry with the same date and lines.</p>
          <div className="gl-form-actions">
            <button type="button" className="btn btn-secondary" disabled={busy || !openingCsv.trim()}
              onClick={prepareOpeningCsv}>Prepare opening CSV</button>
          </div>
          {openingLines.map((line, index) => <div className="gl-line" key={index}>
            <label>Opening account<select required disabled={busy} value={line.account_id}
              onChange={event => setOpeningLines(openingLines.map((item, row) =>
                row === index ? { ...item, account_id: event.target.value } : item))}>
              <option value="">Select account</option>
              {openingAccounts.map(account => <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
            </select></label>
            <label>Opening side<select disabled={busy} value={line.side}
              onChange={event => setOpeningLines(openingLines.map((item, row) =>
                row === index ? { ...item, side: event.target.value as DraftLine["side"] } : item))}>
              <option value="debit">Debit</option><option value="credit">Credit</option>
            </select></label>
            <label>Opening amount<input required disabled={busy} type="number" min="0.01" step="0.01"
              inputMode="decimal" value={line.amount} onChange={event => setOpeningLines(openingLines.map((item, row) =>
                row === index ? { ...item, amount: event.target.value } : item))} /></label>
            {openingLines.length > 2 ? <button className="gl-remove-line" type="button" disabled={busy}
              aria-label="Remove opening line" onClick={() => setOpeningLines(openingLines.filter((_, row) => row !== index))}>Remove</button> : null}
          </div>)}
          <label>Type POST TEST OPENING ONLY to confirm<input required disabled={busy} value={openingConfirmation}
            onChange={event => setOpeningConfirmation(event.target.value)} /></label>
          <div className="gl-form-actions">
            <button type="button" className="btn btn-secondary" disabled={busy || openingLines.length >= 500}
              onClick={() => setOpeningLines([...openingLines, { account_id: "", side: "debit", amount: "" }])}>Add opening line</button>
            <button className="btn" disabled={busy || openingAccounts.length < 2 || openingConfirmation !== "POST TEST OPENING ONLY"}>
              Post opening balances
            </button>
          </div>
          <p className="ops-copy-note">Use distinct active balance-sheet accounts; total debits must equal total credits.
            Retry an uncertain submission with the exact same date and lines.</p>
        </form>
      </section> : null}

      {show("setup") ? <>
        <TestGstRefunds onLedgerChange={resetReport} />
        <TestVendorRefunds onLedgerChange={resetReport} />
        <TestInventoryReceipts onLedgerChange={resetReport} />
        <TestGoodsSalesReview accounts={accounts} />
      </> : null}

      {show("store-close") && canCloseStoreDay ? <section className="ops-card">
        <div className="ops-card-head"><h2>Store daily close</h2></div>
        <p>At the end of each day, close the store's books. Tenali adds up everything the store did that day from the
          saved bills and payments — sales, money received, the store's own expenses and its purchases — and shows you
          how much should be in each of the store's accounts. Count the cash drawer and check the UPI/card app against
          those figures, then post the close. Anything already in the books is shown but never counted twice.</p>
        <form className="gl-form" onSubmit={event => void closeStoreDay(event)}>
          <label>Store<select required disabled={busy} value={storeId} onChange={event => {
            setStoreId(event.target.value); setClosePreview(null); setCloseConfirmation("");
          }}>
            <option value="">Select store</option>
            {stores.map(store => <option key={store.id} value={store.id}>{store.code} · {store.name}</option>)}
          </select></label>
          <label>Business date<input type="date" required max={today} disabled={busy} value={closeDate} onChange={event => {
            setCloseDate(event.target.value); setClosePreview(null); setCloseConfirmation("");
          }} /></label>
          <label>Notes<textarea maxLength={1000} value={closeNotes} onChange={event => setCloseNotes(event.target.value)}
            placeholder="Optional close notes, cash count, and over/short explanation" /></label>
          <details className="gl-advanced"><summary>Advanced: ledgers used for this close (already filled in — change only if your accountant asks)</summary>
          {([["receivable_account_id", "Customers who owe us", "asset"],
             ["revenue_account_id", "Sales income", "income"], ["cgst_account_id", "GST collected (CGST)", "liability"],
             ["sgst_account_id", "GST collected (SGST)", "liability"], ["igst_account_id", "GST collected (IGST)", "liability"]] as const)
            .map(([field, label, type]) => <label key={field}>{label} ledger<select disabled={busy}
              value={closeMappings[field]} onChange={event => {
                setCloseMappings(previous => ({ ...previous, [field]: event.target.value }));
                setClosePreview(null); setCloseConfirmation("");
              }}>
              <option value="">Select account</option>
              {usableAccounts.filter(account => account.account_type === type).map(account =>
                <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
            </select></label>)}
          </details>
          <button type="button" className="btn btn-secondary" disabled={busy || !storeId}
            onClick={() => void prepareStoreDay()}>Work out today's totals</button>
          {closePreview ? <>
            <div className="ops-table-wrap"><table className="ops-table"><caption>Today at a glance</caption><tbody>
              <tr><th>Bills issued</th><td>{closePreview.invoice_count} bills · total sales {closePreview.totals.sales}
                {" "}(GST {closePreview.totals.gst}: CGST {closePreview.totals.cgst}, SGST {closePreview.totals.sgst}, IGST {closePreview.totals.igst})</td></tr>
              <tr><th>Sales already in the books</th><td>{closePreview.totals.already_posted_sales}
                {closePreview.unlinked_invoice_count ? ` · ${closePreview.unlinked_invoice_count} bills will be added by this close` : ""}</td></tr>
              <tr><th>Money received from customers</th><td>{closePreview.totals.receipts} ({closePreview.payment_count} payments)</td></tr>
              <tr><th>Store expenses paid</th><td>{closePreview.store_expenses_total ?? "0.00"} ({closePreview.store_expenses?.length || 0} entries)</td></tr>
              <tr><th>Purchases received at this store</th><td>{closePreview.store_purchases_total ?? "0.00"} ({closePreview.store_purchases?.length || 0} bills)</td></tr>
              {closePreview.before_books && (closePreview.before_books.invoices || closePreview.before_books.payments) ? <tr>
                <th>Before your books started</th><td>{closePreview.before_books.invoices} bills and {closePreview.before_books.payments} payments
                  {" "}were made before the books started. They are already inside the opening cash, bank and stock carried in, so this close leaves them out.</td></tr> : null}
            </tbody></table></div>
            {closePreview.store_accounts?.length ? <div className="ops-table-wrap"><table className="ops-table">
              <caption>What should be in each of this store's accounts for the day</caption>
              <thead><tr><th>Account</th><th>Money in</th><th>Money out</th><th>Change today</th></tr></thead>
              <tbody>{closePreview.store_accounts.map(account => <tr key={account.id}>
                <td>{account.nickname}{account.channel ? ` (${account.channel})` : ""}</td>
                <td>{account.money_in}</td><td>{account.money_out}</td><td>{account.net}</td></tr>)}</tbody></table></div> : null}
            {closePreview.store_expenses?.length ? <div className="ops-table-wrap"><table className="ops-table">
              <caption>Store expenses (already in the books when marked “Yes”)</caption>
              <thead><tr><th>Paid from</th><th>For</th><th>Amount</th><th>In the books</th></tr></thead>
              <tbody>{closePreview.store_expenses.map(expense => <tr key={expense.id}>
                <td>{expense.account_name}</td><td>{expense.description || expense.category.replace("business_", "")}</td>
                <td>{expense.amount}</td><td>{expense.in_books ? "Yes" : "Not yet"}</td></tr>)}</tbody></table></div> : null}
            {closePreview.store_purchases?.length ? <div className="ops-table-wrap"><table className="ops-table">
              <caption>Purchases received at this store</caption>
              <thead><tr><th>Bill</th><th>Supplier</th><th>Amount</th><th>Approved request</th><th>In the books</th></tr></thead>
              <tbody>{closePreview.store_purchases.map(purchase => <tr key={purchase.id}>
                <td>{purchase.voucher_number || purchase.bill_number}</td><td>{purchase.vendor_name || "—"}</td>
                <td>{purchase.total}</td><td>{purchase.requested ? "Yes" : "No request linked"}</td>
                <td>{purchase.in_books ? "Yes" : "Not yet"}</td></tr>)}</tbody></table></div> : null}
            <p>{closePreview.posting_required ? "This close will add the following entry to the books:" :
              "Everything for this day is already in the books. Posting the close simply locks the day with these totals."}</p>
            {closePreview.lines.length ? <table className="ops-table"><thead><tr><th>Ledger</th><th>Debit</th><th>Credit</th></tr></thead>
              <tbody>{closePreview.lines.map(line => <tr key={line.account_id}>
                <td>{accounts.find(account => account.id === line.account_id)?.name || line.account_id}</td>
                <td>{line.debit}</td><td>{line.credit}</td></tr>)}</tbody></table> : null}
          </> : null}
          <label>Type CLOSE STORE DAY to confirm<input required disabled={busy} value={closeConfirmation}
            onChange={event => setCloseConfirmation(event.target.value)} /></label>
          <button className="btn" disabled={busy || !storeId || !closePreview ||
            closeConfirmation !== "CLOSE STORE DAY"}>Post store close</button>
        </form>
        <p className="ops-copy-note">If a bill or payment changes after you prepare, prepare again. Once closed, that day's sales and payments for the store are locked; customer payments on later days can still be recorded. To correct a closed day, reverse the close (its history is kept) and close it again.</p>
        <h3>Store closes this year</h3>
        {storeCloses.length ? <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
          <th>Date</th><th>Store</th><th>Status</th><th>Saved sales</th><th>Saved GST</th>
          <th>Saved net receipts</th><th>Voucher</th><th>Notes</th><th>Correction</th>
        </tr></thead><tbody>{storeCloses.map(close => <tr key={close.id}>
          <td>{close.business_date}</td><td>{close.store_code} · {close.store_name}</td><td>{close.status}</td>
          <td>{close.source_totals?.sales ?? "Legacy manual close"}</td>
          <td>{close.source_totals?.gst ?? "—"}</td><td>{close.source_totals?.receipts ?? "—"}</td>
          <td>{close.voucher_id || "Already in the books - nothing extra posted"}</td><td>{close.notes || "—"}</td>
          <td>{close.status === "closed" ? <div className="gl-form-actions">
            <input aria-label={`Reason to reverse close ${close.business_date}`} maxLength={500}
              placeholder="Reversal reason" value={reversalReason} onChange={event => setReversalReason(event.target.value)} />
            <button className="btn btn-secondary" type="button" disabled={busy || !reversalReason.trim()}
              onClick={() => void reverseStoreDay(close)}>Reverse</button>
          </div> : close.reversal_voucher_id ? `Reversal ${close.reversal_voucher_id}` : "Reopened; no voucher"}</td>
        </tr>)}</tbody></table></div> : <p>No store closes recorded this year.</p>}
      </section> : null}

      {!show("vouchers") ? null : canPostLedger ? <section className="gl-entry-grid">
        <article className="ops-card">
          <div className="ops-card-head"><h2>Create ledger account</h2></div>
          <form className="gl-form" onSubmit={event => void createAccount(event)}>
            <label>Code<input required maxLength={40} pattern="[A-Za-z0-9](?:[A-Za-z0-9._]|/|-)*" value={accountForm.code}
              onChange={event => setAccountForm({ ...accountForm, code: event.target.value })} /></label>
            <label>Name<input required maxLength={160} value={accountForm.name}
              onChange={event => setAccountForm({ ...accountForm, name: event.target.value })} /></label>
            <label>Type<select value={accountForm.account_type} onChange={event => setAccountForm({
              ...accountForm, account_type: event.target.value as LedgerAccount["account_type"],
            })}>
              {["asset", "liability", "equity", "income", "expense"].map(type => <option key={type} value={type}>{type}</option>)}
            </select></label>
            <button className="btn" disabled={busy}>Create account</button>
          </form>
          <p className="ops-copy-note">Keep each business bank account as a separate asset ledger and each borrowing as a separate liability ledger. Account classification alone does not connect or reconcile bank activity.</p>
          <p className="ops-copy-note">New ledgers get the default group for their type; change it (for example Fixed Assets or Secured Loans) under Chart of Accounts.</p>
        </article>
        <article className="ops-card">
          <div className="ops-card-head"><h2>Post manual voucher</h2></div>
          <form className="gl-form" onSubmit={event => void postVoucher(event)}>
            <label>Date<input type="date" required value={voucher.voucher_date}
              onChange={event => setVoucher({ ...voucher, voucher_date: event.target.value })} /></label>
            <label>Manual reference<input required maxLength={200} pattern="[A-Za-z0-9](?:[A-Za-z0-9._]|/|-)*" value={voucher.source_id}
              onChange={event => setVoucher({ ...voucher, source_id: event.target.value })} /></label>
            <label>Description<input required maxLength={500} value={voucher.description}
              onChange={event => setVoucher({ ...voucher, description: event.target.value })} /></label>
            {lines.map((line, index) => <div className="gl-line" key={index}>
              <label>Account<select required value={line.account_id} onChange={event => setLines(lines.map((item, row) =>
                row === index ? { ...item, account_id: event.target.value } : item))}>
                <option value="">Select account</option>
                {usableAccounts.map(account => <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
              </select></label>
              <label>Side<select value={line.side} onChange={event => setLines(lines.map((item, row) =>
                row === index ? { ...item, side: event.target.value as DraftLine["side"] } : item))}>
                <option value="debit">Debit</option><option value="credit">Credit</option>
              </select></label>
              <label>Amount<input required type="number" min="0.01" step="0.01" inputMode="decimal" value={line.amount}
                onChange={event => setLines(lines.map((item, row) =>
                  row === index ? { ...item, amount: event.target.value } : item))} /></label>
              {lines.length > 2 ? <button className="gl-remove-line" type="button" aria-label="Remove line"
                onClick={() => setLines(lines.filter((_, row) => row !== index))}>Remove</button> : null}
            </div>)}
            <div className="gl-form-actions">
              <button type="button" className="btn btn-secondary" disabled={lines.length >= 500}
                onClick={() => setLines([...lines, { account_id: "", side: "debit", amount: "" }])}>Add line</button>
              <button className="btn" disabled={busy || !usableAccounts.length}>Post manual voucher</button>
            </div>
            <p className="ops-copy-note">Debits must equal credits. Each reference can be used only once, so the same entry can't be saved twice.</p>
          </form>
        </article>
      </section> : <p className="ops-copy-note">Only workspace owners, administrators and accountants can create accounts or post vouchers.</p>}
    </main>
  );
}
