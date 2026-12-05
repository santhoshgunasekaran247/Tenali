const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

const ids = {
  company: "11111111-1111-4111-8111-111111111111",
  user: "22222222-2222-4222-8222-222222222222",
  store: "33333333-3333-4333-8333-333333333333",
  product: "44444444-4444-4444-8444-444444444444",
  variant: "55555555-5555-4555-8555-555555555555",
  liability: "66666666-6666-4666-8666-666666666666",
  review: "77777777-7777-4777-8777-777777777777",
  movement: "88888888-8888-4888-8888-888888888888",
  valuation: "99999999-9999-4999-8999-999999999999",
  voucher: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
};

function compile(file, overrides, extra = {}) {
  const source = readFileSync(path.join(__dirname, "..", "src", file), "utf8").replaceAll("import.meta.env", "__testEnv");
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  vm.runInNewContext(code, { exports, Error, BigInt, __testEnv: {}, ...extra, require: name => overrides[name] || require(name) });
  return exports;
}

function harness({ malformed = false, omitList = false, flag = "true", role = "owner",
  firstReviewStatus = 0, retryReviewStatus = 0, retryPostStatus = 0, reloadStatus = 0,
  storage = null, actor = ids.user, onLedgerChange = undefined, events = [] } = {}) {
  const states = [], refs = [], effects = [], requests = [];
  let index = 0, pending = [], saved = null, posted = null, firstReview = true, firstPost = true;
  let createdCount = 0, postedCount = 0, confirmation = "", confirmResult = true;
  let listStatus = 0;
  const contents = new Map();
  storage = storage || { getItem: key => contents.has(key) ? contents.get(key) : null,
    setItem: (key, value) => contents.set(key, value), removeItem: key => contents.delete(key) };
  const storageKey = `tenali-test-inventory-receipt:${ids.company}:${actor}`;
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
        pending.push(() => { effects[current]?.cleanup?.(); effects[current] = { deps, cleanup: effect() }; });
      }
    },
  };
  const response = body => ({ ok: true, status: 200, json: async () => body });
  const failure = status => ({ ok: false, status, json: async () => ({ detail: "Not allowed" }) });
  const tenantFetch = async (url, options = {}) => {
    requests.push({ url, options });
    if (options.method === "POST" && url.endsWith("/post")) {
      events.push("post");
      if (!firstPost && retryPostStatus) return failure(retryPostStatus);
      if (!posted) {
        postedCount++;
        posted = { review_id: ids.review, movement_id: ids.movement, valuation_request_id: ids.valuation,
          voucher_id: ids.voucher, replayed: false };
      }
      if (firstPost) { firstPost = false; throw new Error("Posting connection interrupted"); }
      return response({ ...posted, replayed: true });
    }
    if (options.method === "POST") {
      if (firstReview && firstReviewStatus) { firstReview = false; return failure(firstReviewStatus); }
      if (!firstReview && retryReviewStatus) return failure(retryReviewStatus);
      const body = JSON.parse(options.body);
      if (!saved) {
        createdCount++;
        saved = { ...body, id: ids.review, company_id: ids.company, reviewed_by: ids.user,
          tax_treatment: "non_taxable_no_landed_cost", source_kind: "standalone_no_purchase", created_at: "2026-01-01T10:00:00Z" };
      }
      if (firstReview) { firstReview = false; throw new Error("Review connection interrupted"); }
      return response({ ...saved, replayed: true });
    }
    if (listStatus || (saved && !firstReview && reloadStatus)) return failure(listStatus || reloadStatus);
    const row = saved && !omitList && { ...saved, movement_id: posted?.movement_id || null,
      valuation_request_id: posted?.valuation_request_id || null, voucher_id: posted?.voucher_id || null };
    return response({ items: row ? [{ ...row, ...(malformed ? { total_cost: 1.25 } : {}) }] : [] });
  };
  const feature = compile("features/testInventoryReceipts.ts", { "./tenantTransport": { tenantFetch } },
    { __testEnv: { VITE_TEST_INVENTORY_RECEIPTS_ENABLED: flag } });
  const api = {
    stores: async () => ({ items: [{ id: ids.store, company_id: ids.company, name: "Warehouse", code: "W",
      is_active: true, holds_stock: true }] }),
    inventoryProducts: async () => ({ items: [{ id: ids.product, company_id: ids.company, name: "Item",
      is_active: true, variants: [{ id: ids.variant, product_id: ids.product, variant_name: "Blue", is_active: true }] }] }),
  };
  const ledgerRequest = async () => [{ id: ids.liability, code: "210", name: "Payable", account_type: "liability", is_active: true }];
  const component = compile("components/TestInventoryReceipts.tsx", {
    react, "../api": { api }, "../features/generalLedger": { ledgerRequest },
    "../features/auth": { useAuth: () => ({ user: { company_id: ids.company, user_id: actor, role } }) },
    "../features/testInventoryReceipts": feature,
  }, { sessionStorage: storage, window: { confirm: text => { confirmation = text; return confirmResult; } } });
  return {
    feature, requests, storage, storageKey, get createdCount() { return createdCount; }, get postedCount() { return postedCount; },
    get confirmation() { return confirmation; }, rejectConfirmation() { confirmResult = false; },
    acceptConfirmation() { confirmResult = true; },
    setListStatus(status) { listStatus = status; },
    reload() {
      effects.forEach(effect => effect?.cleanup?.()); states.length = 0; refs.length = 0; effects.length = 0; pending = [];
      return this.render();
    },
    render() {
      index = 0;
      const wrapper = component.TestInventoryReceipts({ onLedgerChange });
      const tree = wrapper ? wrapper.type(wrapper.props) : null;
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
const submit = h => all(h.render(), node => node.type === "form")[0].props.onSubmit({ preventDefault() {} });
const fill = h => {
  set(h, "Unique external reference", "RECEIPT-1");
  set(h, "Stock-holding store", ids.store, "select");
  set(h, "Product", ids.product, "select");
  set(h, "Variant", ids.variant, "select");
  set(h, "Receipt date", "2026-01-01");
  set(h, "Quantity (up to 3 decimal places)", "99999999999.999");
  set(h, "Exact total cost (up to 2 decimal places)", "999999999999.99");
  set(h, "Credit liability ledger", ids.liability, "select");
  set(h, "Review notes", "Reviewed evidence");
  all(h.render(), node => node.type === "input" && node.props.type === "checkbox")
    .forEach(input => input.props.onChange({ target: { checked: true } }));
};

test("exact strings, explicit attestations and interrupted retries preserve the same review and posting", async () => {
  const h = harness();
  h.render(); await settle(); fill(h);
  assert.equal(button(h.render(), "Save receipt review").props.disabled, false);
  submit(h); submit(h);
  await settle();
  assert.match(all(h.render(), node => node.props?.role === "alert")[0].props.children, /same reference and values/);
  assert.equal(field(h.render(), "Unique external reference").props.disabled, true);
  assert.ok(button(h.render(), "Retry same review"));
  const first = h.requests.find(item => item.options.method === "POST" && !item.url.endsWith("/post"));
  const input = JSON.parse(first.options.body);
  assert.equal(input.quantity, "99999999999.999");
  assert.equal(input.total_cost, "999999999999.99");
  assert.equal(input.no_tax_or_landed_cost, true);
  assert.equal(input.standalone_unlinked_receipt, true);
  button(h.render(), "Refresh receipt reviews").props.onClick(); await settle();
  submit(h); await settle();
  const saves = h.requests.filter(item => item.options.method === "POST" && !item.url.endsWith("/post"));
  assert.equal(saves.length, 2);
  assert.equal(saves[0].options.body, saves[1].options.body);
  assert.equal(h.createdCount, 1);
  h.rejectConfirmation();
  button(h.render(), "Post reviewed receipt").props.onClick();
  assert.match(h.confirmation, /Blue/);
  assert.match(h.confirmation, /999999999999\.99/);
  assert.match(h.confirmation, /reversal are unsupported/);
  assert.equal(h.postedCount, 0);
  h.acceptConfirmation();
  button(h.render(), "Post reviewed receipt").props.onClick(); await settle();
  assert.match(all(h.render(), node => node.props?.role === "alert")[0].props.children, /retry this same review/);
  assert.equal(button(h.render(), "Save receipt review").props.disabled, true);
  button(h.render(), "Retry posting").props.onClick(); await settle();
  assert.equal(h.postedCount, 1);
  assert.equal(button(h.render(), "Post reviewed receipt"), undefined);
  assert.equal(h.requests.filter(item => item.url.endsWith(`/${ids.review}/post`)).length, 2);
});

test("invalid decimals and missing explicit attestations never submit", async () => {
  const h = harness(); h.render(); await settle(); fill(h);
  for (const invalid of ["0", "0.000", "1.0001", "1e3", "100000000000.000", "-1"]) {
    set(h, "Quantity (up to 3 decimal places)", invalid);
    assert.equal(button(h.render(), "Save receipt review").props.disabled, true);
    submit(h);
  }
  set(h, "Quantity (up to 3 decimal places)", "1");
  set(h, "Exact total cost (up to 2 decimal places)", "1.001");
  assert.equal(button(h.render(), "Save receipt review").props.disabled, true);
  set(h, "Exact total cost (up to 2 decimal places)", "1.00");
  all(h.render(), node => node.type === "input" && node.props.type === "checkbox")[0]
    .props.onChange({ target: { checked: false } });
  assert.equal(button(h.render(), "Save receipt review").props.disabled, true);
  submit(h);
  assert.equal(h.requests.filter(item => item.options.method === "POST").length, 0);
});

test("malformed numeric, cross-tenant, partial and mismatched evidence fail closed", () => {
  const { feature } = harness();
  const row = { id: ids.review, company_id: ids.company, external_reference: "A", store_id: ids.store,
    product_id: ids.product, variant_id: null, receipt_date: "2026-01-01", quantity: "1.000", total_cost: "2.00",
    liability_account_id: ids.liability, reviewed_by: ids.user, notes: "review", created_at: "2026-01-01T00:00:00Z",
    tax_treatment: "non_taxable_no_landed_cost", source_kind: "standalone_no_purchase",
    movement_id: null, valuation_request_id: null, voucher_id: null };
  for (const malformed of [
    { ...row, total_cost: 2 }, { ...row, company_id: ids.user }, { ...row, movement_id: ids.movement },
    { ...row, source_kind: "purchase" }, { ...row, receipt_date: "2026-02-31" },
  ]) assert.throws(() => feature.parseReceiptList({ items: [malformed] }, ids.company), /invalid|incomplete/i);
  assert.throws(() => feature.parsePostedReceipt({ review_id: ids.user, movement_id: ids.movement,
    valuation_request_id: ids.valuation, voucher_id: ids.voucher, replayed: false }, ids.review), /invalid/);
  assert.throws(() => feature.parseReceiptList({ items: [row, row] }, ids.company), /duplicate/);
});

test("malformed refresh prevents posting and old reviews retain safe original-ID retry", async () => {
  const bad = harness({ malformed: true }); bad.render(); await settle(); fill(bad);
  submit(bad); await settle();
  button(bad.render(), "Refresh receipt reviews").props.onClick(); await settle();
  assert.match(all(bad.render(), node => node.props?.role === "alert")[0].props.children, /invalid review/i);
  assert.equal(button(bad.render(), "Post reviewed receipt"), undefined);

  const old = harness({ omitList: true }); old.render(); await settle(); fill(old);
  submit(old); await settle();
  submit(old); await settle();
  assert.ok(button(old.render(), "Retry posting"));
  button(old.render(), "Retry posting").props.onClick(); await settle();
  assert.match(old.confirmation, /may post the receipt or return its existing posting/i);
  old.setListStatus(503);
  button(old.render(), "Refresh receipt reviews").props.onClick(); await settle();
  assert.equal(button(old.render(), "Retry posting"), undefined);
  old.setListStatus(0);
  button(old.render(), "Refresh receipt reviews").props.onClick(); await settle();
  assert.ok(button(old.render(), "Retry posting"));
  button(old.render(), "Retry posting").props.onClick(); await settle();
  assert.equal(old.postedCount, 1);
  assert.equal(old.requests.filter(item => item.url.endsWith(`/${ids.review}/post`)).length, 2);
});

test("rejections preserve saved outcomes until confirmed checking", async () => {
  const rejected = harness({ firstReviewStatus: 422 }); rejected.render(); await settle(); fill(rejected);
  submit(rejected); await settle();
  assert.equal(field(rejected.render(), "Unique external reference").props.disabled, true);
  button(rejected.render(), "Clear saved request after checking").props.onClick();
  assert.equal(field(rejected.render(), "Unique external reference").props.disabled, false);
  assert.ok(button(rejected.render(), "Save receipt review"));

  const unknown = harness({ retryReviewStatus: 409 }); unknown.render(); await settle(); fill(unknown);
  submit(unknown); await settle(); submit(unknown); await settle();
  assert.equal(field(unknown.render(), "Unique external reference").props.disabled, true);
  assert.ok(button(unknown.render(), "Retry same review"));
  assert.match(all(unknown.render(), node => node.props?.role === "alert")[0].props.children, /Outcome may be unknown/);

  const reload = harness({ reloadStatus: 403 }); reload.render(); await settle(); fill(reload);
  submit(reload); await settle(); submit(reload); await settle();
  assert.equal(field(reload.render(), "Unique external reference").props.disabled, true);
  assert.ok(button(reload.render(), "Retry same review"));

  const post = harness({ omitList: true, retryPostStatus: 403 }); post.render(); await settle(); fill(post);
  submit(post); await settle(); submit(post); await settle();
  button(post.render(), "Retry posting").props.onClick(); await settle();
  button(post.render(), "Retry posting").props.onClick(); await settle();
  assert.equal(button(post.render(), "Save receipt review").props.disabled, true);
  assert.ok(button(post.render(), "Retry posting"));
  assert.match(all(post.render(), node => node.props?.role === "alert")[0].props.children, /Outcome may be unknown/);
});

test("review and posting retry evidence survives reload and invalidates reports before and after each request", async () => {
  const events = [];
  const h = harness({ omitList: true, events, onLedgerChange: () => events.push("invalidate") });
  h.render(); await settle(); fill(h);
  submit(h); await settle();
  const first = h.requests.find(item => item.options.method === "POST").options.body;
  assert.equal(JSON.parse(h.storage.getItem(h.storageKey)).kind, "review");
  h.reload(); await settle();
  assert.equal(field(h.render(), "Unique external reference").props.value, "RECEIPT-1");
  assert.equal(field(h.render(), "Unique external reference").props.disabled, true);
  submit(h); await settle();
  assert.equal(h.requests.filter(item => item.options.method === "POST")[1].options.body, first);
  assert.equal(h.createdCount, 1);
  assert.equal(JSON.parse(h.storage.getItem(h.storageKey)).kind, "post");
  assert.deepEqual(events, []);

  h.reload(); await settle();
  button(h.render(), "Retry posting").props.onClick(); await settle();
  assert.deepEqual(events, ["invalidate", "post", "invalidate"]);
  assert.equal(JSON.parse(h.storage.getItem(h.storageKey)).row.id, ids.review);
  h.reload(); await settle();
  assert.ok(button(h.render(), "Retry posting"));
  assert.equal(button(h.render(), "Save receipt review").props.disabled, true);
  button(h.render(), "Retry posting").props.onClick(); await settle();
  assert.deepEqual(events, ["invalidate", "post", "invalidate", "invalidate", "post", "invalidate"]);
  assert.equal(h.postedCount, 1);
  assert.equal(h.storage.getItem(h.storageKey), null);
});

test("invalid saved evidence and storage failures block writes until explicit confirmed checking", async () => {
  const map = new Map();
  let unavailable = false, rejectSet = false, rejectRemove = false;
  const storage = {
    getItem(key) { if (unavailable) throw Error("unavailable"); return map.has(key) ? map.get(key) : null; },
    setItem(key, value) { if (rejectSet) throw Error("unavailable"); map.set(key, value); },
    removeItem(key) { if (rejectRemove) throw Error("unavailable"); map.delete(key); },
  };
  const invalid = harness({ storage });
  storage.setItem(invalid.storageKey, "{bad json");
  invalid.render(); await settle(); fill(invalid);
  assert.equal(button(invalid.render(), "Save receipt review").props.disabled, true);
  submit(invalid);
  assert.equal(invalid.requests.filter(item => item.options.method === "POST").length, 0);
  invalid.rejectConfirmation();
  button(invalid.render(), "Clear saved request after checking").props.onClick();
  assert.equal(storage.getItem(invalid.storageKey), "{bad json");
  invalid.acceptConfirmation(); rejectRemove = true;
  button(invalid.render(), "Clear saved request after checking").props.onClick();
  assert.equal(button(invalid.render(), "Save receipt review").props.disabled, true);
  rejectRemove = false;
  button(invalid.render(), "Clear saved request after checking").props.onClick();
  assert.equal(storage.getItem(invalid.storageKey), null);
  assert.equal(button(invalid.render(), "Save receipt review").props.disabled, false);

  rejectSet = true;
  submit(invalid); await settle();
  assert.equal(invalid.requests.filter(item => item.options.method === "POST").length, 0);
  assert.equal(button(invalid.render(), "Save receipt review").props.disabled, true);
  rejectSet = false;
  button(invalid.render(), "Clear saved request after checking").props.onClick();
  submit(invalid); await settle();
  const saved = storage.getItem(invalid.storageKey);
  const other = harness({ storage, actor: ids.movement });
  other.render(); await settle();
  assert.equal(button(other.render(), "Clear saved request after checking"), undefined);
  assert.equal(storage.getItem(invalid.storageKey), saved);

  storage.setItem(invalid.storageKey, JSON.stringify({ ...JSON.parse(saved), company: ids.user }));
  submit(invalid); await settle();
  assert.equal(invalid.requests.filter(item => item.options.method === "POST").length, 1);
  assert.equal(button(invalid.render(), "Retry same review").props.disabled, true);

  unavailable = true;
  const inaccessible = harness({ storage });
  inaccessible.render(); await settle(); fill(inaccessible);
  assert.equal(button(inaccessible.render(), "Save receipt review").props.disabled, true);
  submit(inaccessible);
  assert.equal(inaccessible.requests.filter(item => item.options.method === "POST").length, 0);
});

test("malformed saved review and mismatched saved posting fail closed on reload", async () => {
  const review = harness(); review.render(); await settle(); fill(review);
  submit(review); await settle();
  const savedReview = JSON.parse(review.storage.getItem(review.storageKey));
  savedReview.input.total_cost = 2;
  review.storage.setItem(review.storageKey, JSON.stringify(savedReview));
  review.reload(); await settle(); fill(review);
  assert.equal(button(review.render(), "Save receipt review").props.disabled, true);
  submit(review);
  assert.equal(review.requests.filter(item => item.options.method === "POST").length, 1);

  const post = harness(); post.render(); await settle(); fill(post);
  submit(post); await settle(); submit(post); await settle();
  button(post.render(), "Post reviewed receipt").props.onClick(); await settle();
  const savedPost = JSON.parse(post.storage.getItem(post.storageKey));
  savedPost.row.notes = "Different reviewed evidence";
  post.storage.setItem(post.storageKey, JSON.stringify(savedPost));
  post.reload(); await settle();
  assert.equal(button(post.render(), "Retry posting"), undefined);
  assert.ok(button(post.render(), "Clear saved request after checking"));
  assert.equal(post.requests.filter(item => item.url.endsWith("/post")).length, 1);
});

test("review feature flag defaults off and requires an administrator", async () => {
  for (const [flag, role, visible] of [
    ["", "owner", false], ["false", "owner", false], ["TRUE", "owner", false],
    ["true", "staff", false], ["true", "viewer", false], ["true", "owner", true], ["true", "admin", true],
  ]) {
    const h = harness({ flag, role });
    assert.equal(h.render() !== null, visible);
    await settle();
    assert.equal(h.requests.length > 0, visible);
  }
});
