import { FormEvent, ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowRight, CheckCircle2, TrendingUp, Truck, Users, Wallet } from "lucide-react";
import { useAuth } from "../features/auth";
import { useBooksMode } from "../features/booksMode";
import { api } from "../api";
import type { Account, SimpleReturnableSale, SimpleSaleReturn } from "../types";
import {
  ACCOUNT_GROUPS, ACCOUNT_TYPE_LABELS, financialYearStart, formatMoney, groupLabel, ledgerRequest,
  type LedgerAccount, type LedgerDirectory, type LedgerRef,
} from "../features/generalLedger";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { AccountingHelp, type HelpContent } from "../components/AccountingHelp";
import { CompanyBankAccounts } from "../components/CompanyBankAccounts";
import { CompanyBooksSetup } from "../components/CompanyBooksSetup";
import { balanceSheetCsv, downloadCsv, periodTrialBalanceCsv, profitAndLossCsv } from "../features/auditPack";
import "../styles/general-ledger.css";
import "../styles/accounting.css";

const isoDate = (value: Date) => new Date(value.getTime() - value.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
const errorText = (failure: unknown, fallback: string) => failure instanceof Error ? failure.message : fallback;
type Row = Record<string, unknown>;
const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;
type CashBankRow = LedgerDirectory["cash_bank"][number];
function accountKindLabel(row: CashBankRow) {
  if (row.kind === "cash") return "Cash";
  const code = row.ledger?.code || "";
  if (code.startsWith("ACC-CARD") || /card/i.test(row.name)) return "Card machine";
  if (code.startsWith("ACC-UPI") || /\bupi\b/i.test(row.name)) return "UPI";
  return "Bank";
}

function AccountingShell({ title, intro, help, children }:
  { title: string; intro: string; help: HelpContent; children: ReactNode }) {
  return <main className="ops-page general-ledger-page">
    <section className="ops-hero">
      <PortalHomeLink />
      <p className="eyebrow">Accounting</p>
      <h1>{title}</h1>
      <p>{intro}</p>
    </section>
    <AccountingHelp help={help} />
    {children}
  </main>;
}

function useCanPost() {
  const { user } = useAuth();
  return user?.role === "owner" || user?.role === "admin" || user?.role === "accountant";
}

function useDirectory(asOf: string) {
  const [directory, setDirectory] = useState<LedgerDirectory | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(async () => {
    setError("");
    try {
      setDirectory(await ledgerRequest<LedgerDirectory>(`/reports/ledger-directory?as_of=${asOf}`));
    } catch (failure) {
      setError(errorText(failure, "Could not load ledgers."));
    }
  }, [asOf]);
  useEffect(() => { void load(); }, [load]);
  return { directory, error, reload: load };
}

function Kpi({ label, value, note, to }: { label: string; value: string; note?: string; to?: string }) {
  return <div className="acct-kpi"><span>{label}</span><strong>{to ? <Link to={to}>{value}</Link> : value}</strong>
    {note ? <small>{note}</small> : null}</div>;
}

// ---------------------------------------------------------------- dashboard
const dashboardHelp: HelpContent = {
  what: "A one-page picture of the business from the general ledger: money in hand and bank, what customers and suppliers owe, loans, stock, GST and this year's profit.",
  when: "Open it every morning and after the store close each evening.",
  steps: [
    "Check that Cash-in-Hand matches the counted cash in the store drawer.",
    "Check Bank Accounts against the bank app or passbook.",
    "Follow up customers listed under ‘Customers owe us’ and pay suppliers due under ‘We owe suppliers’.",
    "If ‘Books balance’ shows a warning, open Financial statements → Trial balance and contact your accountant.",
  ],
  tip: "Every number is clickable and opens the ledger screen with the detail behind it.",
};

export function AccountingDashboardPage() {
  const today = isoDate(new Date());
  const { directory, error } = useDirectory(today);
  const [pl, setPl] = useState<Row | null>(null);
  const [bs, setBs] = useState<Row | null>(null);
  const [reportError, setReportError] = useState("");
  useEffect(() => {
    const start = financialYearStart(today);
    Promise.all([
      ledgerRequest<Row>(`/reports/profit-and-loss?start=${start}&end=${today}&scope=all_posted`),
      ledgerRequest<Row>(`/reports/balance-sheet?as_of=${today}&scope=all_posted`),
    ]).then(([profit, sheet]) => { setPl(profit); setBs(sheet); })
      .catch(failure => setReportError(errorText(failure, "Could not load statements.")));
  }, [today]);
  const s = directory?.summary || {};
  const balanced = bs ? Math.abs(Number(bs.asset_total) - Number(bs.liabilities_and_equity)) < 0.005 : null;
  const gstNet = Number(s.tax_payable || 0) - Number(s.tax_receivable || 0);
  const cash = Number(s.cash_in_hand || 0);
  const bank = Number(s.bank_accounts || 0);
  const profit = Number(pl?.net_income ?? 0);
  const customersOwing = directory?.customers.parties.length ?? 0;
  const suppliersOwed = directory?.suppliers.parties.length ?? 0;
  const checks = [
    balanced === false ? { text: "The books do not balance. Open the trial balance and ask your accountant", to: "/portal/accounting/statements", tone: "red" } : null,
    cash < 0 ? { text: "Cash in hand is below zero. A sale or expense was probably recorded against the wrong account", to: "/portal/accounting/ledgers", tone: "red" } : null,
    customersOwing ? { text: `Collect from ${plural(customersOwing, "customer")} with unpaid bills`, to: "/portal/receivables", tone: "amber" } : null,
    suppliersOwed ? { text: `Pay ${plural(suppliersOwed, "supplier")} with open bills`, to: "/portal/accounting/ledgers?tab=suppliers", tone: "amber" } : null,
    gstNet > 0 ? { text: `GST of ${formatMoney(gstNet)} is due after input credit`, to: "/portal/accounting/statements", tone: "amber" } : null,
  ].filter(item => item !== null);
  return <AccountingShell title="Accounting dashboard" help={dashboardHelp}
    intro="Your business at a glance — cash, bank, who owes you, what you owe, and profit, from everything you have recorded.">
    {error || reportError ? <p className="ops-error" role="alert">{error || reportError}</p> : null}
    <section className="dashboard-glance" aria-label="At a glance">
      <Link className="dashboard-glance-card tone-primary" to="/portal/accounting/ledgers"><span className="dashboard-glance-icon"><Wallet size={18} /></span>
        <span className="dashboard-glance-label">Money available</span><strong>{formatMoney(cash + bank)}</strong>
        <small>Cash in shops {formatMoney(cash)} · bank {formatMoney(bank)}</small></Link>
      <Link className="dashboard-glance-card tone-amber" to="/portal/accounting/ledgers?tab=customers"><span className="dashboard-glance-icon"><Users size={18} /></span>
        <span className="dashboard-glance-label">Customers owe us</span><strong>{formatMoney(s.receivables)}</strong>
        <small>{plural(customersOwing, "customer")} with open bills</small></Link>
      <Link className={`dashboard-glance-card ${Number(s.payables || 0) > 0 ? "tone-red" : "tone-primary"}`} to="/portal/accounting/ledgers?tab=suppliers"><span className="dashboard-glance-icon"><Truck size={18} /></span>
        <span className="dashboard-glance-label">We owe suppliers</span><strong>{formatMoney(s.payables)}</strong>
        <small>{plural(suppliersOwed, "supplier")} with open bills</small></Link>
      <Link className={`dashboard-glance-card ${profit >= 0 ? "tone-green" : "tone-red"}`} to="/portal/accounting/statements"><span className="dashboard-glance-icon"><TrendingUp size={18} /></span>
        <span className="dashboard-glance-label">{profit >= 0 ? "Profit this year" : "Loss this year"}</span><strong>{pl ? formatMoney(Math.abs(profit)) : "…"}</strong>
        <small>Income {formatMoney(pl?.income_total as string)} − expenses {formatMoney(pl?.expense_total as string)}</small></Link>
    </section>
    <section className="dashboard-panel dashboard-attention" aria-labelledby="acct-attention-title">
      <h2 id="acct-attention-title">Needs your attention</h2>
      {checks.length ? <ul>{checks.map(item => <li key={item.text} className={`tone-${item.tone}`}><Link to={item.to}><span>{item.text}</span><ArrowRight size={16} /></Link></li>)}</ul>
        : <p className="dashboard-all-clear"><CheckCircle2 size={18} />All clear. The books balance and nothing is waiting.</p>}
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>Loans, stock and tax</h2></div>
      <div className="acct-kpis">
        <Kpi label="Loans taken (we must repay)" value={formatMoney(s.loans_taken)} to="/portal/accounting/ledgers?tab=loans" />
        <Kpi label="Loans given (others must repay us)" value={formatMoney(s.loans_given)} to="/portal/accounting/ledgers?tab=loans" />
        <Kpi label="Stock value at cost" value={formatMoney(s.stock)} />
        <Kpi label={gstNet >= 0 ? "GST payable (net of input credit)" : "GST input credit available"}
          value={formatMoney(Math.abs(gstNet))} note={`Output ${formatMoney(s.tax_payable)} · input ${formatMoney(s.tax_receivable)}`} />
        <div className="acct-kpi"><span>Books balance</span>
          <strong className={balanced === false ? "acct-warn" : "acct-ok"}>
            {balanced === null ? "Checking…" : balanced ? "Balanced" : "Needs review"}</strong>
          <small>Assets {formatMoney(bs?.asset_total as string)} = liabilities + capital {formatMoney(bs?.liabilities_and_equity as string)}</small></div>
      </div>
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>Daily routine</h2></div>
      <ol className="acct-steps">
        <li><h3>Sell</h3><p>Bill customers in <Link to="/portal/billing">Sales &amp; Quotations</Link>. Each bill posts sales, GST, stock and cost of goods automatically.</p></li>
        <li><h3>Pay store expenses</h3><p>Record rent, salary and other spends in <Link to="/portal/business-payments">Expenses</Link>.</p></li>
        <li><h3>Collect dues</h3><p>Record customer payments in <Link to="/portal/receivables">Customer collections</Link>.</p></li>
        <li><h3>Match card payouts</h3><p>When the bank pays in card or UPI money, record it in <Link to="/portal/accounting/card-settlements">Card settlements</Link>.</p></li>
        <li><h3>Handle returns</h3><p>Take goods back and refund in <Link to="/portal/accounting/returns">Sales returns</Link>.</p></li>
        <li><h3>Close the store day</h3><p>Count the cash and post the day in <Link to="/portal/accounting/store-close">Store close</Link>.</p></li>
        <li><h3>Review</h3><p>Check this dashboard and the <Link to="/portal/accounting/statements">Balance sheet &amp; profit</Link> report.</p></li>
      </ol>
    </section>
  </AccountingShell>;
}

// ---------------------------------------------------------------- guide
const guideHelp: HelpContent = {
  what: "A plain-language introduction to the accounting screens and the order to use them in.",
  when: "Read it once when you start, and whenever you are unsure which screen to use.",
  steps: ["Follow the setup steps once.", "Then follow the daily and monthly routines."],
};

const bankAccountsHelp: HelpContent = {
  what: "The business's own bank accounts, and the status of the books: every money account (bank, shop cash drawer, UPI, card machine) and the ledger page it is linked to.",
  when: "When the business opens a new bank account, or to check that every money account is linked to the books.",
  steps: [
    "Type the bank account's name, e.g. \"HDFC Current A/c 1234\".",
    "Type its closing balance at the end of yesterday, from the bank statement or passbook. This becomes its opening balance today.",
    "Press Add bank account. Tenali creates a ledger page with the same name and links the two — nothing to link by hand.",
    "Record today's money (sales, payments, transfers) on the normal screens afterwards, so nothing is counted twice.",
  ],
  tip: "Example: the statement shows ₹1,20,000 at the end of yesterday. Type 1,20,000. The balance sheet then shows this bank with ₹1,20,000 on the asset side, balanced by \"Opening balances\" on the owner's side.",
};

/** After first-day setup, new bank accounts and their opening balances are added here, with the books status below. */
const simpleBankAccountsHelp: HelpContent = {
  what: "The business's own bank accounts with their balances, every shop cash drawer, UPI and card machine, and the loans still to be repaid.",
  when: "When the business opens a new bank account, or to see all money accounts and loans in one place.",
  steps: [
    "Type the bank account's name, e.g. \"HDFC Current A/c 1234\".",
    "Type its closing balance at the end of yesterday, from the bank statement or passbook.",
    "Press Add bank account. It then appears in every \"paid from\" and \"received into\" list.",
    "Record new loans in Borrowing & Lending; they are listed here with what is still to be repaid.",
  ],
};

export function BankAccountsPage() {
  const { ledgerScreens } = useBooksMode();
  return <AccountingShell title={ledgerScreens ? "Bank accounts & opening balances" : "Bank accounts, money & loans"}
    help={ledgerScreens ? bankAccountsHelp : simpleBankAccountsHelp}
    intro={ledgerScreens ? "Add a new bank account with yesterday's closing balance as its opening balance. Each account gets its own ledger page automatically."
      : "Add a new bank account with yesterday's closing balance. Below are all your money accounts and the loans still to be repaid."}>
    <CompanyBankAccounts />
    <CompanyBooksSetup />
  </AccountingShell>;
}

export function AccountingGuidePage() {
  const { ledgerScreens } = useBooksMode();
  return ledgerScreens ? <BooksAccountingGuide /> : <SimpleAccountingGuide />;
}

const simpleGuideHelp: HelpContent = {
  what: "A plain-language introduction to the money screens in simple accounting, and the order to use them in.",
  when: "Read it once when you start, and whenever you are unsure which screen to use.",
  steps: ["Do the one-time setup.", "Then follow the daily and monthly routines."],
};

function SimpleAccountingGuide() {
  const { user } = useAuth();
  const manager = user?.role === "owner" || user?.role === "admin";
  return <AccountingShell title="Getting started with simple accounting" help={simpleGuideHelp}
    intro="Tenali keeps your bills, stock, money and loans. There are no ledgers or debits and credits to learn: record what happens, and the balances keep themselves.">
    <section className="ops-card">
      <div className="ops-card-head"><h2>What simple accounting keeps</h2></div>
      <ul>
        <li><strong>Sales and purchases</strong> with GST on every bill, and the stock they move.</li>
        <li><strong>Money accounts</strong>: the balance of each shop cash drawer, UPI, card machine and bank account.</li>
        <li><strong>Dues</strong>: what each customer still owes you and what you still owe each supplier.</li>
        <li><strong>Expenses and loans</strong>: rent, salaries and fees, money borrowed or lent, and the interest on it.</li>
      </ul>
      <p className="ops-copy-note">Profit &amp; loss, balance sheet, GST returns and the day-end close come with the full books.
        {manager ? <> If you want Tenali to be your complete finance system, see <Link to="/portal/setup">First-day setup</Link>.</> : null}</p>
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>One-time setup</h2></div>
      <ol className="acct-steps">
        <li><h3>First-day setup</h3><p>Do <Link to="/portal/setup">First-day setup</Link> once: business details, shops, and what the business already has (cash, bank, stock, dues and loans).</p></li>
        <li><h3>Bank accounts</h3><p>Add each bank account with yesterday's closing balance in <Link to="/portal/accounting/bank-accounts">Bank accounts setup</Link>. Each shop already has its own cash drawer, UPI and card-machine accounts.</p></li>
        <li><h3>Products and contacts</h3><p>Add <Link to="/portal/inventory">products</Link> and <Link to="/portal/parties">customers and suppliers</Link>, so they appear in the drop-down lists.</p></li>
        <li><h3>Loans</h3><p>Record loans in <Link to="/portal/settlements">Borrowing &amp; Lending</Link> and set the interest rate. Each month record the instalment; Tenali splits it into the part that reduces the loan and the interest.</p></li>
      </ol>
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>Every day</h2></div>
      <ol className="acct-steps">
        <li><h3>Buy stock</h3><p><Link to="/portal/purchases">Purchases</Link> adds the stock and tracks what you owe the supplier.</p></li>
        <li><h3>Sell</h3><p><Link to="/portal/billing">Sales &amp; Quotations</Link> takes the stock out and records the money received, or what the customer owes.</p></li>
        <li><h3>Collect and pay</h3><p>Record customer payments in <Link to="/portal/receivables">Customer collections</Link>, and rent, salaries and supplier payments in <Link to="/portal/business-payments">Expenses</Link>.</p></li>
        <li><h3>Returns</h3><p>When a customer brings goods back from a paid bill, use <Link to="/portal/accounting/returns">Sales returns</Link>: the stock comes back and the refund leaves the account you choose.</p></li>
      </ol>
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>Every month</h2></div>
      <ol className="acct-steps">
        <li><h3>Check the balances</h3><p>Compare each balance in <Link to="/portal/accounts">Cash &amp; bank</Link> with the cash drawer, bank statement and card machine report.</p></li>
        <li><h3>Card payouts</h3><p>Record what the bank actually received in <Link to="/portal/accounting/card-settlements">Card settlements</Link>; the fee is counted as bank and card fees.</p></li>
        <li><h3>Spending</h3><p>The summary at the top of <Link to="/portal/business-payments">Expenses</Link> adds up expenses, supplier payments, fees and loan interest.</p></li>
        <li><h3>Share with your accountant</h3><p>Download the sales, purchase and GST registers from <Link to="/portal/reports">Reports &amp; exports</Link>.</p></li>
      </ol>
    </section>
  </AccountingShell>;
}

function BooksAccountingGuide() {
  return <AccountingShell title="Getting started with accounting" help={guideHelp}
    intro="Tenali keeps Tally-style books for you. Most entries are created automatically from billing, purchases, payments and loans.">
    <section className="ops-card">
      <div className="ops-card-head"><h2>Five words to know</h2></div>
      <ul>
        <li><strong>Ledger</strong> — one account in the books, e.g. “Store cash”, “HDFC current account”, “Sales”, “Rent”.</li>
        <li><strong>Group</strong> — the Tally heading a ledger sits under: Bank Accounts, Cash-in-Hand, Sundry Debtors, Sundry Creditors, Unsecured Loans, Fixed Assets, Duties &amp; Taxes, Sales, Direct/Indirect Expenses.</li>
        <li><strong>Voucher</strong> — one balanced entry. Every voucher has equal debits and credits.</li>
        <li><strong>Debit / credit</strong> — money or value coming in to an asset or expense is a debit; owing more, earning income or adding capital is a credit.</li>
        <li><strong>Store close</strong> — the end-of-day step that freezes a store's sales and receipts and posts anything not yet in the books.</li>
      </ul>
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>One-time setup</h2></div>
      <ol className="acct-steps">
        <li><h3>Company setup</h3><p>Do the <Link to="/portal/company?tab=first-day">First-day setup</Link> tab in Company Setup once. It enters the business details, adds shops, records what the business already has (cash, bank, stock, dues and loans), and then opens the books — carrying all of that in. This creates every standard ledger and links your main office cash, UPI, card and bank accounts. Later bank accounts are added in <Link to="/portal/accounting/bank-accounts">Bank accounts &amp; opening balances</Link>.</p></li>
        <li><h3>Stores</h3><p>Create each shop, warehouse and the online store in <Link to="/portal/stores">Stores &amp; Warehouses</Link>. Each shop gets its own cash drawer, UPI and card-machine accounts, linked to ledgers automatically.</p></li>
        <li><h3>Chart of accounts</h3><p>Open <Link to="/portal/accounting/chart">Chart of accounts</Link> to see every ledger under its Tally group. Add ledgers only for extra things you use, such as furniture or a new kind of expense.</p></li>
        <li><h3>Loans</h3><p>Record loans in <Link to="/portal/settlements">Borrowing &amp; Lending</Link>. Each lender or borrower is linked to its own loan ledger the first time. Set the interest rate there; each month record the instalment and Tenali splits it into principal and interest.</p></li>
      </ol>
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>Every day</h2></div>
      <ol className="acct-steps">
        <li><h3>Buy stock</h3><p><Link to="/portal/purchases">Purchases</Link> posts stock, GST input credit and the supplier balance (Sundry Creditors).</p></li>
        <li><h3>Sell</h3><p><Link to="/portal/billing">Sales &amp; Quotations</Link> posts sales, GST, cost of goods and the customer balance (Sundry Debtors) or cash received.</p></li>
        <li><h3>Collect and pay</h3><p>Use <Link to="/portal/receivables">Receivables &amp; Collections</Link> for customer payments and <Link to="/portal/business-payments">Expenses</Link> for expenses and supplier payments.</p></li>
        <li><h3>Returns</h3><p>Use <Link to="/portal/accounting/returns">Sales returns</Link>: stock goes back, sales and GST reduce, and the refund leaves the chosen cash or bank account.</p></li>
        <li><h3>Close each store</h3><p><Link to="/portal/accounting/store-close">Store close</Link> totals the day for that store and posts the consolidated entry to the main ledger.</p></li>
      </ol>
    </section>
    <section className="ops-card">
      <div className="ops-card-head"><h2>Every month</h2></div>
      <ol className="acct-steps">
        <li><h3>Check each ledger</h3><p><Link to="/portal/accounting/ledgers">Ledgers</Link> shows every store cash drawer, bank, loan, customer and supplier balance. Open a ledger to see each entry.</p></li>
        <li><h3>Reconcile</h3><p>Setup &amp; checks → cash reconciliation compares each cash/bank account with its ledger.</p></li>
        <li><h3>Statements</h3><p><Link to="/portal/accounting/statements">Financial statements</Link> gives the balance sheet, profit &amp; loss and trial balance, grouped the Tally way.</p></li>
        <li><h3>Corrections</h3><p>Never delete — post a correcting voucher or reverse one in <Link to="/portal/accounting/vouchers">Vouchers &amp; day book</Link>.</p></li>
      </ol>
    </section>
  </AccountingShell>;
}

// ---------------------------------------------------------------- chart of accounts
const chartHelp: HelpContent = {
  what: "The list of every ledger, arranged under Tally groups (assets, liabilities, capital, income, expenses) with today's balance.",
  when: "During setup, when you need a new ledger (a new bank, loan, asset or expense head), or when a ledger is under the wrong group.",
  steps: [
    "Find the ledger under its group. The group decides where it appears in the balance sheet and P&L.",
    "To move a ledger, pick the correct group in the ‘Change group’ list. Its type (asset, liability…) cannot change once created.",
    "To add a ledger, fill the form at the bottom: a short unique code, a clear name, the type and the group.",
  ],
  tip: "Keep one ledger per real bank account, per loan and per store cash drawer — it makes reconciliation easy.",
};

export function ChartOfAccountsPage() {
  const canPost = useCanPost();
  const today = isoDate(new Date());
  const { directory, error, reload } = useDirectory(today);
  const [message, setMessage] = useState("");
  const [failure, setFailure] = useState("");
  const [form, setForm] = useState({ code: "", name: "", account_type: "asset" as LedgerAccount["account_type"], account_group: "" });
  const byType = useMemo(() => {
    const result: Record<string, LedgerDirectory["groups"]> = {};
    for (const group of directory?.groups || []) (result[group.account_type] ||= []).push(group);
    return result;
  }, [directory]);
  async function regroup(ledger: LedgerRef, group: string) {
    setFailure(""); setMessage("");
    try {
      await ledgerRequest(`/accounts/${ledger.id}`, { method: "PUT", body: JSON.stringify({ account_group: group }) });
      setMessage(`${ledger.name} moved to ${groupLabel(group)}.`);
      await reload();
    } catch (problem) { setFailure(errorText(problem, "Could not change the group.")); }
  }
  async function create(event: FormEvent) {
    event.preventDefault();
    setFailure(""); setMessage("");
    try {
      await ledgerRequest("/accounts", { method: "POST", body: JSON.stringify({ ...form, account_group: form.account_group || null }) });
      setMessage(`Ledger ${form.code} created.`);
      setForm({ code: "", name: "", account_type: form.account_type, account_group: "" });
      await reload();
    } catch (problem) { setFailure(errorText(problem, "Could not create the ledger.")); }
  }
  return <AccountingShell title="Chart of accounts" help={chartHelp}
    intro="Every ledger in the books, grouped the Tally way, with its balance today.">
    {error || failure ? <p className="ops-error" role="alert">{error || failure}</p> : null}
    {message ? <p className="gl-success" role="status">{message}</p> : null}
    <section className="ops-card acct-tree">
      {(["asset", "liability", "equity", "income", "expense"] as const).map(type => <div key={type}>
        <h2>{ACCOUNT_TYPE_LABELS[type]}</h2>
        {(byType[type] || []).map(group => <div key={group.account_group}>
          <h3>{groupLabel(group.account_group)} <span className="acct-amount">· {formatMoney(group.balance)}</span></h3>
          <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
            <th>Code</th><th>Ledger</th><th className="acct-amount">Balance</th>{canPost ? <th>Change group</th> : null}
          </tr></thead><tbody>{group.ledgers.map(ledger => <tr key={ledger.id}>
            <td>{ledger.code}</td>
            <td><Link to={`/portal/accounting/ledgers?ledger=${ledger.id}`}>{ledger.name}</Link>{ledger.active ? "" : " (inactive)"}</td>
            <td className="acct-amount">{formatMoney(ledger.balance)}</td>
            {canPost ? <td><select aria-label={`Group for ${ledger.name}`} value={ledger.account_group || ""}
              onChange={event => void regroup(ledger, event.target.value)}>
              {ACCOUNT_GROUPS[type].map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select></td> : null}
          </tr>)}</tbody></table></div>
        </div>)}
        {!(byType[type] || []).length ? <p className="ops-copy-note">No ledgers yet.</p> : null}
      </div>)}
    </section>
    {canPost ? <section className="ops-card">
      <div className="ops-card-head"><h2>Add a ledger</h2></div>
      <form className="acct-inline-form" onSubmit={event => void create(event)}>
        <label>Code<input required maxLength={40} pattern="[A-Za-z0-9](?:[A-Za-z0-9._]|/|-)*" value={form.code}
          onChange={event => setForm({ ...form, code: event.target.value })} placeholder="e.g. HDFC-CA" /></label>
        <label>Name<input required maxLength={160} value={form.name}
          onChange={event => setForm({ ...form, name: event.target.value })} placeholder="e.g. HDFC current account" /></label>
        <label>Type<select value={form.account_type} onChange={event =>
          setForm({ ...form, account_type: event.target.value as LedgerAccount["account_type"], account_group: "" })}>
          {(Object.keys(ACCOUNT_TYPE_LABELS) as LedgerAccount["account_type"][]).map(type =>
            <option key={type} value={type}>{ACCOUNT_TYPE_LABELS[type]}</option>)}
        </select></label>
        <label>Group<select value={form.account_group} onChange={event => setForm({ ...form, account_group: event.target.value })}>
          <option value="">Choose automatically from the name</option>
          {ACCOUNT_GROUPS[form.account_type].map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        <button className="btn">Create ledger</button>
      </form>
    </section> : null}
  </AccountingShell>;
}

// ---------------------------------------------------------------- ledgers
const ledgersHelp: HelpContent = {
  what: "Every place money or value sits: each store's cash drawer and bank/UPI account, each lender and borrower, each customer and supplier, and every other ledger.",
  when: "To answer ‘how much is in…’, ‘how much does … owe’, or to check the entries behind a balance.",
  steps: [
    "Pick a tab: Stores & banks, Loans, Customers, Suppliers or All ledgers.",
    "Click ‘Statement’ on any row to see each entry with the running balance for the chosen dates.",
    "Customers and suppliers are tracked bill-by-bill; their total matches the Sundry Debtors / Sundry Creditors ledger.",
  ],
  tip: "If a store cash ledger differs from the counted cash, post the difference at store close with an explanation.",
};

type Statement = { account: Row; opening_balance: string; closing_balance: string; items: Row[];
  period_debit_total: string; period_credit_total: string; has_more: boolean; next_cursor: string | null };

function LedgerStatement({ ledgerId, onClose }: { ledgerId: string; onClose: () => void }) {
  const today = isoDate(new Date());
  const [start, setStart] = useState(financialYearStart(today));
  const [end, setEnd] = useState(today);
  const [statement, setStatement] = useState<Statement | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(async (cursor?: string | null) => {
    setError("");
    try {
      const page = await ledgerRequest<Statement>(`/reports/account-ledger/${ledgerId}?start=${start}&end=${end}&scope=all_posted&limit=200${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
      setStatement(previous => cursor && previous ? { ...page, items: [...previous.items, ...page.items] } : page);
    } catch (failure) { setError(errorText(failure, "Could not load the statement.")); }
  }, [ledgerId, start, end]);
  useEffect(() => { void load(); }, [load]);
  const kind = String(statement?.account.account_type || "asset");
  const natural = (value: unknown) => ["asset", "expense"].includes(kind) ? Number(value) : -Number(value);
  return <section className="ops-card" aria-label="Ledger statement">
    <div className="ops-card-head"><h2>Statement · {String(statement?.account.code || "")} {String(statement?.account.name || "")}</h2>
      <button className="btn btn-secondary" type="button" onClick={onClose}>Close</button></div>
    <div className="acct-inline-form">
      <label>From<input type="date" value={start} onChange={event => setStart(event.target.value)} /></label>
      <label>To<input type="date" value={end} max={today} onChange={event => setEnd(event.target.value)} /></label>
    </div>
    {error ? <p className="ops-error" role="alert">{error}</p> : null}
    {statement ? <>
      <p>Opening {formatMoney(natural(statement.opening_balance))} · debits {formatMoney(statement.period_debit_total)} ·
        credits {formatMoney(statement.period_credit_total)} · closing <strong>{formatMoney(natural(statement.closing_balance))}</strong></p>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
        <th>Date</th><th>Particulars</th><th>Source</th><th className="acct-amount">Debit</th><th className="acct-amount">Credit</th>
        <th className="acct-amount">Balance</th></tr></thead>
        <tbody>{statement.items.map(item => <tr key={`${item.voucher_id}-${item.line_no}`}>
          <td>{String(item.voucher_date)}</td><td>{String(item.description)}</td><td>{sourceLabel(String(item.source_type))}</td>
          <td className="acct-amount">{Number(item.debit) ? formatMoney(item.debit as string) : ""}</td>
          <td className="acct-amount">{Number(item.credit) ? formatMoney(item.credit as string) : ""}</td>
          <td className="acct-amount">{formatMoney(natural(item.running_balance))}</td></tr>)}</tbody></table></div>
      {!statement.items.length ? <p className="ops-copy-note">No entries in this period.</p> : null}
      {statement.has_more ? <button className="btn btn-secondary" type="button" onClick={() => void load(statement.next_cursor)}>Load more</button> : null}
    </> : <p>Loading…</p>}
  </section>;
}

const SOURCE_LABELS: Record<string, string> = {
  manual: "Journal", product_sale: "Sale", product_purchase: "Purchase", product_sale_return: "Sales return", product_purchase_return: "Purchase return",
  account_transaction: "Cash / bank", borrowing: "Loan", store_daily_close: "Store close", stock_writeoff: "Stock write-off",
  opening_balance: "Opening balance", test_opening_balance: "Opening balance", receivable_payment: "Collection",
};
function sourceLabel(source: string) { return SOURCE_LABELS[source] || source.replace(/_/g, " "); }

export function LedgersPage() {
  const today = isoDate(new Date());
  const params = new URLSearchParams(typeof window === "undefined" ? "" : window.location.search);
  const [tab, setTab] = useState(params.get("tab") || "stores");
  const [selected, setSelected] = useState<string | null>(params.get("ledger"));
  const { directory, error } = useDirectory(today);
  const open = (ledger: LedgerRef | null) => ledger ? <button className="ops-link-btn" type="button"
    onClick={() => setSelected(ledger.id)}>Statement</button> : <span className="ops-copy-note">No ledger linked</span>;
  const tabs: Array<[string, string]> = [["stores", "Stores & banks"], ["loans", "Loans"], ["customers", "Customers"],
    ["suppliers", "Suppliers"], ["all", "All ledgers"]];
  const stores = useMemo(() => {
    const result: Record<string, LedgerDirectory["cash_bank"]> = {};
    for (const row of directory?.cash_bank || []) (result[row.store_name] ||= []).push(row);
    return result;
  }, [directory]);
  return <AccountingShell title="Ledgers" help={ledgersHelp}
    intro="Balances for every store, bank, cash drawer, loan, customer and supplier — and the entries behind them.">
    {error ? <p className="ops-error" role="alert">{error}</p> : null}
    <div className="acct-tabs" role="tablist">{tabs.map(([key, label]) => <button key={key} type="button" role="tab"
      aria-selected={tab === key} className={tab === key ? "acct-tab acct-tab-active" : "acct-tab"}
      onClick={() => setTab(key)}>{label}</button>)}</div>
    {selected ? <LedgerStatement ledgerId={selected} onClose={() => setSelected(null)} /> : null}
    {directory && tab === "stores" ? <section className="ops-card">
      <div className="ops-card-head"><h2>Store cash drawers and bank accounts</h2></div>
      {Object.entries(stores).map(([store, rows]) => <div key={store}>
        <h3 className="acct-group-title">{store}</h3>
        <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Account</th><th>Kind</th><th>Ledger</th>
          <th className="acct-amount">Balance</th><th /></tr></thead>
          <tbody>{rows.map(row => <tr key={row.id}><td>{row.name}{row.active ? "" : " (inactive)"}</td>          <td>{accountKindLabel(row)}</td>
                      <td>{row.ledger ? `${groupLabel(row.ledger.account_group)}${row.ledger_shared ? " (shared)" : ""}` : "—"}</td>
            <td className="acct-amount">{row.ledger ? formatMoney(row.ledger.balance) : "—"}</td><td>{open(row.ledger)}</td></tr>)}</tbody></table></div>
      </div>)}
      {!directory.cash_bank.length ? <p>No cash or bank accounts yet. Add them in <Link to="/portal/accounts">Cash &amp; bank</Link>.</p> : null}
    </section> : null}
    {directory && tab === "loans" ? <section className="ops-card">
      <div className="ops-card-head"><h2>Loans taken and given</h2></div>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Party</th>
        <th className="acct-amount">We owe them</th><th>Loan ledger</th><th className="acct-amount">They owe us</th><th>Advance ledger</th></tr></thead>
        <tbody>{directory.loans.map(row => <tr key={row.party_id}><td>{row.name}</td>
          <td className="acct-amount">{formatMoney(row.owed_by_us)}</td>
          <td>{row.liability_ledger ? <>{formatMoney(row.liability_ledger.balance)} {open(row.liability_ledger)}</> : "—"}</td>
          <td className="acct-amount">{formatMoney(row.owed_to_us)}</td>
          <td>{row.asset_ledger ? <>{formatMoney(row.asset_ledger.balance)} {open(row.asset_ledger)}</> : "—"}</td></tr>)}</tbody></table></div>
      {!directory.loans.length ? <p>No loans recorded. Use <Link to="/portal/settlements">Borrowing &amp; Lending</Link>.</p> : null}
    </section> : null}
    {directory && (tab === "customers" || tab === "suppliers") ? (() => {
      const data = tab === "customers" ? directory.customers : directory.suppliers;
      return <section className="ops-card">
        <div className="ops-card-head"><h2>{tab === "customers" ? "Customers who owe us" : "Suppliers we owe"}</h2></div>
        <p>Control ledger: {data.control_ledger ? <>{data.control_ledger.code} · {data.control_ledger.name} — {formatMoney(data.control_ledger.balance)} {open(data.control_ledger)}</>
          : "not chosen yet (Setup & checks)"}</p>
        <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>{tab === "customers" ? "Customer" : "Supplier"}</th>
          <th>Open bills</th><th className="acct-amount">Outstanding</th></tr></thead>
          <tbody>{data.parties.map(row => <tr key={row.party_id}><td>{row.name}</td><td>{row.open_bills}</td>
            <td className="acct-amount">{formatMoney(row.outstanding)}</td></tr>)}</tbody></table></div>
        {!data.parties.length ? <p>Nothing outstanding.</p> : null}
        <p className="ops-copy-note">Collect from customers in <Link to="/portal/receivables">Receivables &amp; Collections</Link>; pay suppliers in <Link to="/portal/purchases">Purchases</Link>.</p>
      </section>;
    })() : null}
    {directory && tab === "all" ? <section className="ops-card">
      <div className="ops-card-head"><h2>All ledgers by group</h2></div>
      {directory.groups.map(group => <div key={group.account_group}>
        <h3 className="acct-group-title">{groupLabel(group.account_group)} · {formatMoney(group.balance)}</h3>
        <div className="ops-table-wrap"><table className="ops-table"><tbody>{group.ledgers.map(ledger => <tr key={ledger.id}>
          <td>{ledger.code}</td><td>{ledger.name}</td><td className="acct-amount">{formatMoney(ledger.balance)}</td><td>{open(ledger)}</td>
        </tr>)}</tbody></table></div>
      </div>)}
    </section> : null}
  </AccountingShell>;
}

// ---------------------------------------------------------------- sales returns
const returnsHelp: HelpContent = {
  what: "Take goods back from a customer and refund them. Tenali issues a credit note: stock returns to the store at its original cost, sales and GST reduce, and the refund leaves the cash or bank account you choose.",
  when: "When a customer brings back items from a bill that is fully paid.",
  steps: [
    "Search the bill by number or customer name and click ‘Return items’.",
    "Enter how many of each item are coming back (up to the quantity still returnable).",
    "Choose the cash drawer or bank/UPI account the refund is paid from, and write the reason.",
    "Type RETURN GOODS AND REFUND and post. Retrying with the same screen never refunds twice.",
  ],
  tip: "Bills that still have money due must be collected first, or reduce the due amount in Receivables. A store day that is already closed must be reopened before refunding from it.",
};

type Returnable = { id: string; invoice_number: string; invoice_date: string; customer_name: string; store_name: string | null;
  total: string; fully_collected: boolean; lines: Array<{ line: number; name: string; quantity: string; returned: string; returnable: string }> };

const simpleReturnsHelp: HelpContent = {
  what: "Take goods back from a customer and give their money back. The items go back into the shop's stock and the refund is recorded as money paid out of the cash drawer or bank account you choose.",
  when: "When a customer brings back items from a bill they have fully paid.",
  steps: [
    "Search the bill by number or customer name and click ‘Return items’.",
    "Enter how many of each item are coming back (up to the quantity still returnable).",
    "Choose the cash drawer or bank/UPI account the refund is paid from, and write the reason.",
    "Press ‘Return items and refund’. Pressing it again never refunds twice.",
  ],
  tip: "If the customer has not paid yet and is returning everything, cancel the sale in Sales instead. The refund appears in Expenses → spending summary as a sales refund, and the items show again in Product Inventory.",
};

function newRequestKey() {
  return typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`;
}

export function SalesReturnsPage() {
  const { ledgerScreens, loaded } = useBooksMode();
  const [statusFailed, setStatusFailed] = useState(false);
  useEffect(() => { if (!loaded) api.booksStatus().catch(() => setStatusFailed(true)); }, [loaded]);
  if (!loaded && !statusFailed) return <AccountingShell title="Sales returns & refunds" help={simpleReturnsHelp}
    intro="Loading..."><p role="status">Loading...</p></AccountingShell>;
  return ledgerScreens ? <BooksSalesReturns /> : <SimpleSalesReturns />;
}

function SimpleSalesReturns() {
  const { user } = useAuth();
  const canPost = user?.role === "owner" || user?.role === "admin" || user?.role === "accountant" || user?.role === "staff";
  const [search, setSearch] = useState("");
  const [sales, setSales] = useState<SimpleReturnableSale[]>([]);
  const [returns, setReturns] = useState<SimpleSaleReturn[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [chosen, setChosen] = useState<SimpleReturnableSale | null>(null);
  const [quantities, setQuantities] = useState<Record<number, string>>({});
  const [refund, setRefund] = useState("");
  const [reason, setReason] = useState("");
  const [requestKey, setRequestKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const load = useCallback(async (term = "") => {
    try {
      const [found, done] = await Promise.all([api.simpleReturnableSales(term), api.simpleSaleReturns()]);
      setSales(found); setReturns(done.items);
    } catch (failure) { setError(errorText(failure, "Could not load sales.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    api.accounts({ active_only: true }).then(result => setAccounts(result.items.filter(account =>
      !account.party_id && ["cash", "bank", "upi"].includes(account.account_type)))).catch(() => setAccounts([]));
  }, []);
  const refundValue = chosen ? chosen.lines.reduce((sum, line) => {
    const quantity = Number(quantities[line.line] || 0);
    return sum + (Number(line.quantity) ? Number(line.total) * quantity / Number(line.quantity) : 0);
  }, 0) : 0;
  function choose(sale: SimpleReturnableSale) {
    setChosen(sale); setQuantities({}); setMessage(""); setError(""); setRequestKey(newRequestKey());
  }
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!chosen) return;
    const lines = Object.entries(quantities).filter(([, value]) => Number(value) > 0)
      .map(([line, quantity]) => ({ line: Number(line), quantity }));
    if (!lines.length) { setError("Enter a quantity for at least one item."); return; }
    setBusy(true); setError(""); setMessage("");
    try {
      const result = await api.createSimpleSaleReturn({ request_key: requestKey, invoice_id: chosen.id, lines,
        refund_account_id: refund, reason });
      setMessage(`${result.replayed ? "Already saved" : "Return saved"}: refund of ${formatMoney(result.total)} paid out and the items are back in stock.`);
      setChosen(null); setReason(""); setQuantities({});
      await load(search);
    } catch (failure) { setError(errorText(failure, "The return could not be saved. Retry — it will not refund twice.")); }
    finally { setBusy(false); }
  }
  return <AccountingShell title="Sales returns & refunds" help={simpleReturnsHelp}
    intro="Take goods back from a paid sale: the items go back into stock and the customer's money is paid back from cash or bank.">
    {error ? <p className="ops-error" role="alert">{error}</p> : null}
    {message ? <p className="gl-success" role="status">{message}</p> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Find the bill</h2></div>
      <form className="acct-inline-form" onSubmit={event => { event.preventDefault(); void load(search); }}>
        <label>Bill number or customer<input value={search} maxLength={80} onChange={event => setSearch(event.target.value)} /></label>
        <button className="btn btn-secondary">Search</button>
      </form>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Bill</th><th>Date</th><th>Customer</th><th>Store</th>
        <th className="acct-amount">Total</th><th>Status</th><th /></tr></thead>
        <tbody>{sales.map(sale => {
          const left = sale.lines.reduce((sum, line) => sum + Number(line.returnable), 0);
          return <tr key={sale.id}><td>{sale.invoice_number}</td><td>{sale.invoice_date}</td><td>{sale.customer_name}</td>
            <td>{sale.store_name || "—"}</td><td className="acct-amount">{formatMoney(sale.total)}</td>
            <td>{!sale.fully_collected ? "Collect payment first" : left > 0 ? `${left} item(s) returnable` : "Fully returned"}</td>
            <td>{canPost && sale.fully_collected && left > 0 ? <button className="ops-link-btn" type="button" onClick={() => choose(sale)}>Return items</button> : null}</td></tr>;
        })}</tbody></table></div>
      {!sales.length ? <p className="ops-copy-note">No sales of stock items found. Only bills with products from your inventory can be returned here.</p> : null}
    </section>
    {chosen ? <section className="ops-card">
      <div className="ops-card-head"><h2>Return from {chosen.invoice_number}</h2></div>
      <form className="gl-form" onSubmit={event => void submit(event)}>
        {chosen.lines.map(line => <label key={line.line}>{line.name} — sold {Number(line.quantity)}, already returned {Number(line.returned)}
          <input type="number" min="0" max={line.returnable} step="any" disabled={Number(line.returnable) <= 0}
            value={quantities[line.line] || ""} onChange={event => setQuantities({ ...quantities, [line.line]: event.target.value })} /></label>)}
        <label>Refund paid from<select required value={refund} onChange={event => setRefund(event.target.value)}>
          <option value="">Choose cash drawer or bank account</option>
          {accounts.map(account => <option key={account.id} value={account.id}>{account.nickname}{account.store_name ? ` · ${account.store_name}` : ""}</option>)}
        </select></label>
        {!accounts.length ? <p className="ops-copy-note">Add a cash or bank account in Accounting → Cash &amp; bank first.</p> : null}
        <label>Reason<input required minLength={3} maxLength={500} value={reason} onChange={event => setReason(event.target.value)}
          placeholder="e.g. damaged, wrong size" /></label>
        <p className="ops-copy-note">Refund to pay back: <strong>{formatMoney(refundValue)}</strong> (the billed price of the items, GST included).</p>
        <div className="gl-form-actions">
          <button type="button" className="btn btn-secondary" onClick={() => setChosen(null)}>Cancel</button>
          <button className="btn" disabled={busy || !refund || refundValue <= 0}>Return items and refund</button>
        </div>
      </form>
    </section> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Recent returns</h2></div>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Date</th><th>Bill</th><th>Customer</th>
        <th className="acct-amount">Refund</th><th>Paid from</th><th>Reason</th></tr></thead>
        <tbody>{returns.map(row => <tr key={row.id}><td>{row.return_date}</td><td>{row.invoice_number}</td>
          <td>{row.customer_name}</td><td className="acct-amount">{formatMoney(row.total)}</td>
          <td>{row.refund_account_name || "—"}</td><td>{row.reason}</td></tr>)}</tbody></table></div>
      {!returns.length ? <p className="ops-copy-note">No returns yet.</p> : null}
    </section>
  </AccountingShell>;
}

function BooksSalesReturns() {
  const canPost = useCanPost();
  const today = isoDate(new Date());
  const { directory } = useDirectory(today);
  const [search, setSearch] = useState("");
  const [sales, setSales] = useState<Returnable[]>([]);
  const [returns, setReturns] = useState<Row[]>([]);
  const [chosen, setChosen] = useState<Returnable | null>(null);
  const [quantities, setQuantities] = useState<Record<number, string>>({});
  const [refund, setRefund] = useState("");
  const [reason, setReason] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [requestKey, setRequestKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const load = useCallback(async (term = "") => {
    try {
      const [found, done] = await Promise.all([
        ledgerRequest<Returnable[]>(`/product-sales/returnable${term ? `?search=${encodeURIComponent(term)}` : ""}`),
        ledgerRequest<Row[]>("/product-sale-returns"),
      ]);
      setSales(found); setReturns(done);
    } catch (failure) { setError(errorText(failure, "Could not load sales.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const refundAccounts = (directory?.cash_bank || []).filter(row => row.active && row.ledger);
  function choose(sale: Returnable) {
    setChosen(sale); setQuantities({}); setConfirmation(""); setMessage(""); setError("");
    setRequestKey(typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);
  }
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!chosen) return;
    const lines = Object.entries(quantities).filter(([, value]) => Number(value) > 0)
      .map(([line, quantity]) => ({ line: Number(line), quantity }));
    if (!lines.length) { setError("Enter a quantity for at least one item."); return; }
    setBusy(true); setError(""); setMessage("");
    try {
      const result = await ledgerRequest<Row>("/product-sale-returns", { method: "POST", body: JSON.stringify({
        request_key: requestKey, invoice_id: chosen.id, lines, refund_account_id: refund, reason, confirmation }) });
      setMessage(`${result.replayed ? "Already posted" : "Return posted"}: refund ${formatMoney(result.total as string)}; stock restored at cost ${formatMoney(result.cost_of_goods as string)}.`);
      setChosen(null); setReason(""); setConfirmation("");
      await load(search);
    } catch (failure) { setError(errorText(failure, "The return could not be posted. Retry — it will not refund twice.")); }
    finally { setBusy(false); }
  }
  return <AccountingShell title="Sales returns & refunds" help={returnsHelp}
    intro="Credit notes for goods returned by customers, with the refund paid from a store cash drawer or bank account.">
    {error ? <p className="ops-error" role="alert">{error}</p> : null}
    {message ? <p className="gl-success" role="status">{message}</p> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Find the bill</h2></div>
      <form className="acct-inline-form" onSubmit={event => { event.preventDefault(); void load(search); }}>
        <label>Bill number or customer<input value={search} maxLength={80} onChange={event => setSearch(event.target.value)} /></label>
        <button className="btn btn-secondary">Search</button>
      </form>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Bill</th><th>Date</th><th>Customer</th><th>Store</th>
        <th className="acct-amount">Total</th><th>Status</th><th /></tr></thead>
        <tbody>{sales.map(sale => {
          const left = sale.lines.reduce((sum, line) => sum + Number(line.returnable), 0);
          return <tr key={sale.id}><td>{sale.invoice_number}</td><td>{sale.invoice_date}</td><td>{sale.customer_name}</td>
            <td>{sale.store_name || "—"}</td><td className="acct-amount">{formatMoney(sale.total)}</td>
            <td>{!sale.fully_collected ? "Collect payment first" : left > 0 ? `${left} item(s) returnable` : "Fully returned"}</td>
            <td>{canPost && sale.fully_collected && left > 0 ? <button className="ops-link-btn" type="button" onClick={() => choose(sale)}>Return items</button> : null}</td></tr>;
        })}</tbody></table></div>
      {!sales.length ? <p className="ops-copy-note">No ledger-posted goods sales found.</p> : null}
    </section>
    {chosen ? <section className="ops-card">
      <div className="ops-card-head"><h2>Return from {chosen.invoice_number}</h2></div>
      <form className="gl-form" onSubmit={event => void submit(event)}>
        {chosen.lines.map(line => <label key={line.line}>{line.name} — sold {Number(line.quantity)}, already returned {Number(line.returned)}
          <input type="number" min="0" max={line.returnable} step="any" disabled={Number(line.returnable) <= 0}
            value={quantities[line.line] || ""} onChange={event => setQuantities({ ...quantities, [line.line]: event.target.value })} /></label>)}
        <label>Refund paid from<select required value={refund} onChange={event => setRefund(event.target.value)}>
          <option value="">Choose cash drawer or bank account</option>
          {refundAccounts.map(row => <option key={row.id} value={row.id}>{row.store_name} · {row.name} ({row.kind})</option>)}
        </select></label>
        <label>Reason<input required minLength={3} maxLength={500} value={reason} onChange={event => setReason(event.target.value)}
          placeholder="e.g. damaged, wrong size" /></label>
        <label>Type RETURN GOODS AND REFUND to confirm<input required value={confirmation} onChange={event => setConfirmation(event.target.value)} /></label>
        <div className="gl-form-actions">
          <button type="button" className="btn btn-secondary" onClick={() => setChosen(null)}>Cancel</button>
          <button className="btn" disabled={busy || confirmation !== "RETURN GOODS AND REFUND" || !refund}>Post return and refund</button>
        </div>
      </form>
    </section> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Recent returns</h2></div>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Date</th><th>Bill</th><th>Customer</th>
        <th className="acct-amount">Refund</th><th className="acct-amount">Stock at cost</th><th>Paid from</th><th>Reason</th></tr></thead>
        <tbody>{returns.map(row => <tr key={String(row.id)}><td>{String(row.return_date)}</td><td>{String(row.invoice_number)}</td>
          <td>{String(row.customer_name)}</td><td className="acct-amount">{formatMoney(row.total as string)}</td>
          <td className="acct-amount">{formatMoney(row.cost_of_goods as string)}</td><td>{String(row.refund_account_name || "—")}</td>
          <td>{String(row.reason)}</td></tr>)}</tbody></table></div>
      {!returns.length ? <p className="ops-copy-note">No returns yet.</p> : null}
    </section>
  </AccountingShell>;
}

// ---------------------------------------------------------------- purchase returns
const purchaseReturnsHelp: HelpContent = {
  what: "Send goods back to a supplier and record the money they refund. Tenali issues a debit note: the stock leaves the store at its cost, the GST you claimed on it is reversed, and the refund arrives in the cash or bank account you choose.",
  when: "When you return damaged, wrong or extra items from a purchase bill that you have fully paid.",
  steps: [
    "Search the bill by number or supplier name and click ‘Return items’.",
    "Enter how many of each item are going back (up to the quantity still returnable).",
    "Choose the cash drawer or bank account the supplier's refund comes into, and write the reason.",
    "Type RETURN GOODS TO SUPPLIER and post. Retrying with the same screen never records the refund twice.",
  ],
  tip: "Pay the bill in full first in Purchases. If the supplier will adjust a bill you have not paid yet, reduce what you pay them instead. If you bought the item at a different price from its current average cost, the small difference goes to Cost of goods sold.",
};

type ReturnablePurchase = { id: string; bill_number: string; purchase_date: string; supplier_name: string; store_name: string | null;
  total: string; fully_paid: boolean; lines: Array<{ line: number; name: string; quantity: string; returned: string; returnable: string }> };

export function PurchaseReturnsPage() {
  const canPost = useCanPost();
  const today = isoDate(new Date());
  const { directory } = useDirectory(today);
  const [search, setSearch] = useState("");
  const [bills, setBills] = useState<ReturnablePurchase[]>([]);
  const [returns, setReturns] = useState<Row[]>([]);
  const [chosen, setChosen] = useState<ReturnablePurchase | null>(null);
  const [quantities, setQuantities] = useState<Record<number, string>>({});
  const [refund, setRefund] = useState("");
  const [reason, setReason] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [requestKey, setRequestKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const load = useCallback(async (term = "") => {
    try {
      const [found, done] = await Promise.all([
        ledgerRequest<ReturnablePurchase[]>(`/product-purchase-returns/returnable${term ? `?search=${encodeURIComponent(term)}` : ""}`),
        ledgerRequest<Row[]>("/product-purchase-returns"),
      ]);
      setBills(found); setReturns(done);
    } catch (failure) { setError(errorText(failure, "Could not load purchase bills.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const refundAccounts = (directory?.cash_bank || []).filter(row => row.active && row.ledger);
  function choose(bill: ReturnablePurchase) {
    setChosen(bill); setQuantities({}); setConfirmation(""); setMessage(""); setError("");
    setRequestKey(typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);
  }
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!chosen) return;
    const lines = Object.entries(quantities).filter(([, value]) => Number(value) > 0)
      .map(([line, quantity]) => ({ line: Number(line), quantity }));
    if (!lines.length) { setError("Enter a quantity for at least one item."); return; }
    setBusy(true); setError(""); setMessage("");
    try {
      const result = await ledgerRequest<Row>("/product-purchase-returns", { method: "POST", body: JSON.stringify({
        request_key: requestKey, purchase_id: chosen.id, lines, refund_account_id: refund, reason, confirmation }) });
      setMessage(`${result.replayed ? "Already posted" : "Return posted"}: supplier refund ${formatMoney(result.total as string)}; stock removed at cost ${formatMoney(result.stock_value as string)}.`);
      setChosen(null); setReason(""); setConfirmation("");
      await load(search);
    } catch (failure) { setError(errorText(failure, "The return could not be posted. Retry — it will not record the refund twice.")); }
    finally { setBusy(false); }
  }
  return <AccountingShell title="Purchase returns to suppliers" help={purchaseReturnsHelp}
    intro="Debit notes for goods sent back to a supplier, with their refund received into a store cash drawer or bank account.">
    {error ? <p className="ops-error" role="alert">{error}</p> : null}
    {message ? <p className="gl-success" role="status">{message}</p> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Find the purchase bill</h2></div>
      <form className="acct-inline-form" onSubmit={event => { event.preventDefault(); void load(search); }}>
        <label>Bill number or supplier<input value={search} maxLength={80} onChange={event => setSearch(event.target.value)} /></label>
        <button className="btn btn-secondary">Search</button>
      </form>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Bill</th><th>Date</th><th>Supplier</th><th>Store</th>
        <th className="acct-amount">Total</th><th>Status</th><th /></tr></thead>
        <tbody>{bills.map(bill => {
          const left = bill.lines.reduce((sum, line) => sum + Number(line.returnable), 0);
          return <tr key={bill.id}><td>{bill.bill_number}</td><td>{bill.purchase_date}</td><td>{bill.supplier_name}</td>
            <td>{bill.store_name || "—"}</td><td className="acct-amount">{formatMoney(bill.total)}</td>
            <td>{!bill.fully_paid ? "Pay the bill first" : left > 0 ? `${left} item(s) returnable` : "Fully returned"}</td>
            <td>{canPost && bill.fully_paid && left > 0 ? <button className="ops-link-btn" type="button" onClick={() => choose(bill)}>Return items</button> : null}</td></tr>;
        })}</tbody></table></div>
      {!bills.length ? <p className="ops-copy-note">No ledger-posted goods purchases found.</p> : null}
    </section>
    {chosen ? <section className="ops-card">
      <div className="ops-card-head"><h2>Return from {chosen.bill_number}</h2></div>
      <form className="gl-form" onSubmit={event => void submit(event)}>
        {chosen.lines.map(line => <label key={line.line}>{line.name} — bought {Number(line.quantity)}, already returned {Number(line.returned)}
          <input type="number" min="0" max={line.returnable} step="any" disabled={Number(line.returnable) <= 0}
            value={quantities[line.line] || ""} onChange={event => setQuantities({ ...quantities, [line.line]: event.target.value })} /></label>)}
        <label>Supplier refund received into<select required value={refund} onChange={event => setRefund(event.target.value)}>
          <option value="">Choose cash drawer or bank account</option>
          {refundAccounts.map(row => <option key={row.id} value={row.id}>{row.store_name} · {row.name} ({row.kind})</option>)}
        </select></label>
        <label>Reason<input required minLength={3} maxLength={500} value={reason} onChange={event => setReason(event.target.value)}
          placeholder="e.g. damaged on arrival, wrong item" /></label>
        <label>Type RETURN GOODS TO SUPPLIER to confirm<input required value={confirmation} onChange={event => setConfirmation(event.target.value)} /></label>
        <div className="gl-form-actions">
          <button type="button" className="btn btn-secondary" onClick={() => setChosen(null)}>Cancel</button>
          <button className="btn" disabled={busy || confirmation !== "RETURN GOODS TO SUPPLIER" || !refund}>Post return and refund</button>
        </div>
      </form>
    </section> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Recent purchase returns</h2></div>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Date</th><th>Bill</th><th>Supplier</th>
        <th className="acct-amount">Refund</th><th className="acct-amount">Stock at cost</th><th>Received into</th><th>Reason</th></tr></thead>
        <tbody>{returns.map(row => <tr key={String(row.id)}><td>{String(row.return_date)}</td><td>{String(row.bill_number)}</td>
          <td>{String(row.supplier_name)}</td><td className="acct-amount">{formatMoney(row.total as string)}</td>
          <td className="acct-amount">{formatMoney(row.stock_value as string)}</td><td>{String(row.refund_account_name || "—")}</td>
          <td>{String(row.reason)}</td></tr>)}</tbody></table></div>
      {!returns.length ? <p className="ops-copy-note">No purchase returns yet.</p> : null}
    </section>
  </AccountingShell>;
}

// ---------------------------------------------------------------- stock write-offs
const writeoffsHelp: HelpContent = {
  what: "Remove stock that is damaged, expired, lost or stolen. Tenali takes the items out of the store at their cost and records that cost as a loss, so the stock value in your books matches what is really on the shelf.",
  when: "After a stock count shows items missing, or when goods are broken or expired and cannot be sold or returned.",
  steps: [
    "Search the item and click ‘Write off’ on the store that holds it.",
    "Enter how many are lost and the reason.",
    "Choose the expense ledger for the loss (Cost of goods sold is fine if you have no separate loss ledger).",
    "Type WRITE OFF STOCK and post. Retrying with the same screen never writes off twice.",
  ],
  tip: "If the supplier will take the goods back, use Purchase returns instead. A write-off cannot be undone; to add stock back, record a purchase bill.",
};

type ValuedStock = { store_id: string; store_name: string; product_id: string; product_name: string; variant_id: string | null;
  variant_name: string | null; quantity: string; value: string };

export function StockWriteoffsPage() {
  const canPost = useCanPost();
  const today = isoDate(new Date());
  const { directory } = useDirectory(today);
  const [search, setSearch] = useState("");
  const [stock, setStock] = useState<ValuedStock[]>([]);
  const [writeoffs, setWriteoffs] = useState<Row[]>([]);
  const [chosen, setChosen] = useState<ValuedStock | null>(null);
  const [quantity, setQuantity] = useState("");
  const [loss, setLoss] = useState("");
  const [reason, setReason] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [requestKey, setRequestKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const load = useCallback(async (term = "") => {
    try {
      const [found, done] = await Promise.all([
        ledgerRequest<ValuedStock[]>(`/stock-writeoffs/stock${term ? `?search=${encodeURIComponent(term)}` : ""}`),
        ledgerRequest<{ items: Row[] }>("/stock-writeoffs"),
      ]);
      setStock(found); setWriteoffs(done.items);
    } catch (failure) { setError(errorText(failure, "Could not load stock.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const lossLedgers = useMemo(() => (directory?.groups || []).filter(group => group.account_type === "expense")
    .flatMap(group => group.ledgers).filter(ledger => ledger.active), [directory]);
  const suggestedLoss = useMemo(() => (lossLedgers.find(ledger => /loss|damage|write|shrink/i.test(ledger.name))
    || lossLedgers.find(ledger => ledger.code === "COGS" || /cost of goods/i.test(ledger.name)))?.id || "", [lossLedgers]);
  function choose(row: ValuedStock) {
    setChosen(row); setQuantity(""); setConfirmation(""); setMessage(""); setError("");
    setLoss(current => current || suggestedLoss);
    setRequestKey(typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);
  }
  const itemName = (row: { product_name: unknown; variant_name?: unknown }) =>
    row.variant_name ? `${String(row.product_name)} — ${String(row.variant_name)}` : String(row.product_name);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!chosen) return;
    setBusy(true); setError(""); setMessage("");
    try {
      const result = await ledgerRequest<Row>("/stock-writeoffs", { method: "POST", body: JSON.stringify({
        request_key: requestKey, store_id: chosen.store_id, product_id: chosen.product_id, variant_id: chosen.variant_id,
        quantity, loss_account_id: loss, reason, confirmation }) });
      setMessage(`${result.replayed ? "Already posted" : "Write-off posted"}: ${quantity} × ${itemName(chosen)} removed; loss ${formatMoney(result.value as string)}.`);
      setChosen(null); setReason(""); setConfirmation("");
      await load(search);
    } catch (failure) { setError(errorText(failure, "The write-off could not be posted. Retry — it will not write off twice.")); }
    finally { setBusy(false); }
  }
  return <AccountingShell title="Stock write-offs" help={writeoffsHelp}
    intro="Remove damaged, expired, lost or stolen stock from a store and record its cost as a loss.">
    {error ? <p className="ops-error" role="alert">{error}</p> : null}
    {message ? <p className="gl-success" role="status">{message}</p> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Find the item</h2></div>
      <form className="acct-inline-form" onSubmit={event => { event.preventDefault(); void load(search); }}>
        <label>Item name<input value={search} maxLength={80} onChange={event => setSearch(event.target.value)} /></label>
        <button className="btn btn-secondary">Search</button>
      </form>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Item</th><th>Store</th>
        <th className="acct-amount">In stock</th><th className="acct-amount">Value at cost</th><th /></tr></thead>
        <tbody>{stock.map(row => <tr key={`${row.store_id}-${row.product_id}-${row.variant_id || ""}`}>
          <td>{itemName(row)}</td><td>{row.store_name}</td><td className="acct-amount">{Number(row.quantity)}</td>
          <td className="acct-amount">{formatMoney(row.value)}</td>
          <td>{canPost ? <button className="ops-link-btn" type="button" onClick={() => choose(row)}>Write off</button> : null}</td></tr>)}</tbody></table></div>
      {!stock.length ? <p className="ops-copy-note">No valued stock found.</p> : null}
    </section>
    {chosen ? <section className="ops-card">
      <div className="ops-card-head"><h2>Write off {itemName(chosen)} at {chosen.store_name}</h2></div>
      <form className="gl-form" onSubmit={event => void submit(event)}>
        <label>Quantity lost — {Number(chosen.quantity)} in stock<input type="number" required min="0" max={chosen.quantity} step="any"
          value={quantity} onChange={event => setQuantity(event.target.value)} /></label>
        <label>Record the loss in<select required value={loss} onChange={event => setLoss(event.target.value)}>
          <option value="">Choose an expense ledger</option>
          {lossLedgers.map(ledger => <option key={ledger.id} value={ledger.id}>{ledger.name}</option>)}
        </select></label>
        <label>Reason<input required minLength={3} maxLength={500} value={reason} onChange={event => setReason(event.target.value)}
          placeholder="e.g. broken, expired, missing in stock count" /></label>
        <label>Type WRITE OFF STOCK to confirm<input required value={confirmation} onChange={event => setConfirmation(event.target.value)} /></label>
        <div className="gl-form-actions">
          <button type="button" className="btn btn-secondary" onClick={() => setChosen(null)}>Cancel</button>
          <button className="btn" disabled={busy || confirmation !== "WRITE OFF STOCK" || !loss || !(Number(quantity) > 0)}>Post write-off</button>
        </div>
      </form>
    </section> : null}
    <section className="ops-card">
      <div className="ops-card-head"><h2>Recent write-offs</h2></div>
      <div className="ops-table-wrap"><table className="ops-table"><thead><tr><th>Date</th><th>Item</th><th>Store</th>
        <th className="acct-amount">Quantity</th><th className="acct-amount">Loss at cost</th><th>Reason</th></tr></thead>
        <tbody>{writeoffs.map(row => <tr key={String(row.id)}><td>{String(row.created_at).slice(0, 10)}</td>
          <td>{String(row.product_name)}</td><td>{String(row.store_name)}</td><td className="acct-amount">{Number(row.quantity)}</td>
          <td className="acct-amount">{formatMoney(row.value as string)}</td><td>{String(row.notes || "—")}</td></tr>)}</tbody></table></div>
      {!writeoffs.length ? <p className="ops-copy-note">No write-offs yet.</p> : null}
    </section>
  </AccountingShell>;
}

// ---------------------------------------------------------------- statements
const statementsHelp: HelpContent = {
  what: "The balance sheet (what you own and owe on a date), profit & loss (what you earned and spent in a period) and trial balance (every ledger's debit or credit balance).",
  when: "Month end, year end, for the bank or a lender, and when filing taxes with your accountant.",
  steps: [
    "Choose the statement and the dates. The financial year runs April to March.",
    "Items are grouped the Tally way; click a ledger to open its statement.",
    "The balance sheet must balance: assets = liabilities + capital + this year's profit not yet closed.",
    "Use Download for an Excel-ready file, or Print / save as PDF, to give your auditor. For the full year-end set, use Reports → Year-end pack for your auditor.",
  ],
};

function GroupedSection({ title, items, total }: { title: string; items: Row[]; total: unknown }) {
  const groups = useMemo(() => {
    const result: Record<string, Row[]> = {};
    for (const item of items) (result[String(item.account_group || "")] ||= []).push(item);
    return result;
  }, [items]);
  return <div className="acct-statement"><h3>{title}</h3><table className="ops-table"><tbody>
    {Object.entries(groups).map(([group, rows]) => [
      <tr key={group} className="acct-group-row"><td>{groupLabel(group)}</td>
        <td className="acct-amount">{formatMoney(rows.reduce((sum, row) => sum + Number(row.amount), 0))}</td></tr>,
      ...rows.filter(row => Number(row.amount) !== 0).map(row => <tr key={String(row.id)}>
        <td>&nbsp;&nbsp;<Link to={`/portal/accounting/ledgers?ledger=${row.id}`}>{String(row.name)}</Link></td>
        <td className="acct-amount">{formatMoney(row.amount as string)}</td></tr>),
    ])}
    <tr className="acct-subtotal"><td>Total {title.toLowerCase()}</td><td className="acct-amount">{formatMoney(total as string)}</td></tr>
  </tbody></table></div>;
}

export function FinancialStatementsPage() {
  const today = isoDate(new Date());
  const [kind, setKind] = useState<"balance-sheet" | "profit-and-loss" | "trial-balance">("balance-sheet");
  const [start, setStart] = useState(financialYearStart(today));
  const [end, setEnd] = useState(today);
  const [report, setReport] = useState<Row | null>(null);
  const [yearProfit, setYearProfit] = useState<string | undefined>(undefined);
  const [error, setError] = useState("");
  const hasStart = kind !== "balance-sheet";
  useEffect(() => {
    setReport(null); setError(""); setYearProfit(undefined);
    if (hasStart && start > end) { setError("The From date must be on or before the To date."); return; }
    const query = kind === "profit-and-loss" ? `start=${start}&end=${end}`
      : kind === "trial-balance" ? `start=${start}&as_of=${end}` : `as_of=${end}`;
    ledgerRequest<Row>(`/reports/${kind}?${query}&scope=all_posted`).then(setReport)
      .catch(failure => setError(errorText(failure, "Could not load the statement.")));
    if (kind === "balance-sheet") {
      ledgerRequest<Row>(`/reports/profit-and-loss?start=${financialYearStart(end)}&end=${end}&scope=all_posted`)
        .then(profit => setYearProfit(String(profit.net_income ?? "0"))).catch(() => setYearProfit(undefined));
    }
  }, [kind, start, end, hasStart]);
  const rows = (key: string) => (Array.isArray(report?.[key]) ? report?.[key] : []) as Row[];
  const download = () => {
    if (!report) return;
    if (kind === "balance-sheet") downloadCsv(balanceSheetCsv(report, yearProfit), `balance_sheet_${end}.csv`);
    else if (kind === "profit-and-loss") downloadCsv(profitAndLossCsv(report), `profit_and_loss_${start}_${end}.csv`);
    else downloadCsv(periodTrialBalanceCsv(report), `trial_balance_${start}_${end}.csv`);
  };
  const unclosed = Number(report?.unclosed_earnings ?? 0);
  return <AccountingShell title="Balance sheet & profit" help={statementsHelp}
    intro="What you own, what you owe, and your profit or loss — built from every sale, purchase and payment.">
    <section className="ops-card acct-printable">
      <div className="acct-inline-form acct-no-print">
        <label>Statement<select value={kind} onChange={event => setKind(event.target.value as typeof kind)}>
          <option value="balance-sheet">Balance sheet</option><option value="profit-and-loss">Profit &amp; loss</option>
          <option value="trial-balance">Trial balance</option></select></label>
        {hasStart ? <label>From<input type="date" value={start} onChange={event => setStart(event.target.value)} /></label> : null}
        <label>{hasStart ? "To" : "As on"}<input type="date" value={end} max={today} onChange={event => setEnd(event.target.value)} /></label>
        <button className="btn btn-secondary" type="button" disabled={!report} onClick={download}>Download (Excel / CSV)</button>
        <button className="btn btn-secondary" type="button" disabled={!report} onClick={() => window.print()}>Print / save as PDF</button>
      </div>
      <h2 className="acct-print-only">{kind === "balance-sheet" ? `Balance sheet as on ${end}`
        : kind === "profit-and-loss" ? `Profit & loss from ${start} to ${end}` : `Trial balance from ${start} to ${end}`}</h2>
      {error ? <p className="ops-error" role="alert">{error}</p> : null}
      {!report && !error ? <p>Loading…</p> : null}
      {report && kind === "balance-sheet" ? <>
        <div className="acct-statement-grid">
          <GroupedSection title="Liabilities" items={rows("liability")} total={report.liability_total} />
          <GroupedSection title="Assets" items={rows("asset")} total={report.asset_total} />
        </div>
        <GroupedSection title="Capital" items={rows("equity")} total={report.equity_total} />
        {yearProfit !== undefined ? <>
          <p>Profit / (loss) from earlier years, not yet moved to capital: <strong>{formatMoney(unclosed - Number(yearProfit))}</strong></p>
          <p>Profit / (loss) this financial year (from {financialYearStart(end)}): <strong>{formatMoney(yearProfit)}</strong></p>
        </> : <p>Profit / (loss) not yet closed to capital: <strong>{formatMoney(report.unclosed_earnings as string)}</strong></p>}
        <p className={Math.abs(Number(report.asset_total) - Number(report.liabilities_and_equity)) < 0.005 ? "acct-ok" : "acct-warn"}>
          Assets {formatMoney(report.asset_total as string)} · liabilities + capital + profit {formatMoney(report.liabilities_and_equity as string)}</p>
      </> : null}
      {report && kind === "profit-and-loss" ? <>
        <div className="acct-statement-grid">
          <GroupedSection title="Expenses" items={rows("expenses")} total={report.expense_total} />
          <GroupedSection title="Income" items={rows("income")} total={report.income_total} />
        </div>
        <p><strong>{Number(report.net_income) >= 0 ? "Net profit" : "Net loss"}: {formatMoney(Math.abs(Number(report.net_income)))}</strong></p>
      </> : null}
      {report && kind === "trial-balance" ? <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
        <th>Code</th><th>Ledger</th><th>Group</th><th className="acct-amount">Opening</th>
        <th className="acct-amount">Debits</th><th className="acct-amount">Credits</th>
        <th className="acct-amount">Closing debit</th><th className="acct-amount">Closing credit</th></tr></thead>
        <tbody>{rows("items").filter(row => [row.opening, row.debit, row.credit, row.closing].some(value => Number(value)))
          .map(row => <tr key={String(row.id)}>
          <td>{String(row.code)}</td><td>{String(row.name)}</td><td>{groupLabel(row.account_group as string)}</td>
          <td className="acct-amount">{Number(row.opening) ? `${formatMoney(Math.abs(Number(row.opening)))} ${Number(row.opening) > 0 ? "Dr" : "Cr"}` : ""}</td>
          <td className="acct-amount">{Number(row.debit) ? formatMoney(row.debit as string) : ""}</td>
          <td className="acct-amount">{Number(row.credit) ? formatMoney(row.credit as string) : ""}</td>
          <td className="acct-amount">{Number(row.closing_debit) ? formatMoney(row.closing_debit as string) : ""}</td>
          <td className="acct-amount">{Number(row.closing_credit) ? formatMoney(row.closing_credit as string) : ""}</td></tr>)}
          <tr className="acct-subtotal"><td colSpan={3}>Total</td>
            <td className="acct-amount">{formatMoney(report.opening_debit_total as string)} Dr = {formatMoney(report.opening_credit_total as string)} Cr</td>
            <td className="acct-amount">{formatMoney(report.debit_total as string)}</td>
            <td className="acct-amount">{formatMoney(report.credit_total as string)}</td>
            <td className="acct-amount">{formatMoney(report.closing_debit_total as string)}</td>
            <td className="acct-amount">{formatMoney(report.closing_credit_total as string)}</td></tr></tbody></table>
        <p className="ops-copy-note">Opening balances are worked out automatically from everything recorded before the From date.
          Sales and expense ledgers start again from zero on 1 April each year, the way Tally does; earlier years&apos; profit
          is shown as one line.</p></div> : null}
    </section>
  </AccountingShell>;
}
