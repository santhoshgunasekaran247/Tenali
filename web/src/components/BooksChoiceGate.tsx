import { useEffect, useState, type ReactNode } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { api } from "../api";
import { setBooksStatus, useBooksMode } from "../features/booksMode";
import { SETUP_CHANGED_EVENT } from "../features/setupProgress";
import type { Identity } from "../features/auth";
import { BOOKS_BENEFITS, BenefitList, RequestButton, SIMPLE_ACCOUNTING_COVERS, useOpenRequests } from "./TenantRequests";

/** Screens that record money or stock. The first time an owner or admin opens one, they choose how the accounts are kept. */
const TRANSACTION_SCREENS = ["/portal/billing", "/portal/purchases", "/portal/purchase-requests", "/portal/business-payments",
  "/portal/accounts", "/portal/receivables", "/portal/settlements", "/portal/accounting/card-settlements", "/portal/accounting/purchase-returns"];

export function isTransactionScreen(path: string) {
  const clean = path.replace(/\/+$/, "");
  return TRANSACTION_SCREENS.some(screen => clean === screen || clean.startsWith(`${screen}/`));
}

/** Keeps the books status of the signed-in workspace fresh, so menus and screens follow simple accounting or full books. */
export function useLoadBooksStatus(user: Identity | null) {
  useEffect(() => {
    if (!user) { setBooksStatus(null); return; }
    const load = () => { void api.booksStatus().catch(() => undefined); };
    load();
    window.addEventListener(SETUP_CHANGED_EVENT, load);
    return () => window.removeEventListener(SETUP_CHANGED_EVENT, load);
  }, [user?.user_id, user?.company_id]);
}

/** Before the first bill, purchase or payment, explains simple accounting and the full books once and records the choice. */
export function BooksChoiceGate({ user, children }: { user: Identity; children: ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const { status } = useBooksMode();
  const manager = user.role === "owner" || user.role === "admin";
  const asking = manager && !!status?.needs_choice && isTransactionScreen(location.pathname);
  const requests = useOpenRequests(asking && status?.platform_allowed === false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!asking || !status) return <>{children}</>;
  const allowed = status.available && status.platform_allowed !== false;
  const choose = async (mode: "simple" | "books") => {
    setBusy(true); setError("");
    try {
      await api.chooseAccountingMode(mode);
      window.dispatchEvent(new Event(SETUP_CHANGED_EVENT));
      if (mode === "books") navigate("/portal/company?tab=first-day&step=books");
    } catch (failure) { setError(failure instanceof Error ? failure.message : String(failure)); }
    finally { setBusy(false); }
  };
  return <section className="ops-page books-choice" aria-labelledby="books-choice-title">
    <h1 id="books-choice-title">Before your first entry: how should Tenali keep your accounts?</h1>
    <p className="ops-copy-note">You are asked this once. Both ways keep every bill, stock movement and rupee. Choose what suits you now;
      you can turn on the full books later.</p>
    <div className="setup-mode-cards">
      <article className="setup-mode-card">
        <h2>Simple accounting</h2>
        <p className="ops-copy-note"><strong>Best for:</strong> billing, stock, expenses and money tracking here, while your accountant
          keeps the final accounts elsewhere.</p>
        <BenefitList items={SIMPLE_ACCOUNTING_COVERS} />
        <button type="button" className="btn" disabled={busy} onClick={() => void choose("simple")}>Use simple accounting</button>
      </article>
      <article className="setup-mode-card">
        <h2>Full books (ledgers)</h2>
        <p className="ops-copy-note"><strong>Best for:</strong> keeping the complete accounts of the business in Tenali. Everything in
          simple accounting, plus:</p>
        <BenefitList items={BOOKS_BENEFITS} />
        {allowed
          ? <button type="button" className="btn light" disabled={busy} onClick={() => void choose("books")}>Use full books — open them now</button>
          : <><p className="ops-copy-note">The full books are not switched on for this workspace yet.</p>
            <RequestButton kind="enable_books" open={requests.open} onSent={requests.reload} light /></>}
      </article>
    </div>
    {error ? <p className="ops-copy-note" role="alert">{error}</p> : null}
    <p className="ops-copy-note">Turning on the full books later is easy: Tenali counts what you have that day and carries it in. Once the
      books are on, stopping them needs a request that two Tenali admins approve; your sales, purchases and payments are always kept.</p>
  </section>;
}
