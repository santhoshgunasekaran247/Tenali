const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

function harness(options = {}) {
  const states = [], effects = [], requests = [], requestDetails = [];
  let index = 0, pending = [];
  const react = { ...React,
    useState(initial) {
      const current = index++;
      if (!(current in states)) states[current] = typeof initial === "function" ? initial() : initial;
      return [states[current], value => { states[current] = typeof value === "function" ? value(states[current]) : value; }];
    },
    useMemo: fn => fn(),
    useRef(initial) {
      const current = index++;
      if (!(current in states)) states[current] = { current: initial };
      return states[current];
    },
    useEffect(effect, deps) {
      const current = index++;
      if (!effects[current] || deps.some((value, i) => value !== effects[current][i])) {
        effects[current] = deps;
        pending.push(effect);
      }
    },
  };
  const scope = {
    manual_only: true, included_source_type: "manual", excluded_posted_voucher_count: 0,
    excluded_posted_source_types: [], limitation: "Manual entries only",
  };
  const ledgerRequest = async (url, request = {}) => {
    requests.push(url);
    requestDetails.push({ url, ...request });
    if (url.startsWith("/reports/") && options.reportDelay) await options.reportDelay;
    if (url === "/test-opening-balances") {
      if (options.openingError) throw new Error("Connection interrupted");
      if (options.badOpeningResponse) return {};
      return { voucher_id: "opening-1", replayed: !!options.openingReplay, scope: "test_only" };
    }
    if (url === "/test-sales-gst-mapping-reviews") {
      if (request.method === "POST") return { id: "mapping-1", notes: "Reviewed", created_at: "2026-01-01" };
      return { items: [{ id: "mapping-1", notes: "Reviewed", created_at: "2026-01-01" }] };
    }
    if ((url === "/vouchers" || url === "/accounts") && request.method === "POST") {
      if (options.voucherError) throw new Error("Connection interrupted");
      return { id: "voucher-1", replayed: false };
    }
    if (url === "/accounts") return [
      { id: "bank", code: "100", name: "Bank", is_active: true, account_type: "asset" },
      { id: "capital", code: "300", name: "Capital", is_active: true, account_type: "equity" },
      { id: "income", code: "400", name: "Income", is_active: true, account_type: "income" },
      { id: "tax", code: "200", name: "Output GST", is_active: true, account_type: "liability" },
      { id: "inactive", code: "101", name: "Inactive", is_active: false, account_type: "asset" },
    ];
    if (url === "/store-daily-closes/prepare") return {
      source_hash: "a".repeat(64), invoice_count: 2, unlinked_invoice_count: 0, payment_count: 0,
      totals: { sales: "100.00", gst: "0.00", cgst: "0.00", sgst: "0.00", igst: "0.00",
        already_posted_sales: "100.00", receipts: "0.00", new_receipts: "0.00" },
      lines: [], posting_required: false,
    };
    if (url === "/store-daily-closes" && request.method === "POST") return {
      id: "close-1", voucher_id: null, replayed: false,
    };
    if (url.startsWith("/store-daily-closes")) return { items: options.closeHistory ? [{
      id: "saved-close", store_id: "store-1", store_code: "MAIN", store_name: "Main store",
      business_date: "2026-01-02", attempt: 1, status: "reversed", voucher_id: null,
      reversal_voucher_id: null, notes: "", source_totals: { sales: "118.00", gst: "18.00", receipts: "50.00" },
    }] : [] };
    if (url.startsWith("/reports/source-coverage")) return {
      as_of: new URLSearchParams(url.split("?")[1]).get("as_of"),
      limitation: "Not a reconciliation or proof of complete accounting.",
      items: options.badCoverage ? [] : [
        { source: "sales_invoices", total: 3, linked_to_posted_voucher: 1, without_direct_posted_link: 2 },
        { source: "purchases", total: 1, linked_to_posted_voucher: 0, without_direct_posted_link: 1 },
        { source: "account_transactions", total: 1, linked_to_posted_voucher: 1, without_direct_posted_link: 0 },
      ],
    };
    if (url.startsWith("/reports/cash-reconciliation")) return {
      as_of: new URLSearchParams(url.split("?")[1]).get("as_of"),
      limitation: "Matching balances do not prove complete accounting.",
      items: options.badCashReport ? [{ account_id: "bad" }] : [
        { account_id: "bank", account_name: "Bank", account_type: "bank", is_active: true,
          ledger_account_id: "ledger", ledger_code: "100", ledger_name: "Cash", operational_balance: "15.00",
          ledger_balance: "12.00", difference: "3.00" },
        { account_id: "unmapped", account_name: "Petty cash", account_type: "cash", is_active: false,
          ledger_account_id: null, ledger_code: null, ledger_name: null, operational_balance: "4.00",
          ledger_balance: null, difference: null },
      ],
    };
    if (url.startsWith("/reports/test-sales-gst-activity")) {
      const params = new URLSearchParams(url.split("?")[1]);
      return options.badGstActivity ? {} : {
        start: params.get("start"), end: params.get("end"), invoice_count: 1, voucher_count: 2,
        revenue: "0.00", cgst: "0.00", sgst: "0.00", igst: "0.00",
        limitation: "Not a GST return or complete tax statement.",
      };
    }
    if (url.startsWith("/reports/test-purchase-gst-activity")) {
      const params = new URLSearchParams(url.split("?")[1]);
      return options.badPurchaseActivity ? {} : {
        start: params.get("start"), end: params.get("end"), purchase_count: 1, voucher_count: 2,
        expense: "0.00", inventory: "100.00", payable: "0.00", cgst: "-9.00", sgst: "0.00", igst: "0.00",
        limitation: "Not a GST return or complete financial statement.",
      };
    }
    const second = url.includes("cursor=next");
    const reportScope = url.includes("scope=all_posted") && !options.badScope ? {
      manual_only: false, included_source_type: "all_posted", included_posted_voucher_count: 2,
      included_posted_source_types: ["manual", "invoice"],
      limitation: "Not a complete financial statement",
    } : scope;
    if (url.startsWith("/reports/balance-sheet")) return {
      as_of: "2026-01-31", scope: reportScope,
      asset: [{ id: "bank", code: "100", name: "Bank", amount: "120.00" }],
      liability: [], equity: [{ id: "capital", code: "300", name: "Capital", amount: "100.00" }],
      unclosed_earnings: options.earnings, asset_total: "120.00", liabilities_and_equity: "120.00",
    };
    return {
      start: "2026-01-01", end: "2026-01-31", scope: reportScope, account: { code: "100", name: "Bank" },
      opening_balance: "100.00", period_debit_total: "10.00", period_credit_total: "5.00",
      closing_balance: "105.00", displayed_closing_balance: second ? "105.00" : "110.00",
      items: [{ voucher_id: second ? "v2" : "v1", line_no: 1, voucher_date: "2026-01-02",
        source_type: "invoice", source_id: second ? "second" : "first", description: "Test", debit: second ? "0.00" : "10.00",
        credit: second ? "5.00" : "0.00", running_balance: second ? "105.00" : "110.00" }],
      has_more: !second, next_cursor: second ? null : "next",
    };
  };
  const source = readFileSync(path.join(__dirname, "..", "src", "pages", "GeneralLedgerPage.tsx"), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  vm.runInNewContext(compiled, { exports, URLSearchParams, require: name =>
    name === "react" ? react :
    name === "../features/auth" ? { useAuth: () => ({ user: { role: options.role || "owner" } }) } :
    name === "../features/cashLedger" ? { cashLedgerEnabled: () => !!options.cash } :
    name === "../features/generalLedger" ? { ledgerRequest, ledgerReconciliationEnabled: () => !!options.reconciliation,
      storeDailyCloseEnabled: () => !!options.dailyClose, testOpeningBalanceEnabled: () => !!options.opening, testSalesGstEnabled: () => !!options.gst,
      testPurchaseGstEnabled: () => !!options.purchaseGst } :
    name === "../api" ? { api: { stores: async () => ({ items: [
      { id: "store-1", code: "MAIN", name: "Main store", is_active: true },
    ] }) } } :
    name === "../components/PortalHomeLink" ? { PortalHomeLink: () => null } :
    name === "../components/AccountingHelp" ? { AccountingHelp: () => null, AccountingTabs: () => null } :
    name === "../components/TestGstRefunds" ? { TestGstRefunds: function TestGstRefunds() { return null; } } :
    name === "../components/TestVendorRefunds" ? { TestVendorRefunds: function TestVendorRefunds() { return null; } } :
    name === "../components/TestInventoryReceipts" ? { TestInventoryReceipts: function TestInventoryReceipts() { return null; } } :
    name === "../components/TestGoodsSalesReview" ? { TestGoodsSalesReview: function TestGoodsSalesReview() { return null; } } :
    name === "../components/BooksSetupPanels" ? { BooksSetupPanels: function BooksSetupPanels() { return null; } } :
    name.endsWith(".css") ? {} : require(name),
  });
  const render = () => {
    index = 0;
    const tree = exports.GeneralLedgerPage();
    const queued = pending; pending = []; queued.forEach(effect => effect());
    return tree;
  };
  return { render, requests, requestDetails };
}

function all(node, predicate) {
  if (!node || typeof node !== "object") return [];
  return [...(predicate(node) ? [node] : []), ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate))];
}
const settle = () => new Promise(resolve => setImmediate(resolve));
const button = (tree, title) => all(tree, node => node.type === "button" && node.props.children === title)[0];
const select = (tree, title) => {
  const label = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0] === title)[0];
  return all(label, node => node.type === "select")[0];
};
const input = (tree, title) => {
  const label = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0] === title)[0];
  return all(label, node => node.type === "input")[0];
};
const text = tree => all(tree, node => node.type === "td").map(node => String(node.props.children));

test("daily close is gated for accountants and discloses source reconciliation", async () => {
  for (const options of [{ role: "accountant" }, { role: "staff", dailyClose: true }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(all(h.render(), node => node.type === "h2" && node.props.children === "Store daily close").length, 0);
  }
  const h = harness({ role: "accountant", dailyClose: true, closeHistory: true });
  h.render(); await settle();
  const tree = h.render();
  assert.equal(all(tree, node => node.type === "h2" && node.props.children === "Store daily close").length, 1);
  assert.ok(all(tree, node => node.type === "p" && typeof node.props.children === "string" &&
    node.props.children.includes("Anything already in the books is shown but never counted twice")).length);
  assert.ok(all(tree, node => node.type === "p" && typeof node.props.children === "string" &&
    node.props.children.includes("each borrowing as a separate liability ledger")).length);
  for (const value of ["118.00", "18.00", "50.00", "Reopened; no voucher"]) assert.ok(text(tree).includes(value));
});

test("accountants prepare immutable source closes and mapping changes require a fresh preview", async () => {
  const h = harness({ role: "accountant", dailyClose: true });
  h.render(); await settle();
  let tree = h.render();
  await button(tree, "Work out today's totals").props.onClick();
  await settle();
  tree = h.render();
  input(tree, "Type CLOSE STORE DAY to confirm").props.onChange({ target: { value: "CLOSE STORE DAY" } });
  tree = h.render();
  assert.equal(button(tree, "Post store close").props.disabled, false);
  const closeForm = all(tree, node => node.type === "form" && all(node,
    child => child.type === "button" && child.props.children === "Post store close").length)[0];
  await closeForm.props.onSubmit({ preventDefault() {} });
  await settle();
  const posted = h.requestDetails.find(item => item.url === "/store-daily-closes" && item.method === "POST");
  assert.ok(posted);
  assert.equal(JSON.parse(posted.body).source_hash, "a".repeat(64));
  assert.equal("lines" in JSON.parse(posted.body), false);
  assert.ok(all(h.render(), node => node.props?.role === "status" &&
    typeof node.props.children === "string" && node.props.children.includes("not posted a second time")).length);
  await button(h.render(), "Work out today's totals").props.onClick();
  await settle();
  tree = h.render();
  input(tree, "Type CLOSE STORE DAY to confirm").props.onChange({ target: { value: "CLOSE STORE DAY" } });
  input(h.render(), "Business date").props.onChange({ target: { value: "2026-01-02" } });
  assert.equal(button(h.render(), "Post store close").props.disabled, true);
});

test("purchase GST activity is gated and rejects incomplete responses", async () => {
  const accountant = harness({ role: "accountant", reconciliation: true, purchaseGst: true, gst: true });
  accountant.render(); await settle();
  assert.ok(button(accountant.render(), "Show purchase GST activity"));
  assert.ok(button(accountant.render(), "Show GST activity"));
  assert.equal(all(accountant.render(), node => node.type === "h2" && node.props.children === "Sales ledger mapping").length, 0);
  for (const options of [{}, { purchaseGst: true }, { reconciliation: true },
    { purchaseGst: true, reconciliation: true, role: "staff" }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(button(h.render(), "Show purchase GST activity"), undefined);
  }
  for (const bad of [false, true]) {
    const h = harness({ purchaseGst: true, reconciliation: true, badPurchaseActivity: bad });
    h.render(); await settle();
    let tree = h.render();
    input(tree, "Purchase activity start").props.onChange({ target: { value: "2026-01-01" } });
    tree = h.render();
    input(tree, "Purchase activity end").props.onChange({ target: { value: "2026-01-31" } });
    tree = h.render();
    button(tree, "Show purchase GST activity").props.onClick();
    await settle();
    tree = h.render();
    assert.ok(h.requests.includes("/reports/test-purchase-gst-activity?start=2026-01-01&end=2026-01-31"));
    if (bad) {
      assert.ok(all(tree, node => node.props?.role === "alert" &&
        typeof node.props.children === "string" && node.props.children.includes("incomplete or invalid")).length);
    } else {
      assert.ok(text(tree).includes("-9.00"));
      assert.ok(all(tree, node => node.props?.role === "alert" &&
        node.props.children === "Not a GST return or complete financial statement.").length);
    }
  }
});

test("GST activity requires administrator and both test and reconciliation flags", async () => {
  for (const options of [{}, { gst: true }, { reconciliation: true },
    { gst: true, reconciliation: true, role: "staff" }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(button(h.render(), "Show GST activity"), undefined);
  }
  for (const bad of [false, true]) {
    const h = harness({ gst: true, reconciliation: true, badGstActivity: bad });
    h.render(); await settle();
    let tree = h.render();
    input(tree, "GST activity start").props.onChange({ target: { value: "2026-01-01" } });
    tree = h.render();
    input(tree, "GST activity end").props.onChange({ target: { value: "2026-01-31" } });
    tree = h.render();
    button(tree, "Show GST activity").props.onClick();
    await settle();
    tree = h.render();
    assert.ok(h.requests.includes("/reports/test-sales-gst-activity?start=2026-01-01&end=2026-01-31"));
    if (bad) {
      assert.ok(all(tree, node => node.props?.role === "alert" &&
        typeof node.props.children === "string" && node.props.children.includes("incomplete or invalid")).length);
    } else {
      assert.ok(all(tree, node => node.props?.role === "alert" &&
        node.props.children === "Not a GST return or complete tax statement.").length);
      assert.ok(text(tree).includes("0.00"));
    }
  }
});

test("GST test mappings are administrator-only and submitted with explicit account selections", async () => {
  for (const options of [{}, { gst: true, role: "staff" }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(button(h.render(), "Save sales ledger mapping"), undefined);
  }
  const h = harness({ gst: true });
  h.render(); await settle();
  let tree = h.render();
  select(tree, "Receivable").props.onChange({ target: { value: "bank" } });
  tree = h.render();
  select(tree, "Revenue").props.onChange({ target: { value: "income" } });
  tree = h.render();
  select(tree, "CGST output").props.onChange({ target: { value: "tax" } });
  tree = h.render();
  input(tree, "Mapping review notes").props.onChange({ target: { value: "Reviewed" } });
  tree = h.render();
  const form = all(tree, node => node.type === "form" && button(node, "Save sales ledger mapping"))[0];
  form.props.onSubmit({ preventDefault() {} });
  await settle();
  const sent = JSON.parse(h.requestDetails.find(item => item.url === "/test-sales-gst-mapping-reviews").body);
  assert.equal(sent.receivable_account_id, "bank");
  assert.equal(sent.revenue_account_id, "income");
  assert.equal(sent.cgst_account_id, "tax");
  assert.equal(sent.notes, "Reviewed");
  assert.ok(all(h.render(), node => node.props?.role === "status" &&
    typeof node.props.children === "string" && node.props.children.includes("mapping-1")).length);
});

test("test opening is opt-in and limited to administrators", async () => {
  for (const options of [{}, { opening: true, role: "staff" }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(button(h.render(), "Post opening balances"), undefined);
  }
  const h = harness({ opening: true });
  h.render(); await settle();
  const tree = h.render();
  const openingSelect = select(tree, "Opening account");
  const options = all(openingSelect, node => node.type === "option").map(node => node.props.value);
  assert.deepEqual(options, ["", "bank", "capital", "tax"]);
  assert.equal(button(tree, "Post opening balances").props.disabled, true);
});

test("opening CSV prepares exact balanced lines without posting and requires renewed confirmation", async () => {
  const h = harness({ opening: true });
  h.render(); await settle();
  let tree = h.render();
  input(tree, "Type POST TEST OPENING ONLY to confirm").props.onChange({ target: { value: "POST TEST OPENING ONLY" } });
  const csvLabel = all(h.render(), node => node.type === "label" &&
    React.Children.toArray(node.props.children)[0] === "Opening CSV")[0];
  all(csvLabel, node => node.type === "textarea")[0].props.onChange({
    target: { value: "\ufeffaccount_code,debit,credit\r\n100,123.45,\r\n300,,123.45\r\n" },
  });
  button(h.render(), "Prepare opening CSV").props.onClick();
  tree = h.render();
  assert.equal(h.requests.includes("/test-opening-balances"), false);
  assert.equal(input(tree, "Type POST TEST OPENING ONLY to confirm").props.value, "");
  const openingControls = title => all(tree, node => node.type === "label" &&
    React.Children.toArray(node.props.children)[0] === title);
  assert.deepEqual(openingControls("Opening account").map(node => all(node, item => item.type === "select")[0].props.value), ["bank", "capital"]);
  assert.deepEqual(openingControls("Opening amount").map(node => all(node, item => item.type === "input")[0].props.value), ["123.45", "123.45"]);
  input(tree, "Type POST TEST OPENING ONLY to confirm").props.onChange({ target: { value: "POST TEST OPENING ONLY" } });
  tree = h.render();
  all(tree, node => node.type === "form" && button(node, "Post opening balances"))[0].props.onSubmit({ preventDefault() {} });
  await settle();
  const sent = JSON.parse(h.requestDetails.find(item => item.url === "/test-opening-balances").body);
  assert.deepEqual(sent.lines, [
    { account_id: "bank", debit: "123.45", credit: "0" },
    { account_id: "capital", debit: "0", credit: "123.45" },
  ]);
});

test("invalid opening CSV preserves lines but clears confirmation", async () => {
  for (const csv of [
    "account_code,debit,credit\n100,0.10,\n300,,0.11",
    "account_code,debit,credit\n100,1,\n100,,1",
    "account_code,debit,credit\n400,1,\n300,,1",
    "account_code,debit,credit\n101,1,\n300,,1",
    "account_code,debit,credit\n100,0.001,\n300,,0.001",
    "account_code,debit,credit\n100,1000000000000,\n300,,1000000000000",
    "account_code,debit,credit\n\"100\",1,\n300,,1",
    "account_code,debit,credit\n100,1,1\n300,,1",
    "code,debit,credit\n100,1,\n300,,1",
  ]) {
    const h = harness({ opening: true });
    h.render(); await settle();
    let tree = h.render();
    input(tree, "Type POST TEST OPENING ONLY to confirm").props.onChange({ target: { value: "POST TEST OPENING ONLY" } });
    const label = all(h.render(), node => node.type === "label" &&
      React.Children.toArray(node.props.children)[0] === "Opening CSV")[0];
    all(label, node => node.type === "textarea")[0].props.onChange({ target: { value: csv } });
    button(h.render(), "Prepare opening CSV").props.onClick();
    tree = h.render();
    assert.ok(all(tree, node => node.props?.role === "alert" && String(node.props.children).includes("Opening CSV")).length);
    assert.equal(input(tree, "Type POST TEST OPENING ONLY to confirm").props.value, "");
    const accountLabels = all(tree, node => node.type === "label" &&
      React.Children.toArray(node.props.children)[0] === "Opening account");
    assert.deepEqual(accountLabels.map(node => all(node, item => item.type === "select")[0].props.value), ["", ""]);
    assert.equal(h.requests.includes("/test-opening-balances"), false);
  }
});

test("test opening sends exact decimal lines and preserves them after an uncertain result", async () => {
  for (const options of [{ opening: true, openingError: true }, { opening: true, badOpeningResponse: true },
    { opening: true, openingReplay: true }]) {
    const h = harness(options);
    h.render(); await settle();
    let tree = h.render();
    const selects = () => all(h.render(), node => node.type === "label" &&
      React.Children.toArray(node.props.children)[0] === "Opening account").map(node => all(node, item => item.type === "select")[0]);
    const amounts = () => all(h.render(), node => node.type === "label" &&
      React.Children.toArray(node.props.children)[0] === "Opening amount").map(node => all(node, item => item.type === "input")[0]);
    selects()[0].props.onChange({ target: { value: "bank" } });
    selects()[1].props.onChange({ target: { value: "capital" } });
    amounts()[0].props.onChange({ target: { value: "123.45" } });
    amounts()[1].props.onChange({ target: { value: "123.45" } });
    tree = h.render();
    input(tree, "Type POST TEST OPENING ONLY to confirm").props.onChange({ target: { value: "POST TEST OPENING ONLY" } });
    tree = h.render();
    const form = all(tree, node => node.type === "form" && button(node, "Post opening balances"))[0];
    form.props.onSubmit({ preventDefault() {} });
    await settle();
    tree = h.render();
    const sent = JSON.parse(h.requestDetails.find(item => item.url === "/test-opening-balances").body);
    assert.equal(sent.confirmation, "POST TEST OPENING ONLY");
    assert.deepEqual(sent.lines, [
      { account_id: "bank", debit: "123.45", credit: "0" },
      { account_id: "capital", debit: "0", credit: "123.45" },
    ]);
    assert.equal(amounts()[0].props.value, "123.45");
    if (options.openingReplay) {
      assert.ok(all(tree, node => node.props?.role === "status" &&
        node.props.children === "This opening voucher was already posted.").length);
    } else {
      assert.ok(all(tree, node => node.props?.role === "alert" && typeof node.props.children === "string" &&
        node.props.children.includes("Retry with the same date and unchanged lines")).length);
    }
  }
});

test("manual ledger pages preserve running balances and reset when filters change", async () => {
  const h = harness();
  h.render(); await settle();
  let tree = h.render();
  select(tree, "Report").props.onChange({ target: { value: "account-ledger" } });
  tree = h.render();
  select(tree, "Account").props.onChange({ target: { value: "bank" } });
  tree = h.render();
  button(tree, "Run report").props.onClick();
  await settle();
  tree = h.render();
  assert.ok(text(tree).includes("110.00"));
  assert.ok(all(tree, node => node.type === "p" &&
    React.Children.toArray(node.props.children).join("").includes(
      "Period totals (all pages): Debits 10.00 · Credits 5.00 · Closing balance 105.00")).length);
  assert.equal(button(tree, "Previous").props.disabled, true);
  button(tree, "Next").props.onClick();
  await settle();
  tree = h.render();
  assert.ok(h.requests.at(-1).includes("cursor=next"));
  assert.ok(text(tree).includes("105.00"));
  assert.equal(button(tree, "Next").props.disabled, true);
  button(tree, "Previous").props.onClick();
  await settle();
  tree = h.render();
  assert.ok(text(tree).includes("110.00"));
  select(tree, "Account").props.onChange({ target: { value: "" } });
  tree = h.render();
  assert.equal(button(tree, "Run report").props.disabled, true);
  assert.equal(button(tree, "Next"), undefined);
});

test("ledger writes clear displayed reports, even if the outcome is uncertain", async () => {
  for (const [action, voucherError] of [
    ["Post manual voucher", false], ["Post manual voucher", true],
    ["Create account", false], ["Create account", true],
  ]) {
    const h = harness({ voucherError });
    h.render(); await settle();
    button(h.render(), "Run report").props.onClick();
    await settle();
    let tree = h.render();
    assert.ok(all(tree, node => node.props?.role === "note").length);
    const form = all(tree, node => node.type === "form" && button(node, action))[0];
    form.props.onSubmit({ preventDefault() {} });
    await settle();
    tree = h.render();
    assert.equal(all(tree, node => node.props?.role === "note").length, 0);
    if (voucherError) {
      assert.ok(all(tree, node => node.props?.role === "alert" &&
        typeof node.props.children === "string" &&
        (action === "Create account" ? node.props.children === "Could not create the account."
          : node.props.children.includes("retry with the same reference and unchanged details"))).length);
    }
  }
});

test("test accounting workflows clear stale ledger reports before posting", async () => {
  for (const component of ["TestGstRefunds", "TestInventoryReceipts"]) {
    const h = harness();
    h.render(); await settle();
    button(h.render(), "Run report").props.onClick();
    await settle();
    const tree = h.render();
    assert.ok(all(tree, node => node.props?.role === "note").length);
    const child = all(tree, node => typeof node.type === "function" && node.type.name === component)[0];
    assert.equal(typeof child.props.onLedgerChange, "function");
    child.props.onLedgerChange();
    assert.equal(all(h.render(), node => node.props?.role === "note").length, 0);
  }
});

test("a report started before a test accounting write cannot reappear afterward", async () => {
  let release;
  const reportDelay = new Promise(resolve => { release = resolve; });
  const h = harness({ reportDelay });
  h.render(); await settle();
  button(h.render(), "Run report").props.onClick();
  const child = all(h.render(), node => typeof node.type === "function" && node.type.name === "TestGstRefunds")[0];
  child.props.onLedgerChange();
  release();
  await settle();
  assert.equal(all(h.render(), node => node.props?.role === "note").length, 0);
});

test("in-flight reconciliation and GST reports are discarded after a test write", async () => {
  for (const title of ["Check what is in the books", "Compare cash balances", "Show GST activity", "Show purchase GST activity"]) {
    let release;
    const reportDelay = new Promise(resolve => { release = resolve; });
    const h = harness({ reportDelay, cash: true, reconciliation: true, gst: true, purchaseGst: true });
    h.render(); await settle();
    const before = all(h.render(), node => node.type === "td").length;
    button(h.render(), title).props.onClick();
    const child = all(h.render(), node => typeof node.type === "function" && node.type.name === "TestInventoryReceipts")[0];
    child.props.onLedgerChange();
    release();
    await settle();
    assert.equal(all(h.render(), node => node.type === "td").length, before, title);
  }
});

const supportsUnicodeSets = (() => {
  try { new RegExp("", "v"); return true; } catch { return false; }
})();
test("manual ledger identifiers use a valid browser pattern and reject unsafe characters", { skip: !supportsUnicodeSets }, async () => {
  const h = harness();
  h.render(); await settle();
  const tree = h.render();
  for (const title of ["Code", "Manual reference"]) {
    const pattern = new RegExp(`^(?:${input(tree, title).props.pattern})$`, "v");
    for (const value of ["A", "A-1/2._"]) assert.ok(pattern.test(value));
    for (const value of ["-A", "A B", "A@B", ""]) assert.ok(!pattern.test(value));
  }
});

test("range shortcuts use the selected end date and keep reports manual-only", async () => {
  const h = harness();
  h.render(); await settle();
  let tree = h.render();
  select(tree, "Report").props.onChange({ target: { value: "profit-and-loss" } });
  const cases = [
    ["2026-03-31", "half-yearly", "2025-10-01"],
    ["2026-04-01", "financial-year", "2026-04-01"],
    ["2026-03-31", "financial-year", "2025-04-01"],
    ["2026-09-30", "half-yearly", "2026-04-01"],
    ["2026-10-01", "half-yearly", "2026-10-01"],
    ["2026-09-30", "quarterly", "2026-07-01"],
    ["2026-03-01", "weekly", "2026-02-23"],
    ["2024-02-29", "monthly", "2024-02-01"],
    ["2024-02-29", "daily", "2024-02-29"],
  ];
  for (const [end, period, start] of cases) {
    tree = h.render();
    input(tree, "End date").props.onChange({ target: { value: end } });
    tree = h.render();
    select(tree, "Period shortcut").props.onChange({ target: { value: period } });
    tree = h.render();
    assert.equal(input(tree, "Start date").props.value, start);
    button(tree, "Run report").props.onClick();
    await settle();
    assert.ok(h.requests.at(-1).includes(`start=${start}&end=${end}`));
    assert.ok(!h.requests.at(-1).includes("source"));
  }
  tree = h.render();
  input(tree, "End date").props.onChange({ target: { value: "" } });
  tree = h.render();
  select(tree, "Period shortcut").props.onChange({ target: { value: "monthly" } });
  tree = h.render();
  assert.ok(all(tree, node => node.props?.role === "alert" &&
    node.props.children === "Enter a valid end date before choosing a period shortcut.").length);
});

test("all-posted reconciliation is opt-in, administrator-only and clearly incomplete", async () => {
  for (const options of [{}, { reconciliation: true, role: "staff" }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(all(h.render(), node => node.type === "label" &&
      React.Children.toArray(node.props.children)[0] === "Voucher scope").length, 0);
  }
  const h = harness({ reconciliation: true });
  h.render(); await settle();
  let tree = h.render();
  select(tree, "Report").props.onChange({ target: { value: "account-ledger" } });
  tree = h.render();
  select(tree, "Account").props.onChange({ target: { value: "bank" } });
  tree = h.render();
  select(tree, "Voucher scope").props.onChange({ target: { value: "all_posted" } });
  tree = h.render();
  button(tree, "Run report").props.onClick();
  await settle();
  tree = h.render();
  assert.ok(h.requests.at(-1).includes("scope=all_posted"));
  assert.ok(text(tree).includes("invoice"));
  assert.ok(all(tree, node => node.props?.role === "alert" &&
    React.Children.toArray(node.props.children).some(child => typeof child === "string" &&
      child.includes("Not a complete financial statement"))).length);
  button(tree, "Next").props.onClick();
  await settle();
  assert.ok(h.requests.at(-1).includes("scope=all_posted"));
  assert.ok(h.requests.at(-1).includes("cursor=next"));
  select(h.render(), "Voucher scope").props.onChange({ target: { value: "manual" } });
  assert.equal(button(h.render(), "Next"), undefined);
});

test("unexpected reconciliation scope remains visibly unsafe", async () => {
  const h = harness({ reconciliation: true, badScope: true });
  h.render(); await settle();
  select(h.render(), "Voucher scope").props.onChange({ target: { value: "all_posted" } });
  button(h.render(), "Run report").props.onClick();
  await settle();
  assert.ok(all(h.render(), node => node.props?.role === "alert" &&
    typeof node.props.children === "string" && node.props.children.includes("Scope metadata is missing or unexpected")).length);
});

test("direct link counts are opt-in, validated and explicitly incomplete", async () => {
  for (const options of [{}, { reconciliation: true, role: "staff" }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(button(h.render(), "Check what is in the books"), undefined);
  }
  const h = harness({ reconciliation: true });
  h.render(); await settle();
  input(h.render(), "Check records up to").props.onChange({ target: { value: "2026-01-31" } });
  button(h.render(), "Check what is in the books").props.onClick();
  await settle();
  let tree = h.render();
  assert.ok(h.requests.at(-1).includes("source-coverage?as_of=2026-01-31"));
  assert.ok(text(tree).includes("Sales bills"));
  assert.ok(text(tree).includes("2"));
  assert.ok(all(tree, node => node.props?.role === "alert" &&
    typeof node.props.children === "string" && node.props.children.includes("Not a reconciliation")).length);
  input(tree, "Check records up to").props.onChange({ target: { value: "2026-02-01" } });
  tree = h.render();
  assert.ok(!text(tree).includes("Sales bills"));

  const invalid = harness({ reconciliation: true, badCoverage: true });
  invalid.render(); await settle();
  button(invalid.render(), "Check what is in the books").props.onClick();
  await settle();
  assert.ok(all(invalid.render(), node => node.props?.role === "alert" &&
    typeof node.props.children === "string" && node.props.children.includes("response is incomplete or invalid")).length);
});

test("cash comparison is gated, validates responses, and identifies unmapped balances", async () => {
  for (const options of [{}, { cash: true }, { reconciliation: true },
    { cash: true, reconciliation: true, role: "staff" }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(button(h.render(), "Compare cash balances"), undefined);
  }
  const h = harness({ cash: true, reconciliation: true });
  h.render(); await settle();
  input(h.render(), "Cash comparison date").props.onChange({ target: { value: "2026-01-31" } });
  button(h.render(), "Compare cash balances").props.onClick();
  await settle();
  const tree = h.render();
  assert.ok(h.requests.at(-1).includes("cash-reconciliation?as_of=2026-01-31"));
  assert.ok(text(tree).includes("3.00"));
  assert.ok(text(tree).includes("Not mapped"));
  assert.ok(all(tree, node => node.props?.role === "alert" &&
    typeof node.props.children === "string" && node.props.children.includes("do not prove complete accounting")).length);
  input(tree, "Cash comparison date").props.onChange({ target: { value: "2026-02-01" } });
  assert.ok(!text(h.render()).includes("3.00"));

  const bad = harness({ cash: true, reconciliation: true, badCashReport: true });
  bad.render(); await settle();
  button(bad.render(), "Compare cash balances").props.onClick();
  await settle();
  assert.ok(all(bad.render(), node => node.props?.role === "alert" &&
    node.props.children === "Cash comparison response is incomplete or invalid.").length);
});

test("balance sheet shows unclosed profit or loss included in its total", async () => {
  for (const earnings of ["20.00", "-20.00", "0.00", undefined]) {
    const h = harness({ earnings });
    h.render(); await settle();
    select(h.render(), "Report").props.onChange({ target: { value: "balance-sheet" } });
    button(h.render(), "Run report").props.onClick();
    await settle();
    const tree = h.render();
    const row = all(tree, node => node.type === "tr" &&
      all(node, child => child.type === "td" && child.props.children === "Unclosed earnings (profit or loss)").length)[0];
    assert.deepEqual(text(row).slice(1), ["Unclosed earnings (profit or loss)", "equity", earnings ?? "Unavailable"]);
  }
});
