const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

const ids = Object.fromEntries(["company", "actor", "customer", "store", "product", "variant", "mapping",
  "invoice", "movement", "valuation", "voucher", "ar", "revenue", "cogs", "asset"].map((key, index) =>
    [key, `${String(index + 1).padStart(8, "0")}-1111-4111-8111-111111111111`]));

function compile(file, overrides, extra = {}) {
  const source = readFileSync(path.join(__dirname, "..", "src", file), "utf8").replaceAll("import.meta.env", "__testEnv");
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX } }).outputText;
  const exports = {};
  vm.runInNewContext(code, { exports, Error, BigInt, __testEnv: {}, ...extra,
    require: name => overrides[name] || require(name) });
  return exports;
}

function harness({ flag = "true", role = "owner", interrupted = false, malformed = false,
  writeFails = false, contents = new Map(), actor = ids.actor } = {}) {
  const states = [], refs = [], effects = [], requests = [], changes = [];
  let index = 0, queued = [], first = true;
  const key = `tenali-test-goods-invoice:${ids.company}:${actor}`;
  const storage = {
    getItem: name => contents.has(name) ? contents.get(name) : null,
    setItem: (name, value) => { if (writeFails) throw new Error("Storage unavailable"); contents.set(name, value); },
    removeItem: name => contents.delete(name),
  };
  const react = { ...React,
    useState(initial) { const i = index++; if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
      return [states[i], value => { states[i] = typeof value === "function" ? value(states[i]) : value; }]; },
    useRef(initial) { const i = index++; return refs[i] || (refs[i] = { current: initial }); },
    useEffect(effect, deps) { const i = index++; if (!effects[i] || deps.some((v, n) => v !== effects[i].deps[n]))
      queued.push(() => { effects[i]?.cleanup?.(); effects[i] = { deps, cleanup: effect() }; }); },
  };
  const helpers = compile("features/testInventoryReceipts.ts", { "./tenantTransport": {} });
  const feature = compile("features/testGoodsInvoice.ts", { "./testInventoryReceipts": helpers });
  const ledgerRequest = async (url, options = {}) => {
    requests.push({ url, ...options });
    if (!options.method) return { items: [{ id: ids.mapping, company_id: ids.company, state: "review_only",
      review_reference: "Reviewed accounts", notes: "Reviewed", receivable_account_id: ids.ar,
      revenue_account_id: ids.revenue, cogs_account_id: ids.cogs, inventory_account_id: ids.asset }] };
    const body = JSON.parse(options.body), line = body.invoice.lines[0];
    if (interrupted && first) { first = false; throw new Error("Connection interrupted"); }
    first = false;
    return { mapping_id: body.mapping_id, movement_id: ids.movement, valuation_request_id: ids.valuation,
      voucher_id: malformed ? null : ids.voucher, invoice: { id: ids.invoice, company_id: ids.company,
        customer_party_id: body.invoice.customer_party_id, store_id: body.invoice.store_id,
        invoice_date: body.invoice.invoice_date, invoice_number: "T-1", status: "POSTED",
        collection_status: "UNPAID", amount_received: 0, gst_total: 0, total: 12.5,
        document_data: { place_of_supply: body.invoice.place_of_supply, subtotal: "12.50", gst_total: "0.00",
          total: "12.50", lines: [{ ...line, taxable: "12.50", total: "12.50",
            cgst: "0.00", sgst: "0.00", igst: "0.00" }] } } };
  };
  const component = compile("components/TestGoodsInvoice.tsx", {
    react, "../features/auth": { useAuth: () => ({ user: { company_id: ids.company, user_id: actor, role } }) },
    "../features/generalLedger": { ledgerRequest }, "../features/postingKey": { postingKey: () => "post-key-123" },
    "../features/testInventoryReceipts": helpers, "../features/testGoodsInvoice": feature,
    "../features/workflowDates": { indiaDateKey: () => "2026-01-01" },
  }, { sessionStorage: storage, window: { confirm: () => true }, __testEnv: { VITE_TEST_GOODS_INVOICE_ENABLED: flag } });
  const props = {
    customers: [{ id: ids.customer, company_id: ids.company, legal_name: "Customer", party_type: "customer", is_active: true }],
    products: [{ id: ids.product, name: "Product", is_active: true, variants: [
      { id: ids.variant, variant_name: "Blue", is_active: true }] }],
    stores: [{ id: ids.store, name: "Warehouse", code: "W", holds_stock: true, is_active: true }],
    supplyStates: ["01 - Test"], onInvoiceChange: () => changes.push("invalidate"),
  };
  return {
    requests, contents, key, feature, changes,
    render() {
      index = 0;
      const wrapper = component.TestGoodsInvoice(props);
      const tree = wrapper ? wrapper.type(wrapper.props) : null;
      const pending = queued; queued = []; pending.forEach(effect => effect());
      return tree;
    },
    reload() {
      effects.forEach(effect => effect?.cleanup?.()); states.length = 0; refs.length = 0; effects.length = 0; queued = [];
      return this.render();
    },
  };
}
const settle = () => new Promise(resolve => setImmediate(resolve));
const all = (node, predicate) => !node || typeof node !== "object" ? [] :
  [...(predicate(node) ? [node] : []), ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate))];
const button = (tree, title) => all(tree, node => node.type === "button" && node.props.children === title)[0];
const field = (tree, title, type = "input") => {
  const label = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0] === title)[0];
  return label && all(label, node => node.type === type)[0];
};
const change = (h, title, value, type) => field(h.render(), title, type).props.onChange({ target: { value } });
const confirm = h => all(h.render(), node => node.type === "input" && node.props.type === "checkbox")[0]
  .props.onChange({ target: { checked: true } });
const submit = h => all(h.render(), node => node.type === "form")[0].props.onSubmit({ preventDefault() {} });
const fill = h => {
  change(h, "Customer", ids.customer, "select");
  change(h, "Stock-holding invoice store", ids.store, "select");
  change(h, "Product", ids.product, "select");
  change(h, "Variant", ids.variant, "select");
  change(h, "Reviewed goods mapping", ids.mapping, "select");
  change(h, "Place of supply", "01 - Test", "select");
  change(h, "Quantity (up to 3 decimal places)", "1.250");
  change(h, "Rate (up to 2 decimal places)", "10.00");
  confirm(h);
};

test("goods invoicing is independently default-off and admin-only", () => {
  for (const options of [{ flag: "false" }, { flag: "" }, { role: "staff" }]) {
    const h = harness(options);
    assert.equal(h.render(), null);
    assert.equal(h.requests.length, 0);
  }
});

test("uncertain invoice survives reload and retries identical exact strings", async () => {
  const h = harness({ interrupted: true }); h.render(); await settle(); fill(h); submit(h); submit(h); await settle();
  const first = h.requests.find(item => item.method === "POST");
  assert.equal(JSON.parse(first.body).invoice.lines[0].quantity, "1.250");
  assert.equal(JSON.parse(first.body).invoice.lines[0].rate, "10.00");
  assert.equal(h.contents.has(h.key), true);
  assert.deepEqual(h.changes, ["invalidate", "invalidate"]);
  h.reload(); await settle();
  assert.equal(button(h.render(), "Post goods invoice").props.disabled, true);
  button(h.render(), "Retry saved goods invoice").props.onClick(); await settle();
  const posts = h.requests.filter(item => item.method === "POST");
  assert.equal(posts.length, 2);
  assert.equal(posts[0].body, posts[1].body);
  assert.equal(h.contents.has(h.key), false);
  assert.equal(h.changes.length, 4);
});

test("invalid response, corrupted storage and storage failure never permit replacement", async () => {
  const h = harness({ malformed: true }); h.render(); await settle(); fill(h); submit(h); await settle();
  assert.equal(h.contents.has(h.key), true);
  assert.ok(button(h.render(), "Retry saved goods invoice"));
  h.contents.set(h.key, "{invalid");
  h.reload(); await settle();
  assert.equal(button(h.render(), "Post goods invoice").props.disabled, true);
  assert.ok(button(h.render(), "Clear after checking evidence"));
  const unavailable = harness({ writeFails: true }); unavailable.render(); await settle(); fill(unavailable); submit(unavailable); await settle();
  assert.equal(unavailable.requests.filter(item => item.method === "POST").length, 0);
  assert.equal(button(unavailable.render(), "Post goods invoice").props.disabled, true);
});

test("invalid decimals and scoped or tampered saved requests fail closed", async () => {
  const h = harness(); h.render(); await settle(); fill(h);
  for (const value of ["0", "1e3", "1.0001", "-1", "1000000000"]) {
    change(h, "Quantity (up to 3 decimal places)", value); confirm(h); submit(h);
  }
  assert.equal(h.requests.filter(item => item.method === "POST").length, 0);
  change(h, "Quantity (up to 3 decimal places)", "1.250"); confirm(h); submit(h); await settle();
  const body = h.requests.find(item => item.method === "POST").body;
  assert.throws(() => h.feature.parseSavedGoodsInvoice({ version: 1, company: ids.company, actor: ids.actor, body }, ids.company, ids.customer));
  const altered = JSON.parse(body); altered.invoice.lines.push(altered.invoice.lines[0]);
  assert.throws(() => h.feature.parseSavedGoodsInvoice({ version: 1, company: ids.company, actor: ids.actor,
    body: JSON.stringify(altered) }, ids.company, ids.actor));
});
