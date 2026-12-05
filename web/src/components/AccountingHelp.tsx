import { useEffect, useRef } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useAuth } from "../features/auth";
import { generalLedgerEnabled } from "../features/generalLedger";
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
    { path: "/portal/accounting/returns", label: "Sales returns", module: "accounts", ledger: true },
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
      const screens = section.screens.filter(screen => user ? canSeePortalEntry(user, screen) : !screen.ledger || generalLedgerEnabled());
      return screens.length ? <div key={section.title} className="acct-tab-group">
        <span className="acct-tab-group-title">{section.title}<small>{section.hint}</small></span>
        <div className="acct-tab-row">{screens.map(screen =>
          <NavLink key={screen.path} to={screen.path} end
            className={({ isActive }) => isActive ? "acct-tab acct-tab-active" : "acct-tab"}>{screen.label}</NavLink>)}</div>
      </div> : null;
    })}
  </nav>;
}

/** Shows the accounting tabs once, above whichever accounting screen is open. */
export function AccountingLayout() {
  return <>
    <div className="acct-topbar"><AccountingTabs /></div>
    <Outlet />
  </>;
}
