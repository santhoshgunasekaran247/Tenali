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
  receivable: "33333333-3333-4333-8333-333333333333",
  revenue: "44444444-4444-4444-8444-444444444444",
  cogs: "55555555-5555-4555-8555-555555555555",
  inventory: "66666666-6666-4666-8666-666666666666",
  review: "77777777-7777-4777-8777-777777777777",
};
const accounts = [
  { id: ids.receivable, code: "110", name: "Receivable", account_type: "asset", is_active: true },
  { id: ids.revenue, code: "400", name: "Revenue", account_type: "income", is_active: true },
  { id: ids.cogs, code: "500", name: "COGS", account_type: "expense", is_active: true },
  { id: ids.inventory, code: "120", name: "Inventory", account_type: "asset", is_active: true },
];

function harness({ flag = "true", role = "owner", interrupted = false, malformed = false,
  writeFails = false, contents = new Map() } = {}) {
  const states = [], refs = [], effects = [], requests = [];
  let index = 0, queued = [], saved = null, first = true;
  const key = `tenali-test-goods-sales-review:${ids.company}:${ids.actor}`;
  const storage = {
    getItem: name => contents.has(name) ? contents.get(name) : null,
    setItem: (name, value) => { if (writeFails) throw new Error("Storage unavailable"); contents.set(name, value); },
    removeItem: name => contents.delete(name),
  };
  const react = { ...React,
    useState(initial) {
      const current = index++;
      if (!(current in states)) states[current] = typeof initial === "function" ? initial() : initial;
      return [states[current], value => { states[current] = typeof value === "function" ? value(states[current]) : value; }];
    },
    useRef(initial) {
      const current = index++;
      return refs[current] || (refs[current] = { current: initial });
    },
    useEffect(effect, deps) {
      const current = index++;
      if (!effects[current] || deps.some((value, i) => value !== effects[current].deps[i])) {
        queued.push(() => { effects[current]?.cleanup?.(); effects[current] = { deps, cleanup: effect() }; });
      }
    },
  };
  const ledgerRequest = async (url, options = {}) => {
    requests.push({ url, ...options });
    if (!options.method) return { items: saved ? [saved] : [] };
    const body = JSON.parse(options.body);
    if (!saved) saved = { ...body, id: ids.review, company_id: ids.company, reviewed_by: ids.actor, state: "review_only" };
    if (interrupted && first) { first = false; throw new Error("Connection interrupted"); }
    first = false;
    return { ...saved, replayed: requests.filter(item => item.method === "POST").length > 1,
      ...(malformed ? { company_id: "other-company" } : {}) };
  };
  const source = readFileSync(path.join(__dirname, "..", "src", "components", "TestGoodsSalesReview.tsx"), "utf8")
    .replaceAll("import.meta.env", "__testEnv");
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  vm.runInNewContext(code, { exports, sessionStorage: storage, window: { confirm: () => true },
    __testEnv: { VITE_TEST_GOODS_SALES_REVIEW_ENABLED: flag }, require: name =>
      name === "react" ? react :
      name === "../features/auth" ? { useAuth: () => ({ user: { company_id: ids.company, user_id: ids.actor, role } }) } :
      name === "../features/generalLedger" ? { ledgerRequest } :
      name === "../features/testInventoryReceipts" ? { isUuid: value => typeof value === "string"
        && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value) } :
      require(name),
  });
  return {
    requests, contents, key,
    render() {
      index = 0;
      const wrapper = exports.TestGoodsSalesReview({ accounts });
      const tree = wrapper ? wrapper.type(wrapper.props) : null;
      const pending = queued; queued = []; pending.forEach(effect => effect());
      return tree;
    },
    reload() {
      effects.forEach(effect => effect?.cleanup?.());
      states.length = 0; refs.length = 0; effects.length = 0; queued = [];
      return this.render();
    },
  };
}

const settle = () => new Promise(resolve => setImmediate(resolve));
const all = (node, predicate) => {
  if (!node || typeof node !== "object") return [];
  return [...(predicate(node) ? [node] : []), ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate))];
};
const button = (tree, title) => all(tree, node => node.type === "button" && node.props.children === title)[0];
const field = (tree, title, type = "input") => {
  const label = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0] === title)[0];
  return label && all(label, node => node.type === type)[0];
};
const change = (h, title, value, type) => field(h.render(), title, type).props.onChange({ target: { value } });
const submit = h => all(h.render(), node => node.type === "form")[0].props.onSubmit({ preventDefault() {} });
const fill = h => {
  change(h, "Review reference", "REVIEW-1");
  change(h, "Receivable asset", ids.receivable, "select");
  change(h, "Goods revenue", ids.revenue, "select");
  change(h, "Cost of goods expense", ids.cogs, "select");
  change(h, "Inventory asset", ids.inventory, "select");
  change(h, "Review notes", "Reviewed evidence", "textarea");
  all(h.render(), node => node.type === "input" && node.props.type === "checkbox")[0]
    .props.onChange({ target: { checked: true } });
};

test("goods review is default-off and restricted to administrators", () => {
  for (const options of [{ flag: "false" }, { role: "staff" }]) {
    const h = harness(options);
    assert.equal(h.render(), null);
    assert.equal(h.requests.length, 0);
  }
});

test("review requires distinct accounts and sends explicit non-posting evidence", async () => {
  const h = harness(); h.render(); await settle();
  fill(h);
  change(h, "Inventory asset", ids.receivable, "select");
  all(h.render(), node => node.type === "input" && node.props.type === "checkbox")[0]
    .props.onChange({ target: { checked: true } });
  submit(h);
  assert.equal(h.requests.filter(item => item.method === "POST").length, 0);
  change(h, "Inventory asset", ids.inventory, "select");
  all(h.render(), node => node.type === "input" && node.props.type === "checkbox")[0]
    .props.onChange({ target: { checked: true } });
  submit(h); await settle();
  const posts = h.requests.filter(item => item.method === "POST");
  assert.equal(posts.length, 1);
  assert.deepEqual(JSON.parse(posts[0].body), { review_reference: "REVIEW-1", receivable_account_id: ids.receivable,
    revenue_account_id: ids.revenue, cogs_account_id: ids.cogs, inventory_account_id: ids.inventory,
    notes: "Reviewed evidence", non_posting_review: true });
  assert.equal(h.contents.has(h.key), false);
  assert.ok(all(h.render(), node => node.type === "li").length);
});

test("an uncertain review survives reload and retries the exact saved request", async () => {
  const h = harness({ interrupted: true }); h.render(); await settle();
  fill(h); submit(h); await settle();
  assert.equal(h.contents.has(h.key), true);
  button(h.render(), "Refresh goods review evidence").props.onClick(); await settle();
  assert.equal(all(h.render(), node => node.type === "li").length, 1);
  h.reload(); await settle();
  assert.equal(button(h.render(), "Save goods account review").props.disabled, true);
  button(h.render(), "Retry saved review").props.onClick(); await settle();
  const posts = h.requests.filter(item => item.method === "POST");
  assert.equal(posts.length, 2);
  assert.equal(posts[0].body, posts[1].body);
  assert.equal(h.contents.has(h.key), false);
});

test("malformed responses and corrupted saved details block replacement reviews", async () => {
  const h = harness({ malformed: true }); h.render(); await settle();
  fill(h); submit(h); await settle();
  assert.equal(h.contents.has(h.key), true);
  assert.ok(button(h.render(), "Retry saved review"));
  h.contents.set(h.key, "{invalid");
  h.reload(); await settle();
  assert.equal(button(h.render(), "Save goods account review").props.disabled, true);
  assert.ok(button(h.render(), "Clear after checking evidence"));
  assert.equal(h.requests.filter(item => item.method === "POST").length, 1);
});

test("unavailable retry storage prevents the review request", async () => {
  const h = harness({ writeFails: true }); h.render(); await settle();
  fill(h); submit(h); await settle();
  assert.equal(h.requests.filter(item => item.method === "POST").length, 0);
  assert.equal(button(h.render(), "Save goods account review").props.disabled, true);
  assert.ok(all(h.render(), node => node.props?.role === "alert").length);
});
