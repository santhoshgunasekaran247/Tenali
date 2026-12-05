const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const ts = require("typescript");

function load(file, overrides) {
  const compiled = ts.transpileModule(readFileSync(path.join(__dirname, "..", "src", file), "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  vm.runInNewContext(compiled, { exports, Error, window: overrides.window, require: name => overrides[name] || (name === "../features/workflowDates" ? { indiaDateKey: () => "2026-05-12" } : name === "../api" ? { api: {} } : name === "../features/payOutAccounts" ? { payOutAccounts: accounts => accounts.filter(account => !["card", "upi"].includes(account.payment_channel)) } : name === "../features/purchaseGstReview" ? { purchaseGstReviewEnabled: () => false } : name === "../features/generalLedger" ? { ledgerPurchasesEnabled: () => false, testPurchaseGstEnabled: () => false, testPurchaseGstPaymentsEnabled: () => false } : name === "../components/PaginatedTableBody" ? { PaginatedTableBody: "tbody" } : name === "../components/CursorPagination" ? { CursorPagination: () => null } : require(name)) });
  return exports;
}
function nodes(tree) {
  if (!tree || typeof tree !== "object") return [];
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  return [tree, ...nodes(tree.props?.children)];
}
const component = () => null;
const flush = () => new Promise(resolve => setImmediate(resolve));

test("purchase GST browser flag defaults off and requires explicit true", () => {
  const source = readFileSync(path.join(__dirname, "..", "src", "features", "purchaseGstReview.ts"), "utf8");
  const compiled = ts.transpileModule(source.replace("import.meta.env", "env"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  for (const value of [undefined, "", "false", "1", "True", "true"]) {
    const exports = {};
    vm.runInNewContext(compiled, { exports, env: { VITE_PURCHASE_GST_REVIEW_ENABLED: value } });
    assert.equal(exports.purchaseGstReviewEnabled(), value === "true");
  }
});

test("purchase inventory displays before other requests finish and survives a history failure", async () => {
  const states = [], refs = [], effects = [], requests = {};
  let cursor = 0;
  const react = {
    useState(initial) {
      const i = cursor++;
      if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
      return [states[i], action => { states[i] = typeof action === "function" ? action(states[i]) : action; }];
    },
    useRef(initial) { const i = cursor++; return refs[i] ||= { current: initial }; },
    useEffect(effect) { cursor++; if (!effects.length) effects.push(effect); },
  };
  const api = Object.fromEntries(["parties", "accounts", "purchases", "hsnMasters", "inventoryProducts", "company"].map(name => [
    name, () => new Promise((resolve, reject) => { requests[name] = { resolve, reject }; }),
  ]));
  const { PurchasesPage } = load("pages/PurchasesPage.tsx", {
    react,
    "../api": { api },
    "../features/drafts": { useDraftState: (_key, initial) => react.useState(initial) },
    "../features/postingKey": { postingKey: () => "key" },
    "../features/taxTotals": { calculateLineTotals: () => ({ subtotal: 0, gstTotal: 0, total: 0 }) },
    "../features/stores": { StoreSelect: component, useStores: () => ({ stores: [], stockStores: [], selectedId: "", error: "" }) },
    "../components/TaxLinesEditor": { TaxLinesEditor: component, newTaxLine: () => ({ description: "", quantity: 1, rate: 0, gst_rate: 0 }) },
    "../components/Notifications": { FloatingAlert: component },
    "../components/HistoryDateFilter": { HistoryDateFilter: component, ALL_DATES: {from: "", to: ""} },
    "../components/PortalHomeLink": { PortalHomeLink: component },
    "../components/PartySelect": { PartySelect: component },
    "../components/Attachments": { AttachmentPicker: component, AttachmentManager: component },
    "../components/DeleteTransactionDialog": { DeleteTransactionDialog: component },
    "../components/CancelDocumentDialog": { CancelDocumentDialog: component },
    "../features/auth": { useAuth: () => ({ user: { role: "owner" } }) },
    "../features/deletions": { canDeleteTransactions: () => true },
  });
  const render = () => { cursor = 0; return PurchasesPage(); };
  render(); effects[0]();
  requests.inventoryProducts.resolve({ items: [{ id: "product-1", name: "Kettle" }] });
  await flush();
  assert.equal(nodes(render()).find(node => node.props?.products).props.products[0].id, "product-1");
  requests.purchases.reject(new Error("History unavailable"));
  await flush();
  const tree = render();
  assert.equal(nodes(tree).find(node => node.props?.products).props.products.length, 1);
  assert.ok(nodes(tree).some(node => String(node.props?.children).includes("Purchase history: History unavailable")));
});

test("vendor filtering explains unmapped inventory and excludes inactive-variant-only mappings", () => {
  const { TaxLinesEditor, newTaxLine } = load("components/TaxLinesEditor.tsx", {
    "react-router-dom": { Link: component },
    react: { useState: initial => [initial, () => undefined] },
    "../features/taxTotals": { calculateLineTotals: () => ({ subtotal: 0, gstTotal: 0, total: 0 }) },
  });
  const offer = { vendor_id: "vendor-1", is_active: true };
  const products = [
    { id: "mapped", name: "Mapped", is_active: true, offers: [offer], variants: [] },
    { id: "unmapped", name: "Unmapped", is_active: true, offers: [], variants: [] },
    { id: "inactive-variant", name: "Inactive mapping", is_active: true, offers: [], variants: [
      { is_active: false, offers: [offer] }, { is_active: true, offers: [] },
    ] },
  ];
  const render = vendorId => TaxLinesEditor({ lines: [newTaxLine()], masters: [], products, vendorId, onChange() {} });
  const vendorOptions = nodes(render("vendor-1")).filter(node => node.type === "option").map(node => node.props.value);
  assert.ok(vendorOptions.includes("mapped"));
  assert.ok(!vendorOptions.includes("unmapped"));
  assert.ok(!vendorOptions.includes("inactive-variant"));
  const empty = render("vendor-2");
  assert.ok(nodes(empty).some(node => node.props?.to === "/portal/inventory"));
  assert.ok(JSON.stringify(empty).includes("You have not bought any product from this supplier yet"));
  const salesOptions = nodes(render(undefined)).filter(node => node.type === "option").map(node => node.props.value);
  assert.ok(salesOptions.includes("unmapped"), "Sales inventory must not require vendor mappings");
});

test("unregistered companies cannot mark supplier GST as recoverable", async () => {
  const states = [], refs = [], effects = [];
  let cursor = 0, submitted;
  const react = {
    useState(initial) {
      const i = cursor++;
      if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
      return [states[i], action => { states[i] = typeof action === "function" ? action(states[i]) : action; }];
    },
    useRef(initial) { const i = cursor++; return refs[i] ||= { current: initial }; },
    useEffect(effect) { const i = cursor++; effects[i] = effect; },
  };
  const api = {
    company: async () => ({ gst_registered: false }),
    parties: async () => ({ items: [] }), accounts: async () => ({ items: [] }),
    purchases: async () => ({ items: [] }), hsnMasters: async () => ({ items: [{ code: "7408" }] }),
    inventoryProducts: async () => ({ items: [] }),
    createPurchase: async payload => { submitted = payload; return { receipt_status: "PENDING" }; },
  };
  const { PurchasesPage } = load("pages/PurchasesPage.tsx", {
    react, "../api": { api },
    "../features/drafts": { useDraftState: (key, initial) => react.useState(
      key === "PurchasesPage.form" ? { ...initial, vendor_party_id: "vendor", bill_number: "B1" } :
      key === "PurchasesPage.lines" ? [{ description: "Item", hsn: "7408", quantity: 1, rate: 100, gst_rate: 18 }] :
      key === "PurchasesPage.gstReview" ? { treatment: "recoverable_input_tax", cgst: "9", sgst: "9", igst: "0" } : initial) },
    "../features/postingKey": { postingKey: () => "key" },
    "../features/purchaseGstReview": { purchaseGstReviewEnabled: () => true },
    "../features/taxTotals": { calculateLineTotals: () => ({ subtotal: 100, gstTotal: 18, total: 118 }) },
    "../features/stores": { StoreSelect: component, useStores: () => ({ stockStores: [], selectedId: "", error: "" }) },
    "../components/TaxLinesEditor": { TaxLinesEditor: component, newTaxLine: () => ({}) },
    "../components/Notifications": { FloatingAlert: component },
    "../components/HistoryDateFilter": { HistoryDateFilter: component, ALL_DATES: { from: "", to: "" } },
    "../components/PortalHomeLink": { PortalHomeLink: component },
    "../components/PartySelect": { PartySelect: component },
    "../components/Attachments": { AttachmentPicker: component, AttachmentManager: component },
    "../components/DeleteTransactionDialog": { DeleteTransactionDialog: component },
    "../components/CancelDocumentDialog": { CancelDocumentDialog: component },
    "../features/auth": { useAuth: () => ({ user: { role: "owner" } }) },
    "../features/deletions": { canDeleteTransactions: () => true },
  });
  const render = () => { cursor = 0; return PurchasesPage(); };
  render();
  for (const effect of effects) if (effect) effect();
  await flush();
  const tree = render();
  assert.ok(JSON.stringify(tree).includes("Supplier GST is part of this purchase cost"));
  assert.ok(!nodes(tree).some(node => node.type === "option" && node.props.value === "recoverable_input_tax"));
  await nodes(tree).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
  assert.equal(submitted.gst_review.treatment, "nonrecoverable_cost");
  assert.deepEqual(JSON.parse(JSON.stringify(submitted.gst_review)), {
    treatment: "nonrecoverable_cost", cgst: "9", sgst: "9", igst: "0",
  });
});

test("GST review requires explicit components and sends them without inferring a split", async () => {
    const states = [], refs = [], effects = [];
    let cursor = 0, submitted, exported, enabled = true;
    const react = {
      useState(initial) {
        const i = cursor++;
        if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
        return [states[i], action => { states[i] = typeof action === "function" ? action(states[i]) : action; }];
      },
      useRef(initial) { const i = cursor++; return refs[i] ||= { current: initial }; },
      useEffect(effect) { cursor++; if (!effects.length) effects.push(effect); },
    };
    const api = {
      parties: async () => ({ items: [] }), accounts: async () => ({ items: [] }),
      purchases: async () => ({ items: [] }), hsnMasters: async () => ({ items: [{ code: "7408" }] }),
      company: async () => ({ gst_registered: true }),
      inventoryProducts: async () => ({ items: [] }),
      createPurchase: async payload => { submitted = payload; return { receipt_status: "PENDING" }; },
      exportPurchaseRegisterCsv: async filters => { exported = filters; throw new Error("Export failed"); },
    };
    const { PurchasesPage } = load("pages/PurchasesPage.tsx", {
      react, "../api": { api },
      "../features/drafts": { useDraftState: (key, initial) => react.useState(
        key === "PurchasesPage.form" ? { ...initial, vendor_party_id: "vendor" } :
        key === "PurchasesPage.lines" ? [{ description: "Item", hsn: "7408", quantity: 1, rate: 100, gst_rate: 18 }] : initial) },
      "../features/postingKey": { postingKey: () => "key" },
      "../features/purchaseGstReview": { purchaseGstReviewEnabled: () => enabled },
      "../features/taxTotals": { calculateLineTotals: () => ({ subtotal: 100, gstTotal: 18, total: 118 }) },
      "../features/stores": { StoreSelect: component, useStores: () => ({ stockStores: [], selectedId: "", error: "" }) },
      "../components/TaxLinesEditor": { TaxLinesEditor: component, newTaxLine: () => ({}) },
      "../components/Notifications": { FloatingAlert: component },
      "../components/HistoryDateFilter": { HistoryDateFilter: component, ALL_DATES: { from: "", to: "" } },
      "../components/PortalHomeLink": { PortalHomeLink: component },
      "../components/PartySelect": { PartySelect: component },
      "../components/Attachments": { AttachmentPicker: component, AttachmentManager: component },
      "../components/DeleteTransactionDialog": { DeleteTransactionDialog: component },
      "../components/CancelDocumentDialog": { CancelDocumentDialog: component },
      "../features/auth": { useAuth: () => ({ user: { role: "owner" } }) },
      "../features/deletions": { canDeleteTransactions: () => true },
    });

    await test("test GST purchase posts selected accounts only after explicit confirmation", async () => {
      const states = [], refs = [], effects = [];
      let cursor = 0, submitted, paymentSubmitted, refunded, confirmations = 0, paymentsEnabled = false;
      const react = {
        useState(initial) {
          const i = cursor++;
          if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
          return [states[i], action => { states[i] = typeof action === "function" ? action(states[i]) : action; }];
        },
        useRef(initial) { const i = cursor++; return refs[i] ||= { current: initial }; },
        useEffect(effect) { const i = cursor++; effects[i] = effect; },
      };
      const accountRows = [
        { id: "payable", code: "AP", name: "Payable", account_type: "liability", is_active: true },
        { id: "expense", code: "EXP", name: "Expense", account_type: "expense", is_active: true },
        { id: "cgst", code: "CGST", name: "CGST", account_type: "asset", is_active: true },
        { id: "sgst", code: "SGST", name: "SGST", account_type: "asset", is_active: true },
      ];
      const api = {
        parties: async () => ({ items: [] }), accounts: async () => ({ items: [] }),
        company: async () => ({ gst_registered: true }),
        purchases: async () => ({ items: [
          { id: "linked", bill_number: "LINKED", total: 118, amount_paid: 0, balance_amount: 118,
            status: "POSTED", receipt_status: "PENDING", test_purchase_gst_voucher_id: "voucher" },
          { id: "paid", bill_number: "PAID", total: 118, amount_paid: 118, balance_amount: 0,
            status: "POSTED", receipt_status: "PENDING", test_purchase_gst_voucher_id: "voucher2" },
          { id: "legacy", bill_number: "LEGACY", total: 118, amount_paid: 0, balance_amount: 118,
            status: "POSTED", receipt_status: "PENDING" },
        ] }), hsnMasters: async () => ({ items: [{ code: "9983" }] }),
        inventoryProducts: async () => ({ items: [] }),
        createPurchase: async () => { throw new Error("Must not use legacy posting"); },
        addPurchasePayment: async (_id, payload) => { paymentSubmitted = payload; },
        purchasePayments: async () => ({ items: [{ id: "payment", amount: 118, payment_date: "2026-01-02",
          payment_mode: "bank", account_name: "Bank", reversed_at: null, test_gst_transaction_id: "transaction" }] }),
        reverseAccountTransaction: async (id, payload) => { refunded = { id, date: payload.transaction_date }; },
      };
      const { PurchasesPage } = load("pages/PurchasesPage.tsx", {
        window: { confirm: () => { confirmations++; return true; } },
        react, "../api": { api },
        "../features/drafts": { useDraftState: (key, initial) => react.useState(
          key === "PurchasesPage.form" ? { ...initial, vendor_party_id: "vendor", bill_number: "B1", receipt_type: "SERVICE" } :
          key === "PurchasesPage.lines" ? [{ description: "Consulting", hsn: "9983", quantity: 1, rate: 100, gst_rate: 18 }] :
          key === "PurchasesPage.gstReview" ? { treatment: "recoverable_input_tax", cgst: "9", sgst: "9", igst: "0" } : initial) },
        "../features/postingKey": { postingKey: () => "key" },
        "../features/purchaseGstReview": { purchaseGstReviewEnabled: () => true },
        "../features/generalLedger": { ledgerPurchasesEnabled: () => false, testPurchaseGstEnabled: () => true, testPurchaseGstPaymentsEnabled: () => paymentsEnabled, ledgerRequest: async (url, options) => {
          if (url === "/accounts") return accountRows;
          submitted = JSON.parse(options.body);
          return { purchase: { id: "purchase", receipt_status: "PENDING" }, voucher_id: "voucher", replayed: false, scope: "test_only" };
        } },
        "../features/taxTotals": { calculateLineTotals: () => ({ subtotal: 100, gstTotal: 18, total: 118 }) },
        "../features/stores": { StoreSelect: component, useStores: () => ({ stockStores: [], selectedId: "", error: "" }) },
        "../components/TaxLinesEditor": { TaxLinesEditor: component, newTaxLine: () => ({}) },
        "../components/Notifications": { FloatingAlert: component },
        "../components/HistoryDateFilter": { HistoryDateFilter: component, ALL_DATES: { from: "", to: "" } },
        "../components/PortalHomeLink": { PortalHomeLink: component },
        "../components/PartySelect": { PartySelect: component },
        "../components/Attachments": { AttachmentPicker: component, AttachmentManager: component },
        "../components/DeleteTransactionDialog": { DeleteTransactionDialog: component },
        "../components/CancelDocumentDialog": { CancelDocumentDialog: component },
        "../features/auth": { useAuth: () => ({ user: { role: "owner" } }) },
        "../features/deletions": { canDeleteTransactions: () => true },
      });
      const render = () => { cursor = 0; return PurchasesPage(); };
      let tree = render();
      const toggle = nodes(tree).find(node => node.type === "label" &&
        JSON.stringify(node.props.children).includes("Post this service purchase to the GST ledger"));
      nodes(toggle).find(node => node.type === "input").props.onChange({ target: { checked: true } });
      tree = render();
      for (const effect of effects) if (effect) effect();
      await flush();
      tree = render();
      const linked = nodes(tree).find(node => node.type === "tr" && node.key === "linked");
      const legacy = nodes(tree).find(node => node.type === "tr" && node.key === "legacy");
      assert.ok(JSON.stringify(linked).includes("GST ledger linked"));
      for (const action of ["Pay", "Confirm Receipt", "Delete"]) {
        assert.ok(!nodes(linked).some(node => node.type === "button" && node.props.children === action));
        assert.ok(nodes(legacy).some(node => node.type === "button" && node.props.children === action));
      }
      assert.ok(nodes(linked).some(node => node.type === "button" && node.props.children === "Cancel Bill"));
      const paid = nodes(tree).find(node => node.type === "tr" && node.key === "paid");
      assert.ok(nodes(paid).some(node => node.type === "button" && node.props.children === "View payments"));
      assert.ok(!nodes(paid).some(node => node.type === "button" && node.props.children === "Cancel Bill"));
      await nodes(tree).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
      assert.equal(submitted, undefined);
      for (const [label, value] of [["Payable", "payable"], ["Expense", "expense"],
        ["CGST input", "cgst"], ["SGST input", "sgst"]]) {
        tree = render();
        const field = nodes(tree).find(node => node.type === "label" &&
          Array.isArray(node.props.children) && node.props.children[0] === label);
        nodes(field).find(node => node.type === "select").props.onChange({ target: { value } });
      }
      tree = render();
      const confirmation = nodes(tree).find(node => node.type === "label" &&
        JSON.stringify(node.props.children).includes("I confirm this is a service purchase"));
      nodes(confirmation).find(node => node.type === "input").props.onChange({ target: { checked: true } });
      await nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
      assert.equal(submitted.confirmation, "POST TEST GST PURCHASE ONLY");
      assert.equal(submitted.purchase.gst_review.cgst, "9");
      assert.equal(submitted.payable_account_id, "payable");
      assert.equal(submitted.igst_account_id, null);
      paymentsEnabled = true;
      tree = render();
      const payablePurchase = nodes(tree).find(node => node.type === "tr" && node.key === "linked");
      nodes(payablePurchase).find(node => node.type === "button" && node.props.children === "Pay").props.onClick();
      tree = render();
      const warning = nodes(tree).find(node => node.type === "label" &&
        JSON.stringify(node.props.children).includes("requires a whole refund"));
      assert.ok(warning);
      let save = nodes(tree).find(node => node.type === "button" && node.props.children === "Save Payment");
      assert.equal(save.props.disabled, true);
      const paymentForm = nodes(tree).find(node => node.type === "form" && nodes(node).includes(save));
      await paymentForm.props.onSubmit({ preventDefault() {} });
      assert.equal(paymentSubmitted, undefined);
      nodes(warning).find(node => node.type === "input").props.onChange({ target: { checked: true } });
      tree = render();
      save = nodes(tree).find(node => node.type === "button" && node.props.children === "Save Payment");
      assert.equal(save.props.disabled, false);
      let form = nodes(tree).find(node => node.type === "form" && nodes(node).includes(save));
      const mode = nodes(nodes(form).find(node => node.type === "label" && [].concat(node.props.children).includes("Payment Mode")))
        .find(node => node.type === "select");
      mode.props.onChange({ target: { value: "bank" } });
      form = nodes(render()).find(node => node.type === "form" &&
        nodes(node).some(child => child.type === "button" && child.props.children === "Save Payment"));
      const account = nodes(form).find(node => node.type === "label" && nodes(node).some(child => child.type === "select"));
      nodes(account).find(node => node.type === "select").props.onChange({ target: { value: "bank" } });
      form = nodes(render()).find(node => node.type === "form" &&
        nodes(node).some(child => child.type === "button" && child.props.children === "Save Payment"));
      await form.props.onSubmit({ preventDefault() {} });
      assert.equal(paymentSubmitted.amount, 118);
      assert.equal(paymentSubmitted.account_id, "bank");
      tree = render();
      nodes(nodes(tree).find(node => node.type === "tr" && node.key === "paid"))
        .find(node => node.type === "button" && node.props.children === "View payments").props.onClick();
      render();
      for (const effect of effects) if (effect) effect();
      await flush();
      tree = render();
      const refund = nodes(tree).find(node => node.type === "button" && node.props.children === "Record full refund");
      assert.ok(refund);
      refund.props.onClick();
      assert.equal(confirmations, 0);
      assert.equal(refunded, undefined);
      const dateLabel = nodes(tree).find(node => node.type === "label" &&
        JSON.stringify(node.props.children).includes("Actual refund date"));
      nodes(dateLabel).find(node => node.type === "input").props.onChange({ target: { value: "2026-01-03" } });
      nodes(render()).find(node => node.type === "button" && node.props.children === "Record full refund").props.onClick();
      await flush();
      assert.equal(confirmations, 1);
      assert.deepEqual(refunded, { id: "transaction", date: "2026-01-03" });
    });
    const render = () => { cursor = 0; return PurchasesPage(); };
    render(); effects[0](); await flush();
    const linesIndex = states.findIndex(value => Array.isArray(value) && value[0] && "description" in value[0]);
    let tree = render();
    nodes(tree).find(node => node.type === "button" &&
      node.props.children === "Purchase register — GST as entered").props.onClick();
    await flush();
    assert.equal(exported.entered_gst_only, true);
    assert.equal(exported.all_dates, true);
    const select = nodes(tree).find(node => node.type === "select" && nodes(node).some(child => child.props?.value === "recoverable_input_tax"));
    assert.equal(select.props.value, "");
    select.props.onChange({ target: { value: "recoverable_input_tax" } });
    tree = render();
    await nodes(tree).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
    assert.equal(submitted, undefined);
    tree = render();
    assert.ok(JSON.stringify(tree).includes("Enter CGST, SGST and IGST"));
    for (const [label, value] of [["CGST", "9.01"], ["SGST", "8.99"], ["IGST", "0"]]) {
      tree = render();
      const field = nodes(tree).find(node => node.type === "label" && node.props.children?.[0] === label);
      nodes(field).find(node => node.type === "input").props.onChange({ target: { value } });
    }
    await nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
    assert.deepEqual(JSON.parse(JSON.stringify(submitted.gst_review)), {
      treatment: "recoverable_input_tax", cgst: "9.01", sgst: "8.99", igst: "0",
    });
    // A review saved by a previously enabled browser must not affect legacy posting.
    const reviewIndex = states.findIndex(value => value && value.treatment === "");
    states[reviewIndex] = { treatment: "recoverable_input_tax", cgst: "invalid", sgst: "", igst: "" };
    const formIndex = states.findIndex(value => value && value.receipt_type === "PRODUCT" && "vendor_party_id" in value);
    states[formIndex] = { ...states[formIndex], vendor_party_id: "vendor" };
    states[linesIndex] = [{ description: "Item", hsn: "7408", quantity: 1, rate: 100, gst_rate: 18 }];
    enabled = false;
    tree = render();
    assert.ok(!JSON.stringify(tree).includes("GST accounting review"));
    assert.ok(!JSON.stringify(tree).includes("GST review"));
    assert.ok(!JSON.stringify(tree).includes("legacy state-based estimates"));
    assert.ok(!nodes(tree).some(node => node.type === "button" &&
      node.props.children === "Purchase register — GST as entered"));
    submitted = undefined;
    await nodes(tree).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
    assert.ok(submitted, "Disabled review must not block a legacy purchase");
    assert.equal(Object.hasOwn(submitted, "gst_review"), false);
});

test("with the books on, a goods bill with a new product posts to the books with standard accounts and repeats errors", async () => {
  const states = [], refs = [], effects = [];
  let cursor = 0, posted;
  const react = {
    useState(initial) {
      const i = cursor++;
      if (!(i in states)) states[i] = typeof initial === "function" ? initial() : initial;
      return [states[i], action => { states[i] = typeof action === "function" ? action(states[i]) : action; }];
    },
    useRef(initial) { const i = cursor++; return refs[i] ||= { current: initial }; },
    useEffect(effect) { const i = cursor++; effects[i] = effect; },
  };
  const api = {
    company: async () => ({ gst_registered: true }), parties: async () => ({ items: [] }),
    accounts: async () => ({ items: [{ id: "upi", name: "HDFC UPI", payment_channel: "upi" }] }),
    purchases: async () => ({ items: [] }), hsnMasters: async () => ({ items: [{ code: "123456", gst_rate: 18 }] }),
    inventoryProducts: async () => ({ items: [] }),
    createPurchase: async () => { throw new Error("Must post through the books"); },
  };
  const { PurchasesPage } = load("pages/PurchasesPage.tsx", {
    react, "../api": { api },
    "../features/drafts": { useDraftState: (key, initial) => react.useState(
      key === "PurchasesPage.form" ? { ...initial, vendor_party_id: "vendor", purchase_date: "2026-05-01", amount_paid: "3500", payment_mode: "upi", account_id: "upi" } :
      key === "PurchasesPage.lines" ? [{ description: "Brass plate", hsn: "123456", quantity: 1, rate: 3500, gst_rate: 18, new_product: true }] :
      key === "PurchasesPage.gstReview" ? { treatment: "recoverable_input_tax", cgst: "315", sgst: "315", igst: "0" } : initial) },
    "../features/postingKey": { postingKey: () => "key" },
    "../features/purchaseGstReview": { purchaseGstReviewEnabled: () => true },
    "../features/generalLedger": { ledgerPurchasesEnabled: () => true, testPurchaseGstEnabled: () => false, testPurchaseGstPaymentsEnabled: () => false,
      ledgerRequest: async (url, options) => {
        if (url === "/accounts") return [];
        posted = { url, body: JSON.parse(options.body) };
        return { purchase: { id: "purchase", receipt_status: "RECEIVED" }, voucher_id: "voucher", scope: "test_only" };
      } },
    "../features/taxTotals": { calculateLineTotals: () => ({ subtotal: 3500, gstTotal: 630, total: 4130 }) },
    "../features/stores": { StoreSelect: component, useStores: () => ({ stockStores: [], selectedId: "store", error: "" }) },
    "../components/TaxLinesEditor": { TaxLinesEditor: component, newTaxLine: () => ({}) },
    "../components/Notifications": { FloatingAlert: component },
    "../components/HistoryDateFilter": { HistoryDateFilter: component, ALL_DATES: { from: "", to: "" } },
    "../components/PortalHomeLink": { PortalHomeLink: component },
    "../components/PartySelect": { PartySelect: component },
    "../components/Attachments": { AttachmentPicker: component, AttachmentManager: component },
    "../components/DeleteTransactionDialog": { DeleteTransactionDialog: component },
    "../components/CancelDocumentDialog": { CancelDocumentDialog: component },
    "../features/auth": { useAuth: () => ({ user: { role: "owner" } }) },
    "../features/deletions": { canDeleteTransactions: () => true },
  });
  const render = () => { cursor = 0; return PurchasesPage(); };
  render();
  for (const effect of effects) if (effect) effect();
  await flush();
  const formIndex = states.findIndex(value => value && value.purchase_date === "2026-05-01");
  const alertKey = tree => nodes(tree).find(node => node.type === component && /future/.test(String(node.props.children)))?.key;
  states[formIndex] = { ...states[formIndex], purchase_date: "2026-05-13" };
  await nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
  const firstKey = alertKey(render());
  await nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
  const secondKey = alertKey(render());
  assert.ok(firstKey && secondKey && firstKey !== secondKey, "the same error must show again on every click");
  assert.equal(posted, undefined);
  states[formIndex] = { ...states[formIndex], purchase_date: "2026-05-01" };
  await nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
  assert.equal(posted.url, "/product-purchases");
  assert.equal(posted.body.payable_account_id, null);
  assert.equal(posted.body.inventory_account_id, null);
  assert.equal(posted.body.purchase.received_now, true);
  assert.equal(posted.body.purchase.lines[0].new_product, true);
  assert.equal(posted.body.purchase.purchase_date, "2026-05-01");
  assert.equal(posted.body.purchase.payment_mode, "upi");
  assert.match(JSON.stringify(render()), /Purchase saved/);
});
