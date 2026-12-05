const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");

function compile(file, overrides, enabled = true) {
  const exports = {};
  const source = readFileSync(path.join(__dirname, "..", "src", ...file), "utf8")
    .replaceAll("import.meta.env.VITE_CASH_GL_ENABLED", JSON.stringify(enabled ? "true" : ""));
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  vm.runInNewContext(compiled, { exports, Error, require: name => overrides[name] || require(name) });
  return exports;
}
function hooks() {
  const states = [], effects = [], refs = [];
  let index = 0, pending = [];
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
        pending.push(() => {
          effects[i]?.cleanup?.();
          effects[i] = { deps, cleanup: effect() };
        });
      }
    },
  };
  return { react, render(fn) {
    index = 0; const value = fn();
    const queued = pending; pending = []; queued.forEach(effect => effect());
    return value;
  } };
}
const response = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
const settle = () => new Promise(resolve => setImmediate(resolve));
const user = role => ({ company_id: "tenant", user_id: "member", role });
const counterpart = { id: "rent", code: "500", name: "Rent", account_type: "expense" };
const all = (node, predicate) => {
  if (!node || typeof node !== "object") return [];
  return [...(predicate(node) ? [node] : []), ...React.Children.toArray(node.props?.children).flatMap(child => all(child, predicate))];
};
const button = (tree, title) => all(tree, node => node.type === "button" && node.props.children === title)[0];
const field = (tree, title, type = "select") => {
  const label = all(tree, node => node.type === "label" && React.Children.toArray(node.props.children)[0]?.trim?.() === title)[0];
  return label && all(label, node => node.type === type)[0];
};

test("status hook is default-off; staff only fetch status/choices and viewers only fetch status", async () => {
  for (const [enabled, role] of [[false, "admin"], [true, "staff"], [true, "viewer"]]) {
    const h = hooks(), requests = [];
    const cash = compile(["features", "cashLedger.ts"], {
      react: h.react,
      "./tenantTransport": { tenantFetch: async url => {
        requests.push(url);
        return response(url.endsWith("/counterparts") ? { items: [counterpart] } : { active: true });
      } },
    }, enabled);
    const render = () => h.render(() => cash.useCashTransactionStatus(user(role)));
    render(); await settle();
    const result = render();
    assert.deepEqual(requests, !enabled ? [] : role === "viewer"
      ? ["/api/accounts/cash-gl/activation-status"]
      : ["/api/accounts/cash-gl/activation-status", "/api/accounts/cash-gl/counterparts"]);
    assert.equal(result.status?.active, enabled ? true : undefined);
    assert.equal(result.status?.counterparts.length, !enabled ? undefined : role === "viewer" ? 0 : 1);
  }
});

test("unavailable, invalid and failed counterpart responses remain visible and never imply inactive", async () => {
  for (const kind of ["404", "invalid", "choices"]) {
    const h = hooks();
    const cash = compile(["features", "cashLedger.ts"], {
      react: h.react,
      "./tenantTransport": { tenantFetch: async url => kind === "404"
        ? response({ detail: "Cash ledger posting is not available" }, 404)
        : kind === "invalid" ? response({})
        : url.endsWith("/counterparts") ? response({ detail: [{ msg: "Choices denied" }] }, 403)
        : response({ active: true }) },
    });
    const render = () => h.render(() => cash.useCashTransactionStatus(user("staff")));
    render(); await settle();
    const result = render();
    assert.equal(result.status, null);
    assert.ok(result.error);
    assert.equal(result.busy, false);
    await assert.rejects(result.refresh());
  }
});

test("stale status cannot overwrite a different workspace", async () => {
  const h = hooks();
  let resolveOld, identity = user("staff");
  const cash = compile(["features", "cashLedger.ts"], {
    react: h.react,
    "./tenantTransport": { tenantFetch: url => identity.company_id === "tenant"
      ? new Promise(resolve => { resolveOld = resolve; })
      : Promise.resolve(response({ active: false })) },
  });
  const render = () => h.render(() => cash.useCashTransactionStatus(identity));
  render();
  identity = { ...identity, company_id: "another" };
  assert.equal(render().status, null);
  await settle();
  resolveOld(response({ active: false }));
  await settle();
  assert.equal(render().status.active, false);
  assert.equal(render().error, null);
});

test("transaction validation requires an explicit current choice and never sends counterpart on transfers/inactive tenants", () => {
  const cash = compile(["features", "cashLedger.ts"], {
    "./tenantTransport": { tenantFetch: async () => response({}) },
  });
  const status = { active: true, counterparts: [counterpart] };
  assert.throws(() => cash.validateCashTransaction(status, "bank", "", ""), /Select an available counterpart/);
  assert.throws(() => cash.validateCashTransaction(status, "bank", "", "mapped-bank"), /Select an available counterpart/);
  assert.throws(() => cash.validateCashTransaction(status, "bank", "bank", "rent"), /must differ/);
  assert.equal(cash.validateCashTransaction(status, "bank", "", "rent").counterpart_ledger_account_id, "rent");
  assert.equal(cash.validateCashTransaction(status, "", "bank", "rent").counterpart_ledger_account_id, "rent");
  assert.equal(Object.keys(cash.validateCashTransaction(status, "bank", "cash", "rent")).length, 0);
  assert.equal(Object.keys(cash.validateCashTransaction({ active: false, counterparts: [] }, "bank", "", "rent")).length, 0);
});

function adminHarness(failActivation = false) {
  const h = hooks(), requests = [];
  let active = false, changed = 0;
  const cash = compile(["features", "cashLedger.ts"], {
    react: h.react,
    "./tenantTransport": { tenantFetch: async (url, options) => {
      requests.push({ url, options });
      if (options?.method === "POST") {
        if (failActivation) return response({ detail: "This company is not on the cash ledger test-tenant allowlist" }, 403);
        active = true; return response({ active: true });
      }
      if (options?.method === "PUT") return response({ account_id: "bank", ledger_account_id: "asset" });
      return response({ active, mappings: [] });
    } },
  });
  const bank = { id: "bank", nickname: "Bank", account_type: "bank", is_active: true, opening_balance: 0 };
  const accounts = [bank, { ...bank, id: "cash", account_type: "cash" },
    { ...bank, id: "card", account_type: "card" }, { ...bank, id: "upi", account_type: "upi" },
    { ...bank, id: "party", party_id: "party" }, { ...bank, id: "opening", opening_balance: 10 }];
  const { ExperimentalCashLedger } = compile(["components", "ExperimentalCashLedger.tsx"], {
    react: h.react, "../features/cashLedger": cash,
    "../features/generalLedger": { ledgerRequest: async () => [
      { id: "asset", code: "100", name: "Bank ledger", is_active: true, account_type: "asset" },
      { ...counterpart, is_active: true }, { id: "old", account_type: "asset", is_active: false },
    ] },
  });
  return {
    requests, get changed() { return changed; },
    render: () => h.render(() => ExperimentalCashLedger({ accounts, scope: "tenant:admin", onChanged: async () => { changed++; } })),
  };
}
const activateForm = tree => all(tree, node => node.type === "form" &&
  button(node, "Switch on the books"))[0];

test("admin mapping is explicit and activation needs warning acknowledgement plus exact phrase; never activates on mount", async () => {
  const h = adminHarness();
  h.render(); await settle();
  let tree = h.render();
  assert.equal(h.requests.some(request => request.options?.method), false);
  assert.equal(button(tree, "Link account").props.disabled, true);
  assert.equal(button(tree, "Switch on the books").props.disabled, true);
  const accounts = field(tree, "Account to link");
  assert.deepEqual(all(accounts, node => node.type === "option").map(node => node.props.value), ["", "bank", "cash"]);
  const assets = field(tree, "Ledger to use");
  assert.deepEqual(all(assets, node => node.type === "option").map(node => node.props.value), ["", "asset"]);
  accounts.props.onChange({ target: { value: "bank" } });
  field(h.render(), "Ledger to use").props.onChange({ target: { value: "asset" } });
  all(h.render(), node => node.type === "form")[0].props.onSubmit({ preventDefault() {} });
  await settle();
  const mapping = h.requests.find(request => request.options?.method === "PUT");
  assert.equal(mapping.url, "/api/accounts/cash-gl/mappings/bank");
  assert.deepEqual(JSON.parse(mapping.options.body), { ledger_account_id: "asset" });
  tree = h.render();
  all(tree, node => node.type === "input" && node.props.type === "checkbox")[0].props.onChange({ target: { checked: true } });
  field(h.render(), "Type SWITCH ON THE BOOKS to confirm", "input").props.onChange({ target: { value: "yes" } });
  activateForm(h.render()).props.onSubmit({ preventDefault() {} });
  assert.equal(h.requests.some(request => request.options?.method === "POST"), false);
  field(h.render(), "Type SWITCH ON THE BOOKS to confirm", "input").props.onChange({ target: { value: "SWITCH ON THE BOOKS" } });
  activateForm(h.render()).props.onSubmit({ preventDefault() {} });
  await settle();
  const activation = h.requests.find(request => request.options?.method === "POST");
  assert.deepEqual(JSON.parse(activation.options.body), { confirmation: "SWITCH ON THE BOOKS" });
  assert.equal(activateForm(h.render()), undefined);
  assert.equal(h.changed, 2);
  assert.ok(all(h.render(), node => node.props?.role === "note" && /books are switched on/.test(node.props.children)).length);
});

test("activation rejection is shown without success or automatic retry", async () => {
  const h = adminHarness(true);
  h.render(); await settle();
  all(h.render(), node => node.type === "input" && node.props.type === "checkbox")[0].props.onChange({ target: { checked: true } });
  field(h.render(), "Type SWITCH ON THE BOOKS to confirm", "input").props.onChange({ target: { value: "SWITCH ON THE BOOKS" } });
  activateForm(h.render()).props.onSubmit({ preventDefault() {} });
  await settle();
  assert.equal(h.requests.filter(request => request.options?.method === "POST").length, 1);
  assert.equal(h.changed, 0);
  assert.ok(all(h.render(), node => node.props?.role === "alert" && /allowlist/.test(node.props.children)).length);
  assert.equal(all(h.render(), node => node.props?.role === "status").length, 0);
});
