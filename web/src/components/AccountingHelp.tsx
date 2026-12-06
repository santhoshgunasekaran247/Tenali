import { useEffect, useRef, useState } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import { api } from "../api";
import { useAuth } from "../features/auth";
import { useBooksMode } from "../features/booksMode";
import { canSeePortalEntry } from "../features/portalNavigation";
import "../styles/accounting.css";

export type HelpContent = { what: string; when: string; steps: string[]; tip?: string };

export function AccountingHelp({ title = "How to use this screen", help, open = false }:
  { title?: string; help: HelpContent; open?: boolean }) {
  return <details className="acct-help" open={open}>
    <summary>{title}</summary>
    <div className="acct-help-body">
      <p><strong>What this is:</strong> {help.what}</p>
      <p><strong>When to use it:</strong> {help.when}</p>
      <ol>{help.steps.map(step => <li key={step}>{step}</li>)}</ol>
      {help.tip ? <p className="acct-help-tip">{help.tip}</p> : null}
    </div>
  </details>;
}

type AccountingScreen = { path: string; label: string; ledger?: boolean; module: string; admin?: boolean };
type AccountingSection = { title: string; hint: string; screens: AccountingScreen[] };

/** Every accounting screen, grouped by what you do there: type entries in, look at reports, or set things up. */
export const accountingSections: AccountingSection[] = [
  { title: "Record", hint: "You type entries in here", screens: [
    { path: "/portal/accounts", label: "Cash & bank", module: "accounts" },
    { path: "/portal/business-payments", label: "Expenses", module: "accounts" },
    { path: "/portal/receivables", label: "Customer collections", module: "receivables" },
    { path: "/portal/accounting/card-settlements", label: "Card settlements", module: "accounts" },
    { path: "/portal/settlements", label: "Borrowing & lending", module: "settlements" },
    { path: "/portal/settlements/refunds", label: "Refunds", module: "settlements" },
    { path: "/portal/accounting/returns", label: "Sales returns", module: "accounts" },
    { path: "/portal/accounting/purchase-returns", label: "Purchase returns", module: "accounts", ledger: true },
    { path: "/portal/accounting/stock-writeoffs", label: "Stock write-offs", module: "accounts", ledger: true },
    { path: "/portal/accounting/store-close", label: "Store close", module: "accounts", ledger: true },
    { path: "/portal/accounting/vouchers", label: "Journal entries & day book", module: "accounts", ledger: true },
  ] },
  { title: "Reports", hint: "View only — nothing to type", screens: [
    { path: "/portal/accounting", label: "Dashboard", module: "accounts", ledger: true },
    { path: "/portal/accounting/statements", label: "Balance sheet & profit", module: "accounts", ledger: true },
    { path: "/portal/accounting/ledgers", label: "Ledgers", module: "accounts", ledger: true },
    { path: "/portal/accounting/chart", label: "Chart of accounts", module: "accounts", ledger: true },
    { path: "/portal/reports", label: "Reports & exports", module: "reports" },
  ] },
  { title: "Setup & help", hint: "Once, or when something changes", screens: [
    { path: "/portal/accounting/guide", label: "Getting started", module: "accounts" },
    { path: "/portal/accounting/bank-accounts", label: "Bank accounts setup", module: "accounts" },
    { path: "/portal/general-ledger", label: "Setup & checks", module: "accounts", ledger: true },
  ] },
];

export const accountingScreens: AccountingScreen[] = accountingSections.flatMap(section => section.screens);

export function AccountingTabs() {
  const { user } = useAuth();
  const { ledgerScreens } = useBooksMode();
  const navRef = useRef<HTMLElement>(null);
  const { pathname } = useLocation();
  useEffect(() => {
    // On phones each tab row scrolls sideways; bring the open screen's tab into view without moving the page.
    navRef.current?.querySelectorAll<HTMLElement>(".acct-tab-active").forEach(tab => {
      const row = tab.parentElement;
      if (row && row.scrollWidth > row.clientWidth) row.scrollLeft = tab.offsetLeft - row.offsetLeft - 16;
    });
  }, [pathname]);
  return <nav ref={navRef} className="acct-tabs acct-tab-groups" aria-label="Accounting screens">
    {accountingSections.map(section => {
      const screens = section.screens.filter(screen => user ? canSeePortalEntry(user, screen) : !screen.ledger || ledgerScreens);
      return screens.length ? <div key={section.title} className="acct-tab-group">
        <span className="acct-tab-group-title">{section.title}<small>{section.hint}</small></span>
        <div className="acct-tab-row">{screens.map(screen =>
          <NavLink key={screen.path} to={screen.path} end
            className={({ isActive }) => isActive ? "acct-tab acct-tab-active" : "acct-tab"}>{screen.label}</NavLink>)}</div>
      </div> : null;
    })}
  </nav>;
}

const SIMPLE_COVERS = "sales, purchases, stock, money in and out, expenses, customer dues and loans";
const BOOKS_ADD = "profit & loss, balance sheet, GST and day-end closing";

/** One line that says which way the accounts are kept here, so nobody wonders why a ledger screen is missing. */
export function AccountingModeBanner({ compact = false }: { compact?: boolean }) {
  const { user } = useAuth();
  const { status, booksOn } = useBooksMode();
  const manager = user?.role === "owner" || user?.role === "admin";
  if (!status) return null;
  if (compact) {
    const detail = booksOn ? `Every entry is also written in your ledgers, so ${BOOKS_ADD} are ready.`
      : `You keep ${SIMPLE_COVERS}. ${BOOKS_ADD[0].toUpperCase() + BOOKS_ADD.slice(1)} are part of the full books.`;
    return <span className={`acct-mode-chip ${booksOn ? "acct-mode-books" : "acct-mode-simple"}`} title={detail}>
      {booksOn ? "Full books (ledgers) on" : "Simple accounting"}</span>;
  }
  if (booksOn) {
    return <p className="acct-mode acct-mode-books" role="note">
      <strong>Full books (ledgers) on</strong>
      <span>Every entry is also written in your ledgers{status.started_from ? ` since ${status.started_from}` : ""}, so {BOOKS_ADD} are ready.</span>
    </p>;
  }
  return <p className="acct-mode acct-mode-simple" role="note">
    <strong>Simple accounting</strong>
    <span>You keep {SIMPLE_COVERS}. {BOOKS_ADD[0].toUpperCase() + BOOKS_ADD.slice(1)} are part of the full books.</span>
    {manager ? <Link className="acct-mode-link" to="/portal/setup">{status.platform_allowed === false ? "About the full books" : "Turn on full books"}</Link> : null}
  </p>;
}

/** Shown instead of a ledger-only screen while the workspace uses simple accounting. */
export function LedgerScreenOff({ label }: { label: string }) {
  const { user } = useAuth();
  const manager = user?.role === "owner" || user?.role === "admin";
  return <section className="ops-page acct-ledger-off" role="status">
    <h1>{label} is part of the full books</h1>
    <p>This workspace uses <strong>simple accounting</strong>: you record {SIMPLE_COVERS}, and every screen for those works as usual.</p>
    <p>{label} needs the full books (ledgers), where every entry is also written as a double entry so that {BOOKS_ADD} can be prepared here.</p>
    <p>{manager
      ? <>To use it, turn on the full books in <Link to="/portal/setup">First-day setup</Link>.</>
      : <>Ask the owner or an administrator if your business needs the full books.</>}</p>
  </section>;
}

/** A slim bar with the open screen; the full grouped menu opens over the page on hover, focus or tap. */
function AccountingMenu({ current }: { current?: AccountingScreen }) {
  const [open, setOpenState] = useState(false);
  const openedAt = useRef(0);
  const setOpen = (value: boolean) => { if (value && !open) openedAt.current = Date.now(); setOpenState(value); };
  const { pathname } = useLocation();
  const section = accountingSections.find(item => item.screens.some(screen => screen.path === current?.path));
  useEffect(() => { setOpenState(false); }, [pathname]);
  return <div className={`acct-menu${open ? " acct-menu-open" : ""}`} onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)}
    onFocus={() => setOpen(true)}
    onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false); }}
    onKeyDown={event => { if (event.key === "Escape") setOpen(false); }}>
    <div className="acct-menu-bar">
      <button type="button" className="acct-menu-toggle" aria-expanded={open} aria-controls="acct-menu-panel"
        onClick={() => { if (!open || Date.now() - openedAt.current > 400) setOpen(!open); }}>
        <span className="acct-menu-label">Accounting</span>
        {current ? <span className="acct-menu-current">{section ? `${section.title} › ` : ""}<strong>{current.label}</strong></span> : null}
        <span className="acct-menu-caret" aria-hidden="true">▾</span>
      </button>
      <AccountingModeBanner compact />
    </div>
    <div id="acct-menu-panel" className="acct-menu-panel" hidden={!open}>
      <AccountingTabs />
      <AccountingModeBanner />
    </div>
  </div>;
}

/** Shows the accounting tabs once, above whichever accounting screen is open. */
export function AccountingLayout() {
  const { pathname } = useLocation();
  const { status, ledgerScreens, loaded } = useBooksMode();
  useEffect(() => { if (!loaded) api.booksStatus().catch(() => undefined); }, [loaded]);
  const path = pathname.replace(/\/+$/, "").replace(/^\/c\/[^/]+/, "");
  const screen = accountingScreens.find(item => item.path === path);
  const off = Boolean(screen?.ledger && status && !ledgerScreens);
  return <>
    <div className="acct-topbar"><AccountingMenu current={screen} /></div>
    {off && screen ? <LedgerScreenOff label={screen.label} /> : <Outlet />}
  </>;
}
