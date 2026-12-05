const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

const ids = {
  company: "11111111-1111-4111-8111-111111111111",
  actor: "22222222-2222-4222-8222-222222222222",
  invoice: "33333333-3333-4333-8333-333333333333",
  review: "44444444-4444-4444-8444-444444444444",
  mapping: "55555555-5555-4555-8555-555555555555",
  liability: "66666666-6666-4666-8666-666666666666",
  bank: "77777777-7777-4777-8777-777777777777",
  obligation: "88888888-8888-4888-8888-888888888888",
  payment: "99999999-9999-4999-8999-999999999999",
  voucher: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  payout: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  transaction: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
  payoutVoucher: "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
  secondReview: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
  taxLedger: "ffffffff-ffff-4fff-8fff-ffffffffffff",
  inactiveLedger: "abcdabcd-abcd-4abc-8abc-abcdabcdabcd",
  partial: "12121212-1212-4121-8121-121212121212",
  partialRequest: "34343434-3434-4343-8343-343434343434",
};
const review = { id: ids.review, company_id: ids.company, sales_mapping_id: ids.mapping,
  liability_account_id: ids.liability, reviewed_by: ids.actor, notes: "Reviewed",
  state: "review_only", created_at: "2026-01-01T00:00:00Z" };
const obligation = { id: ids.obligation, invoice_id: ids.invoice, payment_id: ids.payment,
  amount: "123456789012.34", cancellation_date: "2026-01-01", obligation_voucher_id: ids.voucher,
  payout_id: null, paid_on: null, account_id: null, transaction_id: null, payout_voucher_id: null,
  payment_mode: null, reference: null, notes: null, paid_by: null,
  partial_paid: "0.00", outstanding: "123456789012.34", partial_count: 0 };
const mapping = { id: ids.mapping, company_id: ids.company, receivable_account_id: ids.bank,
  revenue_account_id: ids.invoice, cgst_account_id: ids.taxLedger, sgst_account_id: null, igst_account_id: null,
  reviewed_by: ids.actor, notes: "Sales mapping", state: "review_only", created_at: "2026-01-01T00:00:00Z" };
const ledgerChoices = [
  { id: ids.liability, code: "R", name: "Refund liability", account_type: "liability", is_active: true },
  { id: ids.taxLedger, code: "T", name: "GST liability", account_type: "liability", is_active: true },
  { id: ids.inactiveLedger, code: "I", name: "Old liability", account_type: "liability", is_active: false },
];
const response = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
const tick = () => new Promise(resolve => setImmediate(resolve));
const all = (node, predicate) => {
  if (!node || typeof node !== "object") return [];
  return [...(predicate(node) ? [node] : []),
    ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate))];
};
const button = (tree, title) => all(tree, node => node.type === "button" && node.props.children === title)[0];
const field = (tree, label, type) => {
  const found = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0] === label)[0];
  return found && all(found, node => node.type === type)[0];
};
const form = (tree, title) => all(tree, node => node.type === "form" && button(node, title))[0];
const check = (tree, title) => all(tree, node => node.type === "label" &&
  React.Children.toArray(node.props.children).some(child => typeof child === "string" && child.includes(title)))
  .flatMap(node => all(node, child => child.type === "input" && child.props.type === "checkbox"))[0];
const change = (input, value) => input.props.onChange({ target: { value } });

function hooks() {
  const states = [], refs = [], effects = [];
  let index = 0, pending = [];
  return {
    react: { ...React,
      useState(initial) {
        const i = index++;
        if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
        return [states[i], value => { states[i] = typeof value === "function" ? value(states[i]) : value; }];
      },
      useRef(initial) { const i = index++; return refs[i] || (refs[i] = { current: initial }); },
      useEffect(effect, deps) {
        const i = index++;
        if (!effects[i] || deps.some((value, j) => value !== effects[i].deps[j])) {
          pending.push(() => { effects[i]?.cleanup?.(); effects[i] = { deps, cleanup: effect() }; });
        }
      },
    },
    render(fn) { index = 0; const element = fn(); const queued = pending; pending = []; queued.forEach(fn => fn()); return element; },
  };
}
function storage() {
  const entries = new Map();
  return { entries, getItem: key => entries.get(key) ?? null,
    setItem: (key, value) => entries.set(key, value), removeItem: key => entries.delete(key) };
}
function setup({ enabled = true, role = "owner", saved = storage(), fail = false, badResponse = false,
  failReviewAfterCommit = false, model = { reviews: [review] }, onLedgerChange, events = [],
  mappingFailure = false, deferredPost, partialEnabled = false, partialFailAfterCommit = false, badSummary = false } = {}) {
  const h = hooks(), requests = [], changes = { fail, badResponse, paid: false, failReviewAfterCommit, partialFailAfterCommit };
  model.partials = model.partials || [];
  const money = units => `${units / 100n}.${String(units % 100n).padStart(2, "0")}`;
  const api = {
    accounts: async () => ({ items: [{ id: ids.bank, company_id: ids.company, nickname: "Bank",
      account_type: "bank", is_active: true, party_id: null, opening_balance: 0 }] }),
    invoices: async () => ({ items: [{ id: ids.invoice, company_id: ids.company, invoice_number: "INV-1",
      status: "POSTED", test_sales_gst_voucher_id: ids.voucher }], next_cursor: null }),
  };
  const fetch = async (url, options) => {
    requests.push({ url, options });
    if (options?.method === "POST") {
      events.push("post");
      if (deferredPost) return deferredPost;
      if (changes.fail) { changes.fail = false; throw new Error("Network interrupted"); }
      if (changes.badResponse) return response({ invalid: true });
      if (url.endsWith("/partial-payouts")) {
        const payload = JSON.parse(options.body);
        const existing = model.partials.find(item => item.request_id === payload.request_id);
        if (existing) return response({ obligation_id: ids.obligation, request_id: payload.request_id,
          amount: existing.amount, payout_id: existing.id, transaction_id: existing.transaction_id,
          voucher_id: existing.voucher_id, replayed: true });
        const item = { ...payload, id: ids.partial, obligation_id: ids.obligation, transaction_id: ids.transaction,
          voucher_id: ids.payoutVoucher, paid_by: ids.actor };
        model.partials.push(item);
        if (changes.partialFailAfterCommit) {
          changes.partialFailAfterCommit = false;
          throw new Error("Network interrupted after commit");
        }
        return response({ obligation_id: ids.obligation, request_id: payload.request_id, amount: payload.amount,
          payout_id: ids.partial, transaction_id: ids.transaction, voucher_id: ids.payoutVoucher, replayed: false });
      }
      if (url.endsWith("/test-gst-refund-liability-reviews")) {
        const payload = JSON.parse(options.body);
        const created = { ...review, ...payload, id: ids.secondReview };
        model.reviews.push(created);
        if (changes.failReviewAfterCommit) {
          changes.failReviewAfterCommit = false;
          throw new Error("Network interrupted after commit");
        }
        return response(created, 201);
      }
      if (url.endsWith("/settle")) {
        changes.paid = true;
        return response({ obligation_id: ids.obligation, payout_id: ids.payout, transaction_id: ids.transaction, voucher_id: ids.payoutVoucher, replayed: true });
      }
      return response({ invoice_id: ids.invoice, obligations: [{ obligation_id: ids.obligation,
        payment_id: ids.payment, amount: "123456789012.34", replayed: true }] });
    }
    if (url.endsWith("/test-gst-refund-liability-reviews")) return response({ items: model.reviews });
    if (url.endsWith("/test-sales-gst-mapping-reviews"))
      return mappingFailure ? response({ detail: "Mapping review is unavailable" }, 404) : response({ items: [mapping] });
    if (url.endsWith("/accounts")) return response(ledgerChoices);
    if (url.endsWith("/partial-payouts")) return response({ obligation_id: ids.obligation, has_more: false, items: model.partials });
    if (url.includes("/test-gst-refund-liability-summary?")) return response({
      as_of: new URLSearchParams(url.split("?")[1]).get("as_of"), obligation_count: 2, pending_count: 2,
      obligations: "2000000000000.00", paid: "0.01", outstanding: badSummary ? "0.00" : "1999999999999.99",
      limitation: "Test refunds only; not a historical snapshot.",
    });
    const paid = model.partials.reduce((sum, item) => sum + BigInt(item.amount.replace(".", "")), 0n);
    const summary = { ...obligation, partial_count: model.partials.length, partial_paid: money(paid),
      outstanding: money(12345678901234n - paid) };
    return response({ items: [changes.paid ? { ...obligation, payout_id: ids.payout, account_id: ids.bank,
      transaction_id: ids.transaction, payout_voucher_id: ids.payoutVoucher, paid_on: "2026-01-03",
      payment_mode: "bank", reference: "UTR-1", notes: "Paid externally", paid_by: ids.actor, outstanding: "0.00" } : summary] });
  };
  const source = readFileSync(path.join(__dirname, "..", "src", "components", "TestGstRefunds.tsx"), "utf8")
    .replaceAll("import.meta.env.VITE_TEST_GST_REFUNDS_ENABLED", JSON.stringify(enabled ? "true" : ""))
    .replaceAll("import.meta.env.VITE_TEST_GST_PARTIAL_REFUNDS_ENABLED", JSON.stringify(partialEnabled ? "true" : ""));
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX } }).outputText;
  const exports = {};
  const overrides = { react: h.react, "../api": { api }, "../features/auth": {
    useAuth: () => ({ user: { company_id: ids.company, user_id: ids.actor, role } }),
  }, "../features/tenantTransport": { tenantFetch: fetch } };
  vm.runInNewContext(compiled, { exports, Date, JSON, Set, Error, sessionStorage: saved,
    window: { confirm: () => true, crypto: { randomUUID: () => ids.partialRequest } },
    require: name => overrides[name] || require(name) });
  const wrapper = () => h.render(() => exports.TestGstRefunds({ onLedgerChange }));
  const render = () => {
    const root = wrapper();
    return root ? h.render(() => root.type(root.props)) : null;
  };
  return { render, wrapper, exports, requests, changes, saved, events };
}

test("separate feature flag and administrator gating prevent all workflow requests", async () => {
  for (const options of [{ enabled: false }, { role: "staff" }, { role: "viewer" }]) {
    const h = setup(options);
    assert.equal(h.render(), null);
    await tick();
    assert.equal(h.requests.length, 0);
  }
});

test("dated liability summary validates aggregate totals and clears on uncertain posting", async () => {
  const h = setup({ fail: true }); h.render(); await tick();
  change(field(h.render(), "Liability summary date", "input"), "2026-01-03");
  button(h.render(), "Show test refund liability summary").props.onClick(); await tick();
  assert.ok(all(h.render(), node => node.props?.role === "status").length);
  change(field(h.render(), "Recent GST invoice", "select"), ids.invoice);
  change(field(h.render(), "Reviewed refund liability", "select"), ids.review);
  change(field(h.render(), "Cancellation reason", "input"), "Cancel");
  check(h.render(), "creates obligations").props.onChange({ target: { checked: true } });
  form(h.render(), "Create refund obligations").props.onSubmit({ preventDefault() {} });
  await tick();
  assert.equal(all(h.render(), node => node.props?.role === "status").length, 0);

  const invalid = setup({ badSummary: true }); invalid.render(); await tick();
  button(invalid.render(), "Show test refund liability summary").props.onClick(); await tick();
  assert.equal(all(invalid.render(), node => node.props?.role === "status").length, 0);
  assert.ok(all(invalid.render(), node => node.props?.role === "alert").length);
});

test("responses require tenant evidence, complete payout links and exact decimal strings", () => {
  const { exports: x } = setup();
  assert.equal(x.parseRefundObligations({ items: [obligation] })[0].amount, "123456789012.34");
  assert.throws(() => x.parseRefundObligations({ items: [{ ...obligation, amount: 123456789012.34 }] }));
  assert.throws(() => x.parseRefundObligations({ items: [{ ...obligation, payout_id: ids.payout }] }));
  assert.throws(() => x.parseRefundReviews({ items: [{ ...review, company_id: ids.actor }] }, ids.company));
  assert.equal(x.parseRefundPending({ kind: "payout", id: ids.obligation, payload: {} }), null);
  assert.throws(() => x.validateRefundResult({ invoice_id: ids.invoice, obligations: [{
    obligation_id: ids.obligation, payment_id: ids.payment, amount: 1.2, replayed: false,
  }] }, { kind: "cancel", id: ids.invoice }));
  assert.throws(() => x.validateRefundResult({ obligation_id: ids.payment, payout_id: ids.payout,
    transaction_id: ids.transaction, voucher_id: ids.payoutVoucher, replayed: false },
  { kind: "payout", id: ids.obligation }));
  assert.throws(() => x.parseRefundReviewChoices({ items: [{ ...mapping, company_id: ids.actor }] }, ledgerChoices, ids.company));
  assert.throws(() => x.parseRefundReviewChoices({ items: [mapping] }, [{ ...ledgerChoices[0], is_active: "yes" }], ids.company));
  assert.throws(() => x.parseRefundObligations({ items: [{ ...obligation, partial_count: 1,
    partial_paid: "0.01", outstanding: "123456789012.34" }] }));
  assert.throws(() => x.parsePartialPayouts({ obligation_id: ids.obligation, has_more: false, items: [{
    id: ids.partial, obligation_id: ids.obligation, amount: 0.01,
  }] }, ids.obligation));
});

function fillPartial(h, value = "10.00") {
  button(h.render(), "Record partial payout").props.onClick();
  change(field(h.render(), "Exact partial amount (two decimal places)", "input"), value);
  change(field(h.render(), "Paid from mapped cash/bank account", "select"), ids.bank);
  change(field(h.render(), "Actual payment date", "input"), "2026-01-03");
  change(field(h.render(), "Payment mode", "input"), "bank");
  change(field(h.render(), "Payment reference", "input"), "UTR-1");
  change(field(h.render(), "Payment notes", "textarea"), "Paid externally");
  check(h.render(), "exact partial amount actually moved").props.onChange({ target: { checked: true } });
}

test("partial payouts are separately default-off and exact amounts are validated without floats", async () => {
  const off = setup();
  off.render(); await tick();
  assert.equal(button(off.render(), "Record partial payout"), undefined);
  const h = setup({ partialEnabled: true });
  h.render(); await tick(); fillPartial(h, "0.001");
  let tree = h.render();
  assert.equal(button(form(tree, "Record partial payout"), "Record partial payout").props.disabled, true);
  for (const invalid of ["0.00", "1e2", "123456789012.35"]) {
    change(field(h.render(), "Exact partial amount (two decimal places)", "input"), invalid);
    check(h.render(), "exact partial amount actually moved").props.onChange({ target: { checked: true } });
    tree = h.render();
    assert.equal(button(form(tree, "Record partial payout"), "Record partial payout").props.disabled, true);
  }
  change(field(h.render(), "Exact partial amount (two decimal places)", "input"), "123456789012.34");
  check(h.render(), "exact partial amount actually moved").props.onChange({ target: { checked: true } });
  assert.equal(button(form(h.render(), "Record partial payout"), "Record partial payout").props.disabled, false);
});

test("uncertain partial payout retries the identical id and exact decimal, never paying twice", async () => {
  const events = [], h = setup({ partialEnabled: true, partialFailAfterCommit: true, events,
    onLedgerChange: () => events.push("invalidate") });
  h.render(); await tick(); fillPartial(h, "0.01");
  form(h.render(), "Record partial payout").props.onSubmit({ preventDefault() {} });
  await tick(); let tree = h.render();
  assert.equal(h.saved.entries.size, 1);
  const original = h.requests.filter(request => request.options?.method === "POST")[0];
  assert.equal(JSON.parse(original.options.body).amount, "0.01");
  assert.equal(JSON.parse(original.options.body).request_id, ids.partialRequest);
  assert.deepEqual(events, ["invalidate", "post", "invalidate"]);
  button(tree, "Refresh test refund evidence").props.onClick();
  await tick(); tree = h.render();
  assert.ok(button(tree, "View partial payout evidence"));
  button(tree, "View partial payout evidence").props.onClick();
  await tick(); tree = h.render();
  assert.ok(all(tree, node => node.type === "p" && JSON.stringify(node.props.children).includes(ids.partialRequest)).length);
  assert.equal(button(tree, "Record full payout"), undefined);
  button(tree, "Retry exact saved request").props.onClick();
  await tick(); await tick(); tree = h.render();
  const posts = h.requests.filter(request => request.options?.method === "POST");
  assert.equal(posts.length, 2);
  assert.equal(posts[1].options.body, original.options.body);
  assert.equal(h.saved.entries.size, 0);
  assert.deepEqual(events, ["invalidate", "post", "invalidate", "invalidate", "post", "invalidate"]);
  assert.ok(button(tree, "Record partial payout"));
  assert.equal(button(tree, "Record full payout"), undefined);
});

test("saved partial retry stays blocked when the separate web flag is off", async () => {
  const saved = storage(), first = setup({ saved, partialEnabled: true, partialFailAfterCommit: true });
  first.render(); await tick(); fillPartial(first, "2.00");
  form(first.render(), "Record partial payout").props.onSubmit({ preventDefault() {} });
  await tick();
  const second = setup({ saved, partialEnabled: false });
  second.render(); await tick();
  assert.equal(button(second.render(), "Retry exact saved request"), undefined);
  assert.equal(second.requests.some(request => request.options?.method === "POST"), false);
  assert.equal(saved.entries.size, 1);
});

function fillReview(h) {
  change(field(h.render(), "Existing sales GST mapping", "select"), ids.mapping);
  change(field(h.render(), "Active refund liability ledger", "select"), ids.liability);
  change(field(h.render(), "Liability review notes", "textarea"), "Independently reviewed selection");
  check(h.render(), "immutable review evidence only").props.onChange({ target: { checked: true } });
}

test("review creation requires explicit distinct active liability, mapping, notes and confirmation", async () => {
  const events = [], h = setup({ events, onLedgerChange: () => events.push("invalidate") });
  h.render(); await tick(); let tree = h.render();
  assert.equal(button(tree, "Save refund liability review").props.disabled, true);
  change(field(tree, "Existing sales GST mapping", "select"), ids.mapping);
  tree = h.render();
  assert.deepEqual(all(field(tree, "Active refund liability ledger", "select"), node => node.type === "option")
    .map(node => node.props.value), ["", ids.liability]);
  change(field(tree, "Active refund liability ledger", "select"), ids.liability);
  change(field(h.render(), "Liability review notes", "textarea"), " Independently reviewed selection ");
  assert.equal(button(h.render(), "Save refund liability review").props.disabled, true);
  check(h.render(), "immutable review evidence only").props.onChange({ target: { checked: true } });
  form(h.render(), "Save refund liability review").props.onSubmit({ preventDefault() {} });
  await tick(); await tick(); tree = h.render();
  const posts = h.requests.filter(request => request.options?.method === "POST");
  assert.equal(posts.length, 1);
  assert.match(posts[0].url, /test-gst-refund-liability-reviews$/);
  assert.deepEqual(JSON.parse(posts[0].options.body), { sales_mapping_id: ids.mapping,
    liability_account_id: ids.liability, notes: "Independently reviewed selection" });
  assert.deepEqual(events, ["post"]);
  assert.equal(h.saved.entries.size, 0);
  assert.ok(all(field(tree, "Reviewed refund liability", "select"), node =>
    node.type === "option" && node.props.value === ids.secondReview).length);
});

test("uncertain non-idempotent review cannot retry, including after reload", async () => {
  const saved = storage(), model = { reviews: [review] };
  const first = setup({ saved, model, failReviewAfterCommit: true });
  first.render(); await tick(); fillReview(first);
  form(first.render(), "Save refund liability review").props.onSubmit({ preventDefault() {} });
  await tick(); let tree = first.render();
  assert.equal(saved.entries.size, 1);
  assert.equal(button(tree, "Retry exact saved request"), undefined);
  assert.equal(button(tree, "Clear saved request after checking").props.disabled, true);
  assert.equal(button(tree, "Save refund liability review").props.disabled, true);
  const reloaded = setup({ saved, model });
  reloaded.render(); await tick(); tree = reloaded.render();
  assert.equal(button(tree, "Retry exact saved request"), undefined);
  assert.equal(button(tree, "Clear saved request after checking").props.disabled, true);
  assert.equal(reloaded.requests.some(request => request.options?.method === "POST"), false);
  button(tree, "Refresh test refund evidence").props.onClick();
  await tick(); tree = reloaded.render();
  assert.ok(all(tree, node => node.type === "td" && node.props.children === ids.secondReview).length);
  assert.equal(button(tree, "Clear saved request after checking").props.disabled, false);
  button(tree, "Clear saved request after checking").props.onClick();
  assert.equal(saved.entries.size, 0);
  assert.equal(reloaded.requests.some(request => request.options?.method === "POST"), false);
});

test("invalid review response stays uncertain and never offers a duplicate retry", async () => {
  const h = setup({ badResponse: true });
  h.render(); await tick(); fillReview(h);
  form(h.render(), "Save refund liability review").props.onSubmit({ preventDefault() {} });
  await tick(); const tree = h.render();
  assert.equal(h.saved.entries.size, 1);
  assert.equal(button(tree, "Retry exact saved request"), undefined);
  assert.equal(button(tree, "Clear saved request after checking").props.disabled, true);
});

test("disabled mapping review choices do not disable existing refund workflows", async () => {
  const h = setup({ mappingFailure: true });
  h.render(); await tick(); const tree = h.render();
  assert.equal(field(tree, "Existing sales GST mapping", "select"), undefined);
  assert.ok(field(tree, "Reviewed refund liability", "select"));
  assert.ok(button(tree, "Record full payout"));
});

test("cancellation invalidates ledger before and after each request including an uncertain retry", async () => {
  const events = [], h = setup({ fail: true, events, onLedgerChange: () => events.push("invalidate") });
  h.render(); await tick(); let tree = h.render();
  change(field(tree, "Recent GST invoice", "select"), ids.invoice);
  change(field(h.render(), "Reviewed refund liability", "select"), ids.review);
  change(field(h.render(), "Cancellation reason", "input"), "Cancel");
  check(h.render(), "creates obligations").props.onChange({ target: { checked: true } });
  form(h.render(), "Create refund obligations").props.onSubmit({ preventDefault() {} });
  await tick(); tree = h.render();
  assert.deepEqual(events, ["invalidate", "post", "invalidate"]);
  button(tree, "Retry exact saved request").props.onClick();
  await tick(); await tick();
  assert.deepEqual(events, ["invalidate", "post", "invalidate", "invalidate", "post", "invalidate"]);
});

test("payout invalidates ledger before and after an uncertain request", async () => {
  const events = [], h = setup({ fail: true, events, onLedgerChange: () => events.push("invalidate") });
  h.render(); await tick();
  button(h.render(), "Record full payout").props.onClick();
  change(field(h.render(), "Paid from mapped cash/bank account", "select"), ids.bank);
  change(field(h.render(), "Actual payment date", "input"), "2026-01-03");
  change(field(h.render(), "Payment mode", "input"), "bank");
  change(field(h.render(), "Payment reference", "input"), "UTR-1");
  change(field(h.render(), "Payment notes", "textarea"), "Paid externally");
  check(h.render(), "entire amount actually moved").props.onChange({ target: { checked: true } });
  form(h.render(), "Record full payout").props.onSubmit({ preventDefault() {} });
  await tick();
  assert.deepEqual(events, ["invalidate", "post", "invalidate"]);
  button(h.render(), "Retry exact saved request").props.onClick();
  await tick(); await tick();
  assert.deepEqual(events, ["invalidate", "post", "invalidate", "invalidate", "post", "invalidate"]);
});

test("ledger invalidates again when a posting completes after a report ran", async () => {
  const events = [];
  let resolvePost;
  const deferredPost = new Promise(resolve => { resolvePost = resolve; });
  const h = setup({ events, deferredPost, onLedgerChange: () => events.push("invalidate") });
  h.render(); await tick();
  change(field(h.render(), "Recent GST invoice", "select"), ids.invoice);
  change(field(h.render(), "Reviewed refund liability", "select"), ids.review);
  change(field(h.render(), "Cancellation reason", "input"), "Cancel");
  check(h.render(), "creates obligations").props.onChange({ target: { checked: true } });
  form(h.render(), "Create refund obligations").props.onSubmit({ preventDefault() {} });
  assert.deepEqual(events, ["invalidate", "post"]);
  events.push("report-ran");
  resolvePost(response({ invoice_id: ids.invoice, obligations: [{ obligation_id: ids.obligation,
    payment_id: ids.payment, amount: "123456789012.34", replayed: false }] }));
  await tick(); await tick();
  assert.deepEqual(events, ["invalidate", "post", "report-ran", "invalidate"]);
});

test("invalidation failures block posting or warn after an uncertain request", async () => {
  for (const failAt of [1, 2]) {
    let calls = 0;
    const h = setup({ fail: true, onLedgerChange: () => { if (++calls === failAt) throw new Error("failed"); } });
    h.render(); await tick();
    change(field(h.render(), "Recent GST invoice", "select"), ids.invoice);
    change(field(h.render(), "Reviewed refund liability", "select"), ids.review);
    change(field(h.render(), "Cancellation reason", "input"), "Cancel");
    check(h.render(), "creates obligations").props.onChange({ target: { checked: true } });
    form(h.render(), "Create refund obligations").props.onSubmit({ preventDefault() {} });
    await tick(); const tree = h.render();
    const messages = all(tree, node => node.props?.role === "alert").map(node => String(node.props.children)).join(" ");
    if (failAt === 1) {
      assert.equal(h.requests.some(request => request.options?.method === "POST"), false);
      assert.match(messages, /no posting request was sent/);
    } else {
      assert.equal(h.requests.filter(request => request.options?.method === "POST").length, 1);
      assert.match(messages, /Ledger reports could not be invalidated/);
      assert.match(messages, /Outcome may be unknown/);
    }
  }
});

test("uncertain cancellation locks fields and retries only the saved exact request", async () => {
  const h = setup({ fail: true });
  h.render(); await tick(); let tree = h.render();
  change(field(tree, "Recent GST invoice", "select"), ids.invoice);
  change(field(h.render(), "Reviewed refund liability", "select"), ids.review);
  change(field(h.render(), "Cancellation reason", "input"), "Cancel test service");
  check(h.render(), "creates obligations").props.onChange({ target: { checked: true } });
  form(h.render(), "Create refund obligations").props.onSubmit({ preventDefault() {} });
  await tick(); tree = h.render();
  assert.equal(h.saved.entries.size, 1);
  assert.equal(field(tree, "Cancellation reason", "input").props.disabled, true);
  assert.ok(button(tree, "Retry exact saved request"));
  const first = h.requests.filter(request => request.options?.method === "POST")[0];
  button(tree, "Retry exact saved request").props.onClick();
  await tick(); await tick(); tree = h.render();
  const posts = h.requests.filter(request => request.options?.method === "POST");
  assert.equal(posts.length, 2);
  assert.equal(posts[1].url, first.url);
  assert.equal(posts[1].options.body, first.options.body);
  assert.equal(h.saved.entries.size, 0);
  assert.equal(button(tree, "Retry exact saved request"), undefined);
});

test("uncertain payout survives remount and retries without changing amount or payment details", async () => {
  const saved = storage(), first = setup({ saved, fail: true });
  first.render(); await tick(); let tree = first.render();
  button(tree, "Record full payout").props.onClick(); tree = first.render();
  change(field(tree, "Paid from mapped cash/bank account", "select"), ids.bank);
  change(field(first.render(), "Actual payment date", "input"), "2026-01-03");
  change(field(first.render(), "Payment mode", "input"), "bank");
  change(field(first.render(), "Payment reference", "input"), "UTR-1");
  change(field(first.render(), "Payment notes", "textarea"), "Paid externally");
  check(first.render(), "entire amount actually moved").props.onChange({ target: { checked: true } });
  form(first.render(), "Record full payout").props.onSubmit({ preventDefault() {} });
  await tick();
  const original = first.requests.filter(request => request.options?.method === "POST")[0];
  assert.equal(saved.entries.size, 1);
  const reloaded = setup({ saved });
  reloaded.render(); await tick(); tree = reloaded.render();
  assert.ok(button(tree, "Retry exact saved request"));
  button(tree, "Retry exact saved request").props.onClick();
  await tick(); await tick();
  const retry = reloaded.requests.filter(request => request.options?.method === "POST")[0];
  assert.equal(retry.url, original.url);
  assert.equal(retry.options.body, original.options.body);
  assert.equal(saved.entries.size, 0);
  assert.equal(button(reloaded.render(), "Record full payout"), undefined);
});

test("invalid success response keeps the saved request and blocks a replacement", async () => {
  const h = setup({ badResponse: true });
  h.render(); await tick(); let tree = h.render();
  change(field(tree, "Recent GST invoice", "select"), ids.invoice);
  change(field(h.render(), "Reviewed refund liability", "select"), ids.review);
  change(field(h.render(), "Cancellation reason", "input"), "Cancel");
  check(h.render(), "creates obligations").props.onChange({ target: { checked: true } });
  form(h.render(), "Create refund obligations").props.onSubmit({ preventDefault() {} });
  await tick(); tree = h.render();
  assert.equal(h.saved.entries.size, 1);
  assert.ok(button(tree, "Retry exact saved request"));
  assert.equal(button(tree, "Create refund obligations").props.disabled, true);
});

test("invalid saved retry blocks all new posts until explicitly cleared", async () => {
  const saved = storage();
  saved.setItem(`tenali-test-gst-refund:${ids.company}:${ids.actor}`, '{"kind":"payout","id":"invalid"}');
  const h = setup({ saved });
  h.render(); await tick(); let tree = h.render();
  assert.equal(field(tree, "Cancellation reason", "input").props.disabled, true);
  assert.equal(button(tree, "Retry exact saved request"), undefined);
  assert.equal(h.requests.some(request => request.options?.method === "POST"), false);
  button(tree, "Clear saved request after checking").props.onClick();
  tree = h.render();
  assert.equal(saved.entries.size, 0);
  assert.equal(field(tree, "Cancellation reason", "input").props.disabled, false);
});

test("editing confirmed payout details requires a fresh attestation", async () => {
  const h = setup();
  h.render(); await tick(); let tree = h.render();
  button(tree, "Record full payout").props.onClick();
  change(field(h.render(), "Paid from mapped cash/bank account", "select"), ids.bank);
  change(field(h.render(), "Actual payment date", "input"), "2026-01-03");
  change(field(h.render(), "Payment mode", "input"), "bank");
  change(field(h.render(), "Payment reference", "input"), "UTR-1");
  change(field(h.render(), "Payment notes", "textarea"), "Paid externally");
  check(h.render(), "entire amount actually moved").props.onChange({ target: { checked: true } });
  assert.equal(form(h.render(), "Record full payout") && button(form(h.render(), "Record full payout"), "Record full payout").props.disabled, false);
  change(field(h.render(), "Payment reference", "input"), "UTR-2");
  tree = h.render();
  assert.equal(button(form(tree, "Record full payout"), "Record full payout").props.disabled, true);
  assert.equal(check(tree, "entire amount actually moved").props.checked, false);
});
