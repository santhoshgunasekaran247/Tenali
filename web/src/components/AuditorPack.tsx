import { useState } from "react";
import { api } from "../api";
import { financialYearStart, ledgerRequest } from "../features/generalLedger";
import {
  balanceSheetCsv, dayBookCsv, downloadCsv, ledgerStatementsCsv, loadDayBook, periodTrialBalanceCsv, profitAndLossCsv,
  stockValuationCsv,
} from "../features/auditPack";
import "../styles/accounting.css";

type Row = Record<string, unknown>;

function isoToday() {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

function yearOptions(today: string) {
  const latest = Number(financialYearStart(today).slice(0, 4));
  return Array.from({ length: 6 }, (_, index) => latest - index);
}

const label = (year: number) => `April ${year} – March ${year + 1}`;

/** One place to download every statement an auditor asks for at year end. */
export function AuditorPack() {
  const today = isoToday();
  const currentYear = Number(financialYearStart(today).slice(0, 4));
  const [year, setYear] = useState(currentYear - (Number(today.slice(5, 7)) >= 10 ? 0 : 1));
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [done, setDone] = useState<string[]>([]);
  const start = `${year}-04-01`;
  const yearEnd = `${year + 1}-03-31`;
  const end = yearEnd < today ? yearEnd : today;
  const suffix = `FY${year}-${String(year + 1).slice(2)}`;

  const run = async (key: string, title: string, task: () => Promise<void>) => {
    setBusy(key); setError("");
    try {
      await task();
      setDone(previous => previous.includes(title) ? previous : [...previous, title]);
    } catch (failure) {
      setError(`${title}: ${failure instanceof Error ? failure.message : "could not download."}`);
    } finally {
      setBusy("");
    }
  };

  const items: { key: string; title: string; note: string; task: () => Promise<void> }[] = [
    { key: "tb", title: "Trial balance", note: "Every ledger with opening balance, debits, credits and closing balance.",
      task: async () => downloadCsv(periodTrialBalanceCsv(await ledgerRequest<Row>(
        `/reports/trial-balance?start=${start}&as_of=${end}&scope=all_posted`)), `trial_balance_${suffix}.csv`) },
    { key: "pl", title: "Profit & loss", note: "Income and expenses for the year, and the net profit or loss.",
      task: async () => downloadCsv(profitAndLossCsv(await ledgerRequest<Row>(
        `/reports/profit-and-loss?start=${start}&end=${end}&scope=all_posted`)), `profit_and_loss_${suffix}.csv`) },
    { key: "bs", title: "Balance sheet", note: "What the business owns and owes on the last day of the year.",
      task: async () => {
        const [sheet, profit] = await Promise.all([
          ledgerRequest<Row>(`/reports/balance-sheet?as_of=${end}&scope=all_posted`),
          ledgerRequest<Row>(`/reports/profit-and-loss?start=${start}&end=${end}&scope=all_posted`),
        ]);
        downloadCsv(balanceSheetCsv(sheet, profit.net_income), `balance_sheet_${suffix}.csv`);
      } },
    { key: "ledgers", title: "All ledger statements", note: "Each ledger: opening balance, every entry with running balance, closing balance.",
      task: async () => downloadCsv(ledgerStatementsCsv(await ledgerRequest<Row>(
        `/reports/ledger-statements?start=${start}&end=${end}&scope=all_posted`)), `ledger_statements_${suffix}.csv`) },
    { key: "stock", title: "Closing stock list", note: "Every item in stock on the last day: quantity, average cost and value, checked against the stock ledger.",
      task: async () => downloadCsv(stockValuationCsv(await ledgerRequest<Row>(
        `/reports/stock-valuation?as_of=${end}`)), `closing_stock_${suffix}.csv`) },
    { key: "daybook", title: "Day book", note: "Every voucher of the year with both sides of the entry.",
      task: async () => downloadCsv(dayBookCsv(start, end, await loadDayBook(start, end)), `day_book_${suffix}.csv`) },
    { key: "sales", title: "Sales register (GST)", note: "Every sales bill with GST split.",
      task: async () => saveBlob(await api.exportSalesRegisterCsv({ from_date: start, to_date: end }), `sales_register_${suffix}.csv`) },
    { key: "purchases", title: "Purchase register (GST)", note: "Every purchase bill with GST split.",
      task: async () => saveBlob(await api.exportPurchaseRegisterCsv({ from_date: start, to_date: end }), `purchase_register_${suffix}.csv`) },
    { key: "ar", title: "Customers who owe us", note: "Outstanding customer dues on the last day, by age.",
      task: async () => saveBlob(await api.exportArAgingCsv({ as_of: end }), `customers_owing_${suffix}.csv`) },
    { key: "ap", title: "Suppliers we owe", note: "Outstanding supplier dues on the last day, by age.",
      task: async () => saveBlob(await api.exportApAgingCsv({ as_of: end }), `suppliers_owed_${suffix}.csv`) },
  ];

  const downloadAll = async () => {
    for (const item of items) {
      await run(item.key, item.title, item.task);
    }
  };

  return <article className="ops-card auditor-pack">
    <div className="ops-card-head"><h2>Year-end pack for your auditor</h2></div>
    <p className="ops-copy-note">
      Pick the financial year and download what your auditor or tax consultant needs. Opening balances are worked
      out automatically from everything recorded before 1 April; nothing has to be typed again. Files open in Excel.
      {end !== yearEnd ? ` This year is still running, so figures are up to today (${end}).` : ""}
    </p>
    <div className="reports-filter-grid">
      <label>Financial year
        <select value={year} onChange={event => { setYear(Number(event.target.value)); setDone([]); }}>
          {yearOptions(today).map(option => <option key={option} value={option}>{label(option)}</option>)}
        </select>
      </label>
    </div>
    <div className="reports-actions-row">
      <button className="btn" type="button" disabled={Boolean(busy)} onClick={() => void downloadAll()}>
        {busy ? "Downloading…" : "Download all"}
      </button>
    </div>
    <ul className="auditor-pack-list">
      {items.map(item => <li key={item.key}>
        <div><strong>{item.title}</strong>{done.includes(item.title) ? <span className="acct-ok"> ✓ downloaded</span> : null}
          <small>{item.note}</small></div>
        <button className="btn btn-secondary" type="button" disabled={Boolean(busy)}
          onClick={() => void run(item.key, item.title, item.task)}>{busy === item.key ? "Downloading…" : "Download"}</button>
      </li>)}
    </ul>
    {error ? <p role="alert" className="ops-error">{error}</p> : null}
    <p className="ops-copy-note">
      Once the auditor has signed off, lock the year in Cash &amp; Bank → Lock a finished period so the figures cannot change.
    </p>
  </article>;
}

function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
