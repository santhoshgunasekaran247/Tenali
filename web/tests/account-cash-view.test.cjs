const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

function load(file, overrides = {}, expenseEnabled = false, globals = {}) {
  const exports = {};
  const source = readFileSync(path.join(__dirname, "..", "src", ...file), "utf8")
    .replaceAll("import.meta.env.VITE_EXPENSE_GL_REVIEW_ENABLED", JSON.stringify(expenseEnabled ? "true" : ""));
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  vm.runInNewContext(compiled, { exports, Error, ...globals, require: name => overrides[name] || require(name) });
  return exports;
}
const cash = load(["features", "accountCashView.ts"]);
const moneyAccounts = load(["features", "moneyAccounts.ts"]);
const bank = { id: "bank", nickname: "Business bank", account_type: "bank", is_company_account: true, opening_balance: 0, is_active: true };
const till = { ...bank, id: "cash", account_type: "cash" };

test("cash/bank debit-credit follows recorded account IDs, including transfer and reversal sides", () => {
  const sides = (transaction, account) => {
    const value = cash.accountCashSides(transaction, account);
    return value && { ...value };
  };
  assert.deepEqual(sides({ amount: 50, to_account_id: "bank", payment_mode: "card" }, bank), { debit: 50, credit: 0 });
  assert.deepEqual(sides({ amount: 50, from_account_id: "bank" }, bank), { debit: 0, credit: 50 });
  const transfer = { amount: 75, from_account_id: "bank", to_account_id: "cash", direction: "TRANSFER", is_reversed: true };
  assert.deepEqual(sides(transfer, bank), { debit: 0, credit: 75 });
  assert.deepEqual(sides(transfer, till), { debit: 75, credit: 0 });
  const reversal = { ...transfer, from_account_id: "cash", to_account_id: "bank", reversal_of_transaction_id: "original" };
  assert.deepEqual(sides(reversal, bank), { debit: 75, credit: 0 });
  assert.deepEqual(sides(reversal, till), { debit: 0, credit: 75 });
  assert.equal(sides({ ...reversal, is_pending_refund: true }, bank), null);
  assert.deepEqual(sides({ amount: 20, from_account_id: "bank", to_account_id: "bank" }, bank), { debit: 20, credit: 20 });
});

test("unsupported ownership/types, missing IDs and invalid amounts never invent cash postings", () => {
  for (const account of [
    undefined, { ...bank, is_company_account: false }, { ...bank, is_company_account: undefined },
    ...["card", "upi", "other", "unknown", "Bank"].map(account_type => ({ ...bank, account_type })),
  ]) {
    assert.equal(cash.isOwnCashBankAccount(account), false);
    assert.equal(cash.accountCashSides({ amount: 10, to_account_id: "bank", payment_mode: "cash" }, account), null);
  }
  for (const transaction of [
    { amount: 10, direction: "INFLOW", to_account_name: "Business bank" },
    { amount: 10, from_account_id: "unrelated", to_account_id: "unknown" },
    ...[0, -10, NaN, Infinity].map(amount => ({ amount, to_account_id: "bank" })),
  ]) assert.equal(cash.accountCashSides(transaction, bank), null);
});

function harness(options = {}) {
  const states = [], effects = [], refs = [], requests = [], journalRequests = [], posted = [], createdAccounts = [], confirmations = [];
  const cashPosting = { enabled: false, status: null, busy: false, error: null, refresh: async () => null, ...options.cashPosting };
  let index = 0, pending = [];
  const react = { ...React,
    useState(initial) {
      const i = index++;
      if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
      return [states[i], value => { states[i] = typeof value === "function" ? value(states[i]) : value; }];
    },
    useMemo: fn => fn(),
    useRef(initial) {
      const i = index++;
      return refs[i] || (refs[i] = { current: initial });
    },
    useEffect(effect, deps) {
      const i = index++;
      if (!effects[i] || deps.some((value, j) => value !== effects[i][j])) {
        effects[i] = deps; pending.push(effect);
      }
    },
  };
  const tx = { id: "tx", amount: 50, from_account_id: "bank", to_account_id: "cash",
    transaction_date: "2026-11-27", direction: "TRANSFER", ...options.transaction };
  const accountList = [bank, till, { ...bank, id: "card", account_type: "card" }, { ...bank, id: "party", is_company_account: false }];
  const expenseComponent = () => null;
  const exports = load(["pages", "AccountsPage.tsx"], {
    react,
    "../features/generalLedger": { testGstCollectionsEnabled: () => !!options.gstCollection },
    "../features/accountCashView": cash,
    "../features/moneyAccounts": moneyAccounts,
    "../features/stores": { StoreSelect: () => null, useStores: () => ({ stores: [], stockStores: [], selectedId: "", selected: null, error: "" }) },
    "../features/cashLedger": {
      useCashTransactionStatus: () => cashPosting,
      CASH_BOOKS_OFF_NOTE: "The books are not switched on.",
      validateCashTransaction: (status, from, to, counterpart) => {
        if (!status.active || (from && to)) return {};
        if (!counterpart) throw new Error("Select a counterpart.");
        return { counterpart_ledger_account_id: counterpart };
      },
    },
    "../components/ExperimentalCashLedger": { ExperimentalCashLedger: () => null },
    "../components/ExperimentalExpenseLedger": { ExperimentalExpenseLedger: expenseComponent },
    "../features/drafts": { useDraftState: (_key, initial) => react.useState(initial) },
    "../features/auth": { useAuth: () => ({ user: { role: options.role || "admin" } }) },
    "../features/booksMode": { useBooksMode: () => ({ booksOn: !!cashPosting.status?.active, ledgerScreens: !!cashPosting.status?.active }) },
    "../features/deletions": { canDeleteTransactions: () => true },
    "../components/PaginatedTableBody": { PaginatedTableBody: () => null },
    "../components/CursorPagination": { CursorPagination: () => null },
    "../components/Notifications": { FloatingAlert: () => null },
    "../components/PortalHomeLink": { PortalHomeLink: () => null },
    "../components/DeleteTransactionDialog": { DeleteTransactionDialog: () => null },
    "../api": { api: {
      accounts: async () => ({ items: accountList }),
      createAccount: async payload => { createdAccounts.push(payload); },
      accountTransactions: async filters => { requests.push(filters); return { items: [tx], next_cursor: "next" }; },
      createAccountTransaction: async payload => {
        posted.push(payload);
        if (options.postError) throw new Error(options.postError);
      },
      accountTally: async () => ({ items: [], as_of: "2026-11-27", total_opening_balance: 0, total_inflow: 0, total_outflow: 0, total_current_balance: 0 }),
      periodLocks: async () => ({ items: [] }),
      accountAuditJournal: async filters => { journalRequests.push(filters); return { items: [], buckets: [] }; },
    } },
  }, options.expenseEnabled, { window: { confirm: message => { confirmations.push(message); return false; } } });
  const render = () => {
    index = 0;
    const tree = exports.AccountsPage();
    const queued = pending; pending = []; queued.forEach(effect => effect());
    return tree;
  };
  return { render, requests, journalRequests, posted, createdAccounts, cashPosting, expenseComponent, confirmations };
}
function all(node, predicate) {
  if (!node || typeof node !== "object") return [];
  return [...(predicate(node) ? [node] : []), ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate))];
}
const toggle = tree => all(tree, node => node.props?.["aria-describedby"] === "account-cash-view-note")[0];
const headers = tree => all(tree, node => node.type === "th").map(node => node.props.children);
const settle = () => new Promise(resolve => setImmediate(resolve));

test("test GST collection reversal confirms actual refund from the original account", async () => {
  const h = harness({ gstCollection: true, transaction: { source_type: "receivable_payment" } });
  h.render(); await settle();
  const reverse = all(h.render(), node => node.type === "button" && node.props.children === "Reverse")[0];
  assert.ok(reverse);
  await reverse.props.onClick();
  assert.match(h.confirmations[0], /only when the refund has actually been paid from that account/);
});

test("pending refund rows are labelled and not shown as cash movement", async () => {
  const h = harness({ transaction: { is_pending_refund: true, reversal_of_transaction_id: "original" } });
  h.render(); await settle();
  const tree = h.render();
  assert.ok(all(tree, node => node.props?.children === "Refund pending — no cash movement").length);
});

test("refund confirmation requires actual payment and cannot predate cancellation", async () => {
  const states = [], refs = [];
  const submitted = [], reportRequests = [];
  let index = 0, pending = [];
  const react = { ...React,
    useState(initial) {
      const i = index++;
      if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
      return [states[i], value => { states[i] = typeof value === "function" ? value(states[i]) : value; }];
    },
    useRef(initial) { const i = index++; return refs[i] || (refs[i] = { current: initial }); },
    useEffect(effect) { index++; if (!pending.length) pending.push(effect); },
  };
  const item = { id: "refund", status: "PENDING", direction: "PAY_CUSTOMER", document_type: "invoice",
    amount: 10, reversal_date: "2026-01-02", original_account_id: "bank" };
  const page = load(["pages", "RefundSettlementsPage.tsx"], {
    react,
    "../components/CursorPagination": { CursorPagination: () => null },
    "../components/HistoryDateFilter": { ALL_DATES: {}, HistoryDateFilter: () => null },
    "../components/Notifications": { FloatingAlert: () => null },
    "../components/PortalHomeLink": { PortalHomeLink: () => null },
    "../api": { api: {
      refunds: async () => ({ items: [item], summary: null }),
      accounts: async () => ({ items: [bank] }),
      settleRefund: async (...args) => { submitted.push(args); },
      refundSummaryAsOf: async asOf => {
        reportRequests.push(asOf);
        return { as_of: asOf, customer_amount: 10, customer_count: 1, vendor_amount: 0, vendor_count: 0,
          excluded_invalid_count: 1, limitation: "Not a general-ledger balance." };
      },
    } },
    "../features/cancellation": { refundDirectionLabel: () => "Pay customer" },
  });
  const render = () => {
    index = 0;
    const tree = page.RefundSettlementsPage();
    const effects = pending; pending = []; effects.forEach(effect => effect());
    return tree;
  };
  render(); await settle();
  let tree = render();
  const reportDate = all(tree, node => node.type === "input" && node.props.type === "date")[0];
  reportDate.props.onChange({ target: { value: "2026-01-02" } });
  tree = render();
  await all(tree, node => node.type === "form")[0].props.onSubmit({ preventDefault() {} });
  await settle();
  tree = render();
  assert.deepEqual(reportRequests, ["2026-01-02"]);
  assert.ok(all(tree, node => node.props?.children === "Not a general-ledger balance.").length);
  assert.ok(all(tree, node => node.props?.role === "alert").length);
  assert.ok(all(tree, node => node.type === "th" && node.props.children === "Cancelled on").length);
  all(tree, node => node.type === "button" && node.props.children === "Settle / change account")[0].props.onClick();
  tree = render();
  const dateInput = all(tree, node => node.type === "input" && node.props.type === "date" && node.props.min)[0];
  assert.equal(dateInput.props.min, "2026-01-02");
  let form = all(tree, node => node.type === "form" && node.props.className === "ops-form refund-settle-form")[0];
  assert.equal(all(tree, node => node.type === "button" && node.props.children === "Confirm settled")[0].props.disabled, true);
  await form.props.onSubmit({ preventDefault() {} });
  assert.equal(submitted.length, 0);
  all(tree, node => node.type === "input" && node.props.type === "checkbox")[0]
    .props.onChange({ target: { checked: true } });
  tree = render();
  assert.equal(all(tree, node => node.type === "button" && node.props.children === "Confirm settled")[0].props.disabled, false);
  form = all(tree, node => node.type === "form" && node.props.className === "ops-form refund-settle-form")[0];
  await form.props.onSubmit({ preventDefault() {} });
  assert.equal(submitted.length, 1);
  assert.equal(submitted[0][0], "refund");
  tree = render();
  all(tree, node => node.type === "button" && node.props.children === "Settle / change account")[0].props.onClick();
  tree = render();
  assert.equal(all(tree, node => node.type === "input" && node.props.type === "checkbox")[0].props.checked, false);
});

test("journal offers and requests quarterly, financial half-yearly and financial-year views", async () => {
  const h = harness();
  h.render(); await settle();
  for (const period of ["quarterly", "half_yearly", "financial_yearly"]) {
    let tree = h.render();
    const select = all(tree, node => node.type === "select" &&
      all(node, child => child.type === "option" && child.props.value === period).length)[0];
    assert.ok(select);
    select.props.onChange({ target: { value: period } });
    tree = h.render();
    all(tree, node => node.type === "button" && node.props.children === "Apply")[1].props.onClick();
    h.render(); await settle();
    assert.equal(h.journalRequests.at(-1).period, period);
  }
});

test("optional page view requires an applied eligible account and leaves existing actions and pagination available", async () => {
  const h = harness();
  h.render(); await settle();
  let tree = h.render();
  assert.equal(toggle(tree).props.disabled, true);
  assert.equal(headers(tree).includes("Debit (money in)"), false);
  const select = value => {
    all(h.render(), node => node.props?.["aria-label"] === "Transaction account")[0].props.onChange({ target: { value } });
  };
  const apply = async () => {
    all(h.render(), node => node.type === "button" && node.props.children === "Apply")[0].props.onClick();
    h.render(); await settle(); return h.render();
  };
  select("bank");
  assert.equal(toggle(h.render()).props.disabled, true);
  tree = await apply();
  assert.equal(h.requests.at(-1).account_id, "bank");
  assert.equal(toggle(tree).props.disabled, false);
  toggle(tree).props.onChange({ target: { checked: true } });
  tree = h.render();
  assert.ok(headers(tree).includes("Debit (money in)"));
  const row = all(tree, node => node.type === "tr" &&
    React.Children.toArray(node.props.children)[0]?.props?.children === "2026-11-27")[0];
  const cells = all(row, node => node.type === "td");
  assert.equal(cells[6].props.children, "-");
  assert.equal(cells[7].props.children, "50.00");
  assert.ok(all(row, node => node.type === "button" && node.props.children === "Reverse").length);
  assert.ok(all(row, node => node.type === "button" && node.props.children === "Delete").length);
  assert.equal(all(tree, node => node.type === "button" && node.props.children === "Export CSV").length, 2);
  assert.ok(all(tree, node => node.props?.hasNext === true).length);
  for (const accountId of ["card", "party", ""]) {
    select(accountId); tree = await apply();
    assert.equal(toggle(tree).props.disabled, true);
    assert.equal(headers(tree).includes("Debit (money in)"), false);
  }
});

function field(tree, title, element = "input") {
  const label = all(tree, node => node.type === "label" &&
    React.Children.toArray(node.props.children)[0]?.trim?.() === title)[0];
  return label && all(label, node => node.type === element)[0];
}
function transactionForm(tree) {
  return all(tree, node => node.type === "form" &&
    all(node, child => child.type === "button" && child.props.children === "Save Transaction").length)[0];
}
async function fillTransaction(h, from = "bank", to = "") {
  h.render(); await settle();
  field(h.render(), "From Account", "select").props.onChange({ target: { value: from } });
  field(h.render(), "To Account", "select").props.onChange({ target: { value: to } });
  field(h.render(), "Amount").props.onChange({ target: { value: "25" } });
}

test("company-account designation is explicit and limited to the experimental administrator UI", async () => {
  const designation = tree => all(tree, node => node.type === "label" &&
    React.Children.toArray(node.props.children).some(child => typeof child === "string" &&
      child.includes("Designate this as the company account")))[0];
  for (const options of [{}, { expenseEnabled: true, role: "staff", cashPosting: { enabled: true } }]) {
    const h = harness(options);
    h.render(); await settle();
    assert.equal(designation(h.render()), undefined);
  }
  const h = harness({ expenseEnabled: true, cashPosting: { enabled: true } });
  h.render(); await settle();
  field(h.render(), "Nickname").props.onChange({ target: { value: "New company bank" } });
  field(h.render(), "What kind of account is this?", "select").props.onChange({ target: { value: "company_bank" } });
  all(designation(h.render()), node => node.type === "input")[0].props.onChange({ target: { checked: true } });
  const form = all(h.render(), node => node.type === "form" &&
    all(node, child => child.type === "button" && child.props.children === "Create Account").length)[0];
  await form.props.onSubmit({ preventDefault() {} });
  assert.equal(h.createdAccounts.length, 1);
  assert.equal(h.createdAccounts[0].is_company_account, true);
  assert.equal(h.createdAccounts[0].opening_balance, 0);
  assert.equal(h.createdAccounts[0].account_type, "bank");
  assert.equal(h.createdAccounts[0].store_id, null);
});

test("cash GL flag off preserves original transaction payload and makes no status calls", async () => {
  let refreshed = 0;
  const h = harness({ cashPosting: { refresh: async () => { refreshed++; } } });
  await fillTransaction(h);
  assert.equal(field(h.render(), "What was this money for?", "select"), undefined);
  await transactionForm(h.render()).props.onSubmit({ preventDefault() {} });
  assert.equal(refreshed, 0);
  assert.equal(h.posted.length, 1);
  assert.equal(h.posted[0].amount, 25);
  assert.equal("counterpart_ledger_account_id" in h.posted[0], false);
});

test("active staff can select a counterpart without administrator configuration; transfers omit it", async () => {
  const status = { active: true, counterparts: [{ id: "expense", code: "500", name: "Rent", account_type: "expense" }] };
  const h = harness({ role: "staff", cashPosting: { enabled: true, status, refresh: async () => status } });
  await fillTransaction(h);
  let tree = h.render();
  assert.equal(all(tree, node => node.props?.scope !== undefined).length, 0);
  assert.ok(field(tree, "What was this money for?", "select"));
  await transactionForm(tree).props.onSubmit({ preventDefault() {} });
  assert.equal(h.posted.length, 0);
  field(h.render(), "What was this money for?", "select").props.onChange({ target: { value: "expense" } });
  await transactionForm(h.render()).props.onSubmit({ preventDefault() {} });
  assert.equal(h.posted[0].counterpart_ledger_account_id, "expense");
  field(h.render(), "From Account", "select").props.onChange({ target: { value: "bank" } });
  field(h.render(), "To Account", "select").props.onChange({ target: { value: "cash" } });
  field(h.render(), "Amount").props.onChange({ target: { value: "10" } });
  tree = h.render();
  assert.equal(field(tree, "What was this money for?", "select"), undefined);
  await transactionForm(tree).props.onSubmit({ preventDefault() {} });
  assert.equal("counterpart_ledger_account_id" in h.posted[1], false);
});

test("unknown activation or failed status refresh blocks posting instead of assuming inactive", async () => {
  const h = harness({ role: "staff", cashPosting: {
    enabled: true, error: "Status service unavailable", refresh: async () => { throw new Error("Status service unavailable"); },
  } });
  await fillTransaction(h);
  const tree = h.render();
  assert.equal(all(transactionForm(tree), node => node.type === "button")[0].props.disabled, true);
  assert.ok(all(tree, node => node.props?.role === "alert" && node.props.children === "Status service unavailable").length);
  await transactionForm(tree).props.onSubmit({ preventDefault() {} });
  assert.equal(h.posted.length, 0);
});

test("backend posting errors are visible and preserve the entered transaction for correction", async () => {
  const status = { active: true, counterparts: [{ id: "expense", code: "500", name: "Rent", account_type: "expense" }] };
  const h = harness({ role: "staff", postError: "Account is missing a cash ledger mapping",
    cashPosting: { enabled: true, status, refresh: async () => status } });
  await fillTransaction(h);
  field(h.render(), "What was this money for?", "select").props.onChange({ target: { value: "expense" } });
  await transactionForm(h.render()).props.onSubmit({ preventDefault() {} });
  const tree = h.render();
  assert.ok(all(tree, node => node.props?.children === "Account is missing a cash ledger mapping").length);
  assert.equal(field(tree, "Amount").props.value, "25");
  assert.equal(field(tree, "What was this money for?", "select").props.value, "expense");
});
