const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const vm = require("node:vm");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

const source = file => readFileSync(path.join(__dirname, "..", "src", ...file.split("/")), "utf8");
function load(file, overrides = {}) {
  const exports = {};
  const compiled = ts.transpileModule(source(file), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  vm.runInNewContext(compiled, { exports, window: overrides.window, document: overrides.document, Node: overrides.Node,
    require: name => overrides[name] || (name === "../features/useDismissOutside" ? { useDismissOutside() {} }
      : name === "./booksMode" ? { ledgerScreensOn: () => false } : require(name)) });
  return exports;
}
const navigation = load("features/portalNavigation.ts");
const Link = ({ to, children, ...props }) => React.createElement("a", { ...props, href: to }, children);

test("online operations come first and provider setup has a separate admin menu", () => {
  const owner = navigation.visiblePortalEntries({ role: "owner", modules: [] });
  assert.equal(owner.filter(entry => entry.group === "Operations")[0].path, "/portal/checkout");
  assert.equal(owner.find(entry => entry.path === "/portal/checkout-setup").group, "Admin");
  for (const route of ["/portal/masters/hsn", "/portal/masters/brands", "/portal/masters/categories"]) {
    assert.equal(owner.find(entry => entry.path === route).group, "Operations");
  }
  assert.ok(!owner.some(entry => entry.path === "/portal/masters"));
  const portal = source("pages/PortalPage.tsx");
  for (const [route, module] of [["/portal/masters/brands", "inventory"], ["/portal/masters/categories", "inventory"], ["/portal/masters/hsn", "masters"]]) {
    assert.equal(navigation.portalEntries.find(entry => entry.path === route).module, module);
  }
  assert.ok(!navigation.portalEntries.some(entry => entry.label === "Master Data"));
  const staff = navigation.visiblePortalEntries({ role: "staff", modules: ["orders"] });
  assert.ok(!staff.some(entry => ["/portal/checkout", "/portal/checkout-setup"].includes(entry.path)));
  assert.match(source("App.tsx"), /path="\/portal\/checkout-setup" element={<CheckoutAdminPage key="setup" setupOnly/);
  assert.match(portal, /\["Operations", "Accounting", "Admin"\] as const\)\.map/);
  assert.match(portal, /visiblePortalEntries\(auth\.user\)/);
  assert.match(source("styles.css"), /\.checkout-orders-heading select \{ width: 100%; min-width: 0; max-width: 100%; \}/);
});

test("order management and provider setup render separately and retain administrator access", () => {
  const render = (setupOnly, role = "owner", shipping = "shiprocket") => {
    const { CheckoutAdminPage } = load("pages/CheckoutAdminPage.tsx", {
      "../components/CursorPagination": { CursorPagination: () => null },
      "../components/HistoryDateFilter": { HistoryDateFilter: () => null, ALL_DATES: {from: "", to: ""} },
      "../features/auth": { useAuth: () => ({ user: { role, company_name: "Example", tenant_slug: "example" } }) },
      "../features/shop": { orderStatus: value => value },
      "../components/OrderActions": { useStoresAndAccounts: () => ({ stores: [], accounts: [] }), ShiprocketPanel: () => null, emptyPackage: {} },
      "../components/OrderItems": { OrderItems: () => null },
      "../components/DeleteTransactionDialog": { DeleteTransactionDialog: () => null },
      "../components/Notifications": { FloatingAlert: () => null },
      "react-router-dom": { Link },
      react: { ...React, useState: initial => [
        initial && typeof initial === "object" && "shipping_provider" in initial ? { ...initial, shipping_provider: shipping } : initial,
        () => {},
      ] },
      window: { location: { origin: "https://example.test", hostname: "example.test", protocol: "https:" } },
    });
    return renderToStaticMarkup(React.createElement(CheckoutAdminPage, { setupOnly }));
  };
  const orders = render(false);
  assert.match(orders, /<h1>Online Orders<\/h1>/);
  assert.match(orders, /aria-pressed="true"[^>]*>[\s\S]*?Manage orders/);
  assert.match(orders, /COD settlements/);
  assert.match(orders, /Enquiries/);
  assert.doesNotMatch(orders, /Connect Razorpay payments|Razorpay key secret|Setup &amp; activation/);
  const setup = render(true);
  assert.match(setup, /Payments &amp; Delivery Setup/);
  assert.match(setup, /Connect Razorpay payments/);
  assert.match(setup, /href="\/portal\/checkout"/);
  assert.doesNotMatch(setup, /Loading orders|Shopper orders|aria-pressed/);
  assert.match(render(true, "staff"), /Workspace administrator access is required/);
  assert.match(render(false, "staff"), /Workspace administrator access is required/);
  const self = render(true, "owner", "self");
  assert.match(self, /No Shiprocket account is required/);
  assert.match(self, /Flat shipping charge/);
  assert.doesNotMatch(self, /Shiprocket API-user password|Shiprocket API-user email|Check Shiprocket connection/);
});

test("self-shipping dispatch sends optional manual tracking without calling a shipping provider", async () => {
  const calls = [], errors = [];
  const { OrderActions } = load("components/OrderActions.tsx", {
    react: { ...React, useState: initial => [initial, () => {}], useEffect: () => {} },
    "../features/shop": { paymentLabel: value => value, accountRequest: async (...args) => { calls.push(args); } },
    "../api": {},
  });
  const order = { id: "order", status: "confirmed", payment_method: "cod", fulfilment_method: "delivery",
    shipping_provider: "self", ship_from_store_id: "warehouse", courier: "Own courier", awb: "TRACK-1" };
  const props = { order, stores: [{ id: "warehouse", holds_stock: true, is_active: true }], accounts: [],
    locked: false, onDone: async () => {}, onError: message => errors.push(message) };
  const element = OrderActions(props);
  const find = node => {
    if (!node || typeof node !== "object") return null;
    if (node.type === "button" && node.props.children === "Dispatch & invoice") return node;
    for (const child of React.Children.toArray(node.props?.children)) {
      const found = find(child);
      if (found) return found;
    }
    return null;
  };
  const button = find(element);
  assert.ok(button);
  button.props.onClick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "/orders/order/dispatch");
  assert.deepEqual(JSON.parse(calls[0][1].body), { ship_from_store_id: "warehouse", courier: "Own courier", awb: "TRACK-1" });
  assert.deepEqual(errors.filter(Boolean), []);
  const html = renderToStaticMarkup(element);
  assert.match(html, /Self-shipping \/ own courier/);
  assert.match(html, /Courier \/ delivery service \(optional\)/);
  const providerHtml = renderToStaticMarkup(OrderActions({ ...props, order: { ...order, shipping_provider: "shiprocket" } }));
  assert.doesNotMatch(providerHtml, /Courier \/ delivery service \(optional\)/);
});

test("desktop and mobile navigation share direct links and respect module/role access", () => {
  const owner = navigation.visiblePortalEntries({ role: "owner", modules: [] });
  for (const route of ["/portal/billing", "/portal/inventory", "/portal/masters/brands",
    "/portal/masters/categories", "/portal/team", "/portal/parties", "/portal/ai"]) {
    assert.ok(owner.some(entry => entry.path === route));
  }
  const staff = navigation.visiblePortalEntries({ role: "staff", modules: ["billing"] });
  assert.ok(staff.some(entry => entry.path === "/portal/billing"));
  assert.ok(!staff.some(entry => entry.path === "/portal/team" || entry.path === "/portal/parties"));
  assert.equal(owner.find(entry => entry.path === "/portal/parties").label, "Contacts");
  const { PortalNavigation, TenaliLauncher } = load("components/PortalNavigation.tsx", {
    "../features/auth": { useAuth: () => ({ user: { role: "owner" } }) },
    "../features/portalNavigation": navigation,
    "react-router-dom": { useLocation: () => ({ pathname: "/portal/inventory" }),
      NavLink: ({ to, children, className, end, ...props }) => React.createElement(Link, { to, ...props }, children) },
  });
  const desktop = renderToStaticMarkup(React.createElement(PortalNavigation));
  const mobile = renderToStaticMarkup(React.createElement(PortalNavigation, { mobile: true }));
  assert.match(desktop, /portal-sidebar/);
  assert.match(desktop, /portal-sidebar-compact/);
  assert.match(desktop, /aria-label="Expand workspace menu" aria-expanded="false"/);
  assert.match(desktop, /aria-label="Operations"/);
  assert.match(desktop, /aria-label="Dashboard"/);
  assert.match(desktop, /aria-label="Tenali AI"/);
  assert.match(mobile, /portal-mobile-links/);
  assert.equal(desktop.match(/href=/g).length, mobile.match(/href=/g).length);
  const adminPaths = ["/portal/company", "/portal/stores", "/portal/team", "/portal/storefront-design",
    "/portal/domains", "/portal/policies", "/portal/checkout-setup", "/portal/online-customers", "/portal/audit"];
  for (const html of [desktop, mobile]) {
    const adminLinks = [...html.matchAll(/href="([^"]+)"/g)].map(match => match[1]).filter(href => adminPaths.includes(href));
    assert.deepEqual(adminLinks, adminPaths);
  }
  const launcher = renderToStaticMarkup(React.createElement(TenaliLauncher));
  assert.match(launcher, /href="\/portal\/ai"/);
  assert.match(launcher, /src="\/tenali-assistant.png"/);
  const groups = [...mobile.matchAll(/<details class="portal-nav-group"( open="")?><summary[^>]*><span class="portal-nav-label">([^<]+)/g)];
  assert.deepEqual(groups.map(group => group[2]), ["Operations", "Accounting", "Admin", "My Workspace"]);
  assert.deepEqual(groups.filter(group => group[1]).map(group => group[2]), ["Operations"]);
  assert.deepEqual(Array.from(navigation.portalEntries.filter(entry => !entry.group), entry => entry.label), ["Dashboard", "Tenali AI"]);
});

test("AI app help links only known internal destinations; HTML and external links remain text", () => {
  const { AssistantMessage } = load("components/AssistantMessage.tsx", {
    "../features/portalNavigation": navigation,
    "../features/aiMessages": load("features/aiMessages.ts"),
    "react-router-dom": { Link },
  });
  const html = renderToStaticMarkup(React.createElement(AssistantMessage, {
    content: 'Open [Contacts](/portal/parties). [Master Data](/portal/masters). [Bad](javascript:alert(1)) <script>x</script> [Unknown](/portal/unknown)',
  }));
  assert.match(html, /href="\/portal\/parties"/);
  assert.match(html, /href="\/portal\/masters"/);
  assert.equal((html.match(/<a /g) || []).length, 2);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
});

test("responsive workspace shell keeps module links in the mobile menu and AI launcher off the AI page", () => {
  assert.match(source("features/auth.tsx"), /portal-shell/);
  assert.match(source("features/auth.tsx"), /<aside><PortalNavigation\/><\/aside>/);
  assert.match(source("features/auth.tsx"), /location\.pathname !== "\/portal\/ai"/);
  assert.match(source("components/Header.tsx"), /<PortalNavigation mobile \/>/);
  assert.match(source("components/Header.tsx"), /aria-controls="header-navigation"/);
  assert.match(source("styles.css"), /\.portal-shell > aside \{ display: none; \}/);
  assert.match(source("workspace-theme.css"), /\.portal-shell, \.portal-shell-home \{ display: block; \}/);
  assert.match(source("workspace-theme.css"), /\.portal-sidebar \{[^}]*height: 100%;[^}]*align-content: start;[^}]*overflow-y: auto;/);
});

test("groups without permitted entries are omitted and the active nested module opens its group", () => {
  const render = (user, pathname) => {
    const { PortalNavigation } = load("components/PortalNavigation.tsx", {
      "../features/auth": { useAuth: () => ({ user }) },
      "../features/portalNavigation": navigation,
      "react-router-dom": { useLocation: () => ({ pathname }),
        NavLink: ({ to, children }) => React.createElement(Link, { to }, children) },
    });
    return renderToStaticMarkup(React.createElement(PortalNavigation, { mobile: true }));
  };
  const restricted = render({ role: "staff", modules: ["billing"] }, "/portal/billing");
  assert.doesNotMatch(restricted, /aria-label="Admin"/);
  assert.match(restricted, /<details class="portal-nav-group" open=""><summary[^>]*aria-label="Operations"/);
  const nested = render({ role: "owner" }, "/portal/masters/categories/");
  assert.match(nested, /<details class="portal-nav-group" open=""><summary[^>]*aria-label="Operations"/);
  assert.doesNotMatch(nested, /open=""><summary[^>]*aria-label="Admin"/);
});

test("master links show only accessible product and tax data", () => {
  const render = user => {
    const { MastersNavigation } = load("components/MastersNavigation.tsx", {
      "../features/auth": { useAuth: () => ({ user }) },
      "../features/portalNavigation": navigation,
      "react-router-dom": { Link },
    });
    return renderToStaticMarkup(React.createElement(MastersNavigation, { current: "brands" }));
  };
  const owner = render({ role: "owner", modules: [] });
  assert.match(owner, /href="\/portal\/masters\/hsn"/);
  assert.match(owner, /aria-current="page" href="\/portal\/masters\/brands"/);
  assert.match(owner, /href="\/portal\/masters\/categories"/);
  assert.doesNotMatch(owner, /\/portal\/parties|\/portal\/company/);
  const inventory = render({ role: "staff", modules: ["inventory"] });
  assert.match(inventory, /\/portal\/masters\/brands/);
  assert.doesNotMatch(inventory, /\/portal\/masters\/hsn/);
  const masters = render({ role: "staff", modules: ["masters"] });
  assert.match(masters, /\/portal\/masters\/hsn/);
  assert.doesNotMatch(masters, /\/portal\/masters\/brands/);
});

test("launcher label is hidden until hover or keyboard focus", () => {
  const css = source("styles.css");
  assert.match(css, /\.tenali-launcher span \{[^}]*visibility: hidden; opacity: 0/);
  assert.match(css, /\.tenali-launcher:hover span, \.tenali-launcher:focus-visible span \{ visibility: visible; opacity: 1/);
  assert.match(source("components/PortalNavigation.tsx"), /aria-label="Ask Tenali AI for help"/);
  assert.match(css, /\.tenali-launcher \{[^}]*border: 0; background: transparent/);
  assert.match(css, /\.tenali-launcher img \{[^}]*object-fit: contain/);
});

test("outside pointer and keyboard focus dismiss menus without closing on an inside click", () => {
  const events = {}, closed = [];
  class Node {}
  const inside = new Node(), outside = new Node(), trigger = new Node();
  const { useDismissOutside } = load("features/useDismissOutside.ts", {
    Node, document: { addEventListener: (name, fn) => { events[name] = fn; }, removeEventListener() {} },
    react: { ...React, useRef: value => ({ current: value }), useEffect: fn => fn() },
  });
  useDismissOutside({ current: { contains: node => node === inside } }, () => closed.push(true), true,
    { current: { contains: node => node === trigger } });
  events.pointerdown({ target: inside });
  assert.equal(closed.length, 0);
  events.pointerdown({ target: trigger });
  assert.equal(closed.length, 0);
  events.pointerdown({ target: outside });
  events.focusin({ target: outside });
  assert.equal(closed.length, 2);
});

test("launcher grows from its bottom-right corner on hover and keyboard focus with reduced-motion support", () => {
  const css = source("styles.css");
  assert.match(css, /\.tenali-launcher img \{[^}]*transform-origin: bottom right;[^}]*transition: transform 450ms/);
  assert.match(css, /\.tenali-launcher:hover img, \.tenali-launcher:focus-visible img \{ transform: scale\(2\.5\); \}/);
  assert.match(css, /@media \(prefers-reduced-motion: reduce\) \{\s*\.tenali-launcher img \{ transition: none; \}/);
});

test("ledger-only screens show only when the workspace keeps full books", () => {
  const user = { role: "owner", modules: [] };
  const off = navigation.visiblePortalEntries(user);
  for (const route of ["/portal/general-ledger", "/portal/accounting/vouchers", "/portal/accounting/statements"]) {
    assert.ok(!off.some(entry => entry.path === route), `${route} is hidden in simple accounting`);
  }
  for (const route of ["/portal/accounts", "/portal/business-payments", "/portal/settlements", "/portal/reports"]) {
    assert.ok(off.some(entry => entry.path === route), `${route} stays in simple accounting`);
  }
  const enabled = load("features/portalNavigation.ts", { "./booksMode": { ledgerScreensOn: () => true } });
  assert.ok(enabled.visiblePortalEntries(user).some(entry => entry.path === "/portal/general-ledger"));
  assert.ok(!enabled.visiblePortalEntries({ role: "staff", modules: ["billing"] }).some(entry => entry.path === "/portal/general-ledger"));
});

test("accountants see finance modules without administrator destinations", () => {
  const enabled = load("features/portalNavigation.ts", { "./booksMode": { ledgerScreensOn: () => true } });
  const accountant = enabled.visiblePortalEntries({
    role: "accountant",
    modules: ["accounts", "purchases", "reports", "settlements"],
  });
  for (const route of ["/portal/general-ledger", "/portal/accounts", "/portal/purchases",
    "/portal/reports", "/portal/settlements"]) {
    assert.ok(accountant.some(entry => entry.path === route), `${route} should be visible`);
  }
  for (const route of ["/portal/team", "/portal/stores", "/portal/company", "/portal/billing",
    "/portal/inventory", "/portal/checkout"]) {
    assert.ok(!accountant.some(entry => entry.path === route), `${route} should be hidden`);
  }
});

test("every Accounting menu screen has a top tab, grouped into record, reports and setup", () => {
  const help = load("components/AccountingHelp.tsx", {
    "../api": { api: {} },
    "../features/auth": { useAuth: () => ({ user: null }) },
    "../features/booksMode": { useBooksMode: () => ({ status: null, ledgerScreens: true, booksOn: true }) },
    "../features/portalNavigation": navigation,
    "../styles/accounting.css": {},
  });
  const tabs = help.accountingScreens.map(screen => screen.path);
  const menu = navigation.portalEntries.filter(entry => entry.group === "Accounting").map(entry => entry.path);
  assert.equal(JSON.stringify(menu.filter(path => !tabs.includes(path))), "[]");
  assert.equal(help.accountingSections.map(section => section.title).join("|"), "Record|Reports|Setup & help");
  assert.ok(!navigation.portalEntries.some(entry => entry.path === "/portal/setup"));
});

test("first-day setup is complete once business, shop, books, bank and links are done; loans are optional", () => {
  const progress = load("features/setupProgress.ts", { "../api": { api: {} } });
  const company = { company_name: "Acme", address: "Chennai", gst_registered: false };
  const stores = [{ is_active: true, kind: "offline" }];
  const books = { books_on: true, loan_accounts: [], money_accounts: [
    { kind: "bank", store_name: null, linked: true, balance: 0 }, { kind: "cash", store_name: "Shop", linked: true, balance: 0 }] };
  const done = (status, shops = stores) => progress.setupComplete(progress.setupStepsDone(company, shops, status), status);
  assert.equal(done(books), true);
  const unlinked = { ...books, money_accounts: [{ ...books.money_accounts[0], linked: false }] };
  assert.equal(done(unlinked), false);
  assert.equal(done(books, []), false);
  assert.equal(done({ ...books, money_accounts: [books.money_accounts[1]] }), false);
});

test("simple accounting has its own first-day steps without opening the books or checking ledger links", () => {
  const progress = load("features/setupProgress.ts", { "../api": { api: {} } });
  const company = { company_name: "Acme", address: "Chennai", gst_registered: false };
  const stores = [{ is_active: true, kind: "offline" }];
  const simple = { books_on: false, mode_choice: "simple", needs_choice: false, loan_accounts: [], money_accounts: [
    { kind: "bank", store_name: null, linked: false, balance: 0 }] };
  const keys = steps => steps.map(step => step.key).join(",");
  assert.equal(keys(progress.setupSteps(simple)), "welcome,business,shops,lists,banks,money,ready");
  assert.equal(progress.setupComplete(progress.setupStepsDone(company, stores, simple), simple), true);
  const planned = { ...simple, mode_choice: "books" };
  assert.equal(keys(progress.setupSteps(planned)), "welcome,business,shops,lists,banks,books,money,check,ready");
  assert.equal(progress.setupComplete(progress.setupStepsDone(company, stores, planned), planned), false);
});
