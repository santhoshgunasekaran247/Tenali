const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

function harness() {
  const states = [], refs = [], effects = [], requests = [];
  let index = 0, pending = [], draft = null, posting = false, firstAttempt = true, changes = 0;
  let confirmResult = true, confirmation = "";
  const react = { ...React,
    useState(initial) {
      const i = index++;
      if (!(i in states)) states[i] = initial;
      return [states[i], value => { states[i] = typeof value === "function" ? value(states[i]) : value; }];
    },
    useRef(initial) {
      const i = index++;
      return refs[i] || (refs[i] = { current: initial });
    },
    useEffect(effect, deps) {
      const i = index++;
      if (!effects[i] || deps.some((value, j) => value !== effects[i].deps[j])) {
        pending.push(() => { effects[i]?.cleanup?.(); effects[i] = { deps, cleanup: effect() }; });
      }
    },
  };
  const response = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
  const tenantFetch = async (url, options = {}) => {
    requests.push({ url, options });
    if (url.endsWith("/drafts") && options.method === "POST") {
      const body = JSON.parse(options.body);
      draft ||= { ...body, id: "draft", transaction_id: null, voucher_id: null, reversed: false };
      if (firstAttempt) { firstAttempt = false; return response({ detail: "Response interrupted" }, 503); }
      return response(draft);
    }
    if (url.endsWith("/drafts/draft/post")) {
      draft = { ...draft, transaction_id: "transaction", voucher_id: "voucher" };
      return response({ transaction_id: "transaction", voucher_id: "voucher" });
    }
    if (url.endsWith("/drafts")) return response({ items: draft ? [draft] : [], next_cursor: null });
    return response({ posting_available: posting, category_reviews: [],
      category_approvals: [{ category: "Rent", ledger_account_id: "rent", review_id: "review" }] });
  };
  const source = readFileSync(path.join(__dirname, "..", "src", "components", "ExperimentalExpenseLedger.tsx"), "utf8");
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  const overrides = {
    react,
    "../features/tenantTransport": { tenantFetch },
    "../features/generalLedger": { ledgerRequest: async () => [{ id: "rent", name: "Rent", code: "500",
      is_active: true, account_type: "expense" }] },
    "../features/cashLedger": { cashLedgerRequest: async () => ({ active: true, mappings: [{ account_id: "bank" }] }) },
  };
  vm.runInNewContext(code, { exports, Error, crypto: { randomUUID: () => "stable-draft-key" },
    window: { confirm: message => { confirmation = message; return confirmResult; } },
    require: name => overrides[name] || require(name) });
  const accounts = [{ id: "bank", nickname: "Bank", is_company_account: true, is_active: true,
    party_id: null, opening_balance: 0, account_type: "bank" }];
  return {
    requests, enablePosting: () => { posting = true; }, get changes() { return changes; },
    rejectConfirmation: () => { confirmResult = false; }, acceptConfirmation: () => { confirmResult = true; },
    get confirmation() { return confirmation; },
    render() {
      index = 0;
      const tree = exports.ExperimentalExpenseLedger({ accounts, scope: "tenant:admin", onChanged: async () => { changes++; } });
      const queue = pending; pending = []; queue.forEach(effect => effect());
      return tree;
    },
  };
}
const settle = () => new Promise(resolve => setImmediate(resolve));
const all = (node, predicate) => {
  if (!node || typeof node !== "object") return [];
  return [...(predicate(node) ? [node] : []),
    ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate))];
};
const button = (tree, title) => all(tree, node => node.type === "button" && node.props.children === title)[0];
const field = (tree, title, type = "input") => {
  const label = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0] === title)[0];
  return label && all(label, node => node.type === type)[0];
};
const set = (h, title, value, type) => field(h.render(), title, type).props.onChange({ target: { value } });

test("interrupted draft retries reuse the key, recover from the list, and post only when enabled", async () => {
  const h = harness();
  h.render(); await settle();
  set(h, "Approved category", "Rent", "select");
  set(h, "Company cash/bank account", "bank", "select");
  set(h, "Amount", "10.50");
  set(h, "Expense date", "2026-01-02");
  set(h, "Description", "Rent");
  let tree = h.render();
  const checkbox = all(tree, node => node.type === "input" && node.props.type === "checkbox")[0];
  checkbox.props.onChange({ target: { checked: true } });
  tree = h.render();
  const draftForm = all(tree, node => node.type === "form" && button(node, "Save draft for review"))[0];
  draftForm.props.onSubmit({ preventDefault() {} });
  await settle();
  assert.match(all(h.render(), node => node.props?.role === "alert")[0].props.children, /interrupted/);
  button(h.render(), "Refresh").props.onClick();
  await settle();
  tree = h.render();
  assert.equal(button(tree, "Post reviewed expense").props.disabled, true);
  all(tree, node => node.type === "form" && button(node, "Save draft for review"))[0].props.onSubmit({ preventDefault() {} });
  await settle();
  const submissions = h.requests.filter(request => request.url.endsWith("/drafts") && request.options.method === "POST");
  assert.equal(submissions.length, 2);
  assert.equal(JSON.parse(submissions[0].options.body).idempotency_key, "stable-draft-key");
  assert.equal(JSON.parse(submissions[1].options.body).idempotency_key, "stable-draft-key");
  assert.equal(JSON.parse(submissions[1].options.body).zero_tax_confirmation, "ZERO TAX");
  h.enablePosting();
  button(h.render(), "Refresh").props.onClick();
  await settle();
  h.rejectConfirmation();
  button(h.render(), "Post reviewed expense").props.onClick();
  assert.match(h.confirmation, /Category: Rent/);
  assert.match(h.confirmation, /Expense ledger: 500 — Rent/);
  assert.match(h.confirmation, /Pay from: Bank/);
  assert.equal(h.requests.filter(request => request.url.endsWith("/drafts/draft/post")).length, 0);
  h.acceptConfirmation();
  button(h.render(), "Post reviewed expense").props.onClick();
  await settle();
  tree = h.render();
  assert.equal(button(tree, "Post reviewed expense"), undefined);
  assert.equal(h.requests.filter(request => request.url.endsWith("/drafts/draft/post")).length, 1);
  assert.equal(h.changes, 1);
});
