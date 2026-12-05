import { groupLabel, ledgerRequest } from "./generalLedger";

type Row = Record<string, unknown>;
type Cell = string | number | null | undefined;

const ACCOUNT_TYPE_NAMES: Record<string, string> = {
  asset: "Asset", liability: "Liability", equity: "Capital", income: "Income", expense: "Expense",
};

export function csvCell(value: Cell): string {
  const text = value === null || value === undefined ? "" : String(value);
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function toCsv(rows: Cell[][]): string {
  return "\uFEFF" + rows.map(row => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
}

export function amount(value: unknown): string {
  const number = Number(value ?? 0);
  return Number.isFinite(number) && number !== 0 ? number.toFixed(2) : "";
}

/** Splits a debit-minus-credit balance into "Dr"/"Cr" the way an accountant reads it. */
export function drCr(value: unknown): [string, string] {
  const number = Number(value ?? 0);
  if (!Number.isFinite(number) || Math.abs(number) < 0.005) return ["0.00", ""];
  return [Math.abs(number).toFixed(2), number > 0 ? "Dr" : "Cr"];
}

const rowsOf = (report: Row, key: string) => (Array.isArray(report[key]) ? report[key] : []) as Row[];

export function periodTrialBalanceCsv(report: Row): string {
  const rows: Cell[][] = [
    [`Trial balance from ${report.start} to ${report.end}`],
    ["Code", "Ledger", "Type", "Group", "Opening debit", "Opening credit", "Debits in period",
      "Credits in period", "Closing debit", "Closing credit"],
  ];
  for (const item of rowsOf(report, "items")) {
    if (![item.opening, item.debit, item.credit, item.closing].some(value => Number(value))) continue;
    rows.push([item.code as string, item.name as string, ACCOUNT_TYPE_NAMES[item.account_type as string] || "",
      groupLabel(item.account_group as string), amount(item.opening_debit), amount(item.opening_credit),
      amount(item.debit), amount(item.credit), amount(item.closing_debit), amount(item.closing_credit)]);
  }
  rows.push(["", "Total", "", "", amount(report.opening_debit_total), amount(report.opening_credit_total),
    amount(report.debit_total), amount(report.credit_total), amount(report.closing_debit_total),
    amount(report.closing_credit_total)]);
  return toCsv(rows);
}

export function profitAndLossCsv(report: Row): string {
  const rows: Cell[][] = [[`Profit & loss from ${report.start} to ${report.end}`], ["Section", "Group", "Ledger", "Amount"]];
  for (const [title, key] of [["Income", "income"], ["Expenses", "expenses"]] as const) {
    for (const item of rowsOf(report, key)) {
      if (Number(item.amount)) rows.push([title, groupLabel(item.account_group as string), item.name as string, amount(item.amount)]);
    }
  }
  rows.push(["Total income", "", "", amount(report.income_total)], ["Total expenses", "", "", amount(report.expense_total)],
    [Number(report.net_income) >= 0 ? "Net profit" : "Net loss", "", "", Math.abs(Number(report.net_income ?? 0)).toFixed(2)]);
  return toCsv(rows);
}

export function balanceSheetCsv(report: Row, yearProfit?: unknown): string {
  const rows: Cell[][] = [[`Balance sheet as on ${report.as_of}`], ["Section", "Group", "Ledger", "Amount"]];
  for (const [title, key] of [["Capital", "equity"], ["Liabilities", "liability"], ["Assets", "asset"]] as const) {
    for (const item of rowsOf(report, key)) {
      if (Number(item.amount)) rows.push([title, groupLabel(item.account_group as string), item.name as string, amount(item.amount)]);
    }
  }
  const unclosed = Number(report.unclosed_earnings ?? 0);
  if (yearProfit !== undefined) {
    const current = Number(yearProfit ?? 0);
    rows.push(["Profit & loss", "", "Profit / (loss) from earlier years", (unclosed - current).toFixed(2)],
      ["Profit & loss", "", "Profit / (loss) this financial year", current.toFixed(2)]);
  } else {
    rows.push(["Profit & loss", "", "Profit / (loss) not yet moved to capital", unclosed.toFixed(2)]);
  }
  rows.push(["Total assets", "", "", amount(report.asset_total)],
    ["Total liabilities + capital + profit", "", "", amount(report.liabilities_and_equity)]);
  return toCsv(rows);
}

export function ledgerStatementsCsv(report: Row): string {
  const rows: Cell[][] = [
    [`Ledger statements from ${report.start} to ${report.end}`],
    ["Code", "Ledger", "Date", "Particulars", "Source", "Voucher", "Debit", "Credit", "Balance", "Dr/Cr"],
  ];
  for (const ledger of rowsOf(report, "ledgers")) {
    const code = ledger.code as string;
    const name = ledger.name as string;
    rows.push([code, name, report.start as string, "Opening balance", "", "", "", "", ...drCr(ledger.opening)]);
    for (const entry of rowsOf(ledger, "entries")) {
      rows.push([code, name, entry.date as string, (entry.description as string) || "", (entry.source_type as string) || "",
        entry.voucher_id as string, amount(entry.debit), amount(entry.credit), ...drCr(entry.balance)]);
    }
    rows.push([code, name, report.end as string, "Closing balance", "", "", amount(ledger.debit), amount(ledger.credit),
      ...drCr(ledger.closing)]);
  }
  return toCsv(rows);
}

export function dayBookCsv(start: string, end: string, vouchers: Row[]): string {
  const rows: Cell[][] = [[`Day book from ${start} to ${end}`],
    ["Date", "Voucher", "Particulars", "Source", "Ledger code", "Ledger", "Debit", "Credit"]];
  for (const voucher of vouchers) {
    for (const line of rowsOf(voucher, "lines")) {
      rows.push([voucher.voucher_date as string, voucher.id as string, (voucher.description as string) || "",
        (voucher.source_type as string) || "", line.code as string, line.name as string, amount(line.debit), amount(line.credit)]);
    }
  }
  return toCsv(rows);
}

const quantity = (value: unknown) => {
  const number = Number(value ?? 0);
  return Number.isFinite(number) ? String(Number(number.toFixed(3))) : "";
};

/** Item-wise closing stock, with the stock ledger balance it must agree with. */
export function stockValuationCsv(report: Row): string {
  const rows: Cell[][] = [[`Closing stock as on ${report.as_of} (weighted average cost)`],
    ["Product", "Variant", "SKU", "Store", "Kept for", "Quantity", "Average cost", "Value"]];
  for (const item of rowsOf(report, "items")) {
    rows.push([item.product_name as string, (item.variant_name as string) || "", (item.sku as string) || "",
      item.store_name as string, item.purpose === "own_use" ? "Own use" : "Sale", quantity(item.quantity),
      amount(item.average_cost), amount(item.value)]);
  }
  rows.push(["Total", "", "", "", "", quantity(report.total_quantity), "", amount(report.total_value)],
    ["Stock ledger balance in the books", "", "", "", "", "", "", amount(report.ledger_value)]);
  if (Math.abs(Number(report.difference ?? 0)) >= 0.005) {
    rows.push(["Difference (check stock entered outside purchases/sales)", "", "", "", "", "", "", amount(report.difference)]);
  }
  return toCsv(rows);
}

export async function loadDayBook(start: string, end: string): Promise<Row[]> {
  const vouchers: Row[] = [];
  let cursor = "";
  for (let page = 0; page < 500; page += 1) {
    const result = await ledgerRequest<Row>(`/reports/day-book?start=${start}&end=${end}&limit=200&scope=all_posted${
      cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
    vouchers.push(...rowsOf(result, "items"));
    if (!result.has_more || !result.next_cursor) return vouchers;
    cursor = String(result.next_cursor);
  }
  throw new Error("The day book is too large to download at once. Choose a shorter period.");
}

export function downloadCsv(content: string, filename: string) {
  const url = URL.createObjectURL(new Blob([content], { type: "text/csv;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
