const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");

function loadAuditPack() {
  const source = readFileSync(path.join(__dirname, "..", "src", "features", "auditPack.ts"), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const exports = {};
  const generalLedger = { groupLabel: group => group || "Unclassified", ledgerRequest: async () => ({}) };
  vm.runInNewContext(compiled, { exports, require: () => generalLedger });
  return exports;
}

const pack = loadAuditPack();
const lines = csv => csv.replace(/^\uFEFF/, "").trim().split("\r\n");

test("ledger statements show opening, each entry's running balance and closing as Dr/Cr", () => {
  const csv = pack.ledgerStatementsCsv({
    start: "2026-04-01", end: "2027-03-31",
    ledgers: [{ code: "1100", name: "Bank, \"Main\"", opening: "1000", debit: "500", credit: "2000", closing: "-500",
      entries: [{ date: "2026-05-01", description: "Rent", source_type: "manual", voucher_id: "v1",
        debit: "0", credit: "2000", balance: "-1000" },
      { date: "2026-06-01", description: "Deposit", source_type: "manual", voucher_id: "v2",
        debit: "500", credit: "0", balance: "-500" }] }],
  });
  const rows = lines(csv);
  assert.equal(rows[2], '1100,"Bank, ""Main""",2026-04-01,Opening balance,,,,,1000.00,Dr');
  assert.equal(rows[3], '1100,"Bank, ""Main""",2026-05-01,Rent,manual,v1,,2000.00,1000.00,Cr');
  assert.equal(rows[5], '1100,"Bank, ""Main""",2027-03-31,Closing balance,,,500.00,2000.00,500.00,Cr');
});

test("balance sheet separates earlier years' profit from this year's", () => {
  const csv = pack.balanceSheetCsv({ as_of: "2027-03-31", equity: [], liability: [], asset: [],
    unclosed_earnings: "1500", asset_total: "1500", liabilities_and_equity: "1500" }, "400");
  assert.ok(csv.includes("Profit / (loss) from earlier years,1100.00"));
  assert.ok(csv.includes("Profit / (loss) this financial year,400.00"));
});

test("trial balance skips ledgers with no balance or activity and keeps totals", () => {
  const csv = pack.periodTrialBalanceCsv({ start: "2026-04-01", end: "2027-03-31",
    items: [{ code: "A", name: "Idle", opening: "0", debit: "0", credit: "0", closing: "0" },
      { code: "B", name: "Cash", account_type: "asset", opening: "10", debit: "5", credit: "0", closing: "15",
        opening_debit: "10", opening_credit: "0", closing_debit: "15", closing_credit: "0" }],
    opening_debit_total: "10", opening_credit_total: "10", debit_total: "5", credit_total: "5",
    closing_debit_total: "15", closing_credit_total: "15" });
  const rows = lines(csv);
  assert.equal(rows.length, 4);
  assert.ok(rows[2].startsWith("B,Cash,Asset"));
  assert.equal(rows[3], ",Total,,,10.00,10.00,5.00,5.00,15.00,15.00");
});

test("closing stock list totals the items and flags a mismatch with the stock ledger", () => {
  const rows = lines(pack.stockValuationCsv({ as_of: "2027-03-31", total_quantity: "3", total_value: "300",
    ledger_value: "250", difference: "50",
    items: [{ product_name: "Rice", variant_name: null, sku: "R1", store_name: "Main", purpose: "sale",
      quantity: "3", average_cost: "100", value: "300" }] }));
  assert.equal(rows[2], "Rice,,R1,Main,Sale,3,100.00,300.00");
  assert.ok(rows[3].startsWith("Total,"));
  assert.ok(rows[4].endsWith("250.00"));
  assert.ok(rows[5].startsWith("Difference") && rows[5].endsWith("50.00"));
});
