const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

const ids = {
  company: "11111111-1111-4111-8111-111111111111", actor: "22222222-2222-4222-8222-222222222222",
  purchase: "33333333-3333-4333-8333-333333333333", review: "44444444-4444-4444-8444-444444444444",
  asset: "55555555-5555-4555-8555-555555555555", receivable: "66666666-6666-4666-8666-666666666666",
  payment: "77777777-7777-4777-8777-777777777777", voucher: "88888888-8888-4888-8888-888888888888",
  bank: "99999999-9999-4999-8999-999999999999", receipt: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  transaction: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", receiptVoucher: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
};
const review = { id: ids.review, company_id: ids.company, purchase_id: ids.purchase,
  receivable_account_id: ids.asset, reviewed_by: ids.actor, notes: "Reviewed",
  state: "review_only", created_at: "2026-01-01T00:00:00Z" };
const receivable = { id: ids.receivable, purchase_id: ids.purchase, payment_id: ids.payment, amount: "123456789012.34",
  cancellation_date: "2026-01-03", voucher_id: ids.voucher, review_id: ids.review,
  receipt_id: null, received_on: null, account_id: null, transaction_id: null, receipt_voucher_id: null,
  payment_mode: null, reference: null, notes: null, received_by: null };
const tick = () => new Promise(resolve => setImmediate(resolve));
const all = (node, predicate) => !node || typeof node !== "object" ? [] : [
  ...(predicate(node) ? [node] : []), ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate)),
];
const button = (tree, title) => all(tree, node => node.type === "button" && node.props.children === title)[0];
const field = (tree, label, type) => {
  const found = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0] === label)[0];
  return found && all(found, node => node.type === type)[0];
};
const check = (tree, title) => all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)
  .some(child => typeof child === "string" && child.includes(title)))
  .flatMap(node => all(node, child => child.type === "input" && child.props.type === "checkbox"))[0];
const form = (tree, title) => all(tree, node => node.type === "form" && button(node, title))[0];

function hooks() {
  const states = [], refs = [], effects = [];
  let index = 0, pending = [];
  return {
    react: { ...React,
      useState(initial) { const i = index++; if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
        return [states[i], value => { states[i] = typeof value === "function" ? value(states[i]) : value; }]; },
      useRef(initial) { const i = index++; return refs[i] || (refs[i] = { current: initial }); },
      useEffect(effect, deps) { const i = index++; if (!effects[i] || deps.some((v, j) => v !== effects[i].deps[j]))
        pending.push(() => { effects[i]?.cleanup?.(); effects[i] = { deps, cleanup: effect() }; }); },
    },
    render(fn) { index = 0; const element = fn(); const queued = pending; pending = []; queued.forEach(fn => fn()); return element; },
  };
}
function setup({ enabled = true, role = "owner", uncertainReceipt = false, uncertainReview = false } = {}) {
  const h = hooks(), requests = [], events = [], entries = new Map(), state = { uncertainReceipt, uncertainReview };
  const saved = { getItem: key => entries.get(key) ?? null, setItem: (key, value) => entries.set(key, value),
    removeItem: key => entries.delete(key), entries };
  const response = body => ({ ok: true, status: 200, json: async () => body });
  const fetch = async (url, options) => {
    requests.push({ url, options });
    if (options?.method === "POST") {
      events.push("post");
      if (url.endsWith("/receive")) {
        if (state.uncertainReceipt) { state.uncertainReceipt = false; throw new Error("Lost response"); }
        return response({ receivable_id: ids.receivable, receipt_id: ids.receipt, transaction_id: ids.transaction,
          voucher_id: ids.receiptVoucher, replayed: true });
      }
      if (url.endsWith("/test-vendor-refund-receivable-reviews")) {
        if (state.uncertainReview) { state.uncertainReview = false; throw new Error("Lost response"); }
        return response(review);
      }
      return response({ purchase_id: ids.purchase, receivables: [{ receivable_id: ids.receivable,
        payment_id: ids.payment, amount: "123456789012.34", replayed: false }] });
    }
    return response({ items: url.endsWith("/test-vendor-refund-receivable-reviews") ? [review] : [receivable] });
  };
  const source = readFileSync(path.join(__dirname, "..", "src", "components", "TestVendorRefunds.tsx"), "utf8")
    .replaceAll("import.meta.env.VITE_TEST_VENDOR_REFUNDS_ENABLED", JSON.stringify(enabled ? "true" : ""));
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX } }).outputText;
  const exports = {};
  const overrides = { react: h.react, "../features/auth": {
    useAuth: () => ({ user: { company_id: ids.company, user_id: ids.actor, role } }),
  }, "../features/tenantTransport": { tenantFetch: fetch } };
  vm.runInNewContext(compiled, { exports, Date, JSON, Set, Error, sessionStorage: saved, window: { confirm: () => true },
    require: name => overrides[name] || require(name) });
  const wrapper = () => h.render(() => exports.TestVendorRefunds({ onLedgerChange: () => events.push("invalidate") }));
  const render = () => { const root = wrapper(); return root ? h.render(() => root.type(root.props)) : null; };
  return { wrapper, render, exports, requests, events, saved };
}

test("vendor workflow is separately default-off and administrator-only", () => {
  for (const options of [{ enabled: false }, { role: "staff" }]) {
    const h = setup(options);
    assert.equal(h.wrapper(), null);
    assert.equal(h.requests.length, 0);
  }
});

test("vendor evidence requires exact decimal strings and complete receipt linkage", () => {
  const h = setup();
  assert.equal(h.exports.parseVendorReceivables({ items: [receivable] })[0].amount, "123456789012.34");
  assert.throws(() => h.exports.parseVendorReceivables({ items: [{ ...receivable, amount: 40 }] }));
  assert.throws(() => h.exports.parseVendorReceivables({ items: [{ ...receivable, amount: "40.001" }] }));
  assert.throws(() => h.exports.parseVendorReceivables({ items: [{ ...receivable, receipt_id: ids.receipt }] }));
  assert.throws(() => h.exports.parseVendorReviews({ items: [{ ...review, company_id: ids.bank }] }, ids.company));
});

test("uncertain receipt retries identical saved payload and invalidates reports twice per attempt", async () => {
  const h = setup({ uncertainReceipt: true });
  h.render(); await tick(); let tree = h.render();
  button(tree, "Record whole receipt").props.onClick(); tree = h.render();
  for (const [label, value] of [["Mapped cash account ID ", ids.bank], ["Receipt date ", "2026-01-04"],
    ["Payment mode ", "bank"], ["Reference ", "ref"], ["Notes ", "received"]]) {
    field(tree, label, "input").props.onChange({ target: { value } }); tree = h.render();
  }
  check(tree, "full amount was actually received").props.onChange({ target: { checked: true } }); tree = h.render();
  form(tree, "Record actual receipt").props.onSubmit({ preventDefault() {} });
  await tick(); tree = h.render();
  assert.equal(h.saved.entries.size, 1);
  assert.match(JSON.stringify(tree), /Outcome may be unknown/);
  button(tree, "Retry exact saved request").props.onClick();
  await tick(); h.render();
  const posts = h.requests.filter(r => r.options?.method === "POST");
  assert.equal(posts.length, 2);
  assert.equal(posts[0].options.body, posts[1].options.body);
  assert.equal(h.saved.entries.size, 0);
  assert.deepEqual(h.events, ["invalidate", "post", "invalidate", "invalidate", "post", "invalidate"]);
});

test("uncertain review cannot be retried and requires refresh before clearing", async () => {
  const h = setup({ uncertainReview: true });
  h.render(); await tick(); let tree = h.render();
  for (const [label, value] of [["Purchase ID ", ids.purchase], ["Asset ledger ID ", ids.asset], ["Review notes ", "Reviewed"]]) {
    field(tree, label, "input").props.onChange({ target: { value } }); tree = h.render();
  }
  check(tree, "not CA certification").props.onChange({ target: { checked: true } }); tree = h.render();
  form(tree, "Save review").props.onSubmit({ preventDefault() {} });
  await tick(); tree = h.render();
  assert.equal(button(tree, "Retry exact saved request"), undefined);
  assert.equal(button(tree, "Clear after independent verification").props.disabled, true);
  button(tree, "Refresh supplier evidence").props.onClick(); await tick(); tree = h.render();
  assert.equal(button(tree, "Clear after independent verification").props.disabled, false);
  assert.match(JSON.stringify(tree), /Do not retry/);
});
