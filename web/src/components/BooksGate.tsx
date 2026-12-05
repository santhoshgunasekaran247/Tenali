import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import type { BooksStatus } from "../types";
import { PortalHomeLink } from "./PortalHomeLink";

/** Sales and purchases wait until the books are open, unless the company was already trading before this rule. */
export function BooksGate({ action, children }: { action: string; children: ReactNode }) {
  const [books, setBooks] = useState<BooksStatus | null | undefined>(undefined);
  useEffect(() => { api.booksStatus().then(setBooks).catch(() => setBooks(null)); }, []);
  if (books === undefined) return <main className="ops-page"><p className="ops-copy-note">Loading…</p></main>;
  if (!books || !books.available || books.books_on || books.trading) return <>{children}</>;
  return <main className="ops-page masters-page">
    <header className="masters-heading"><PortalHomeLink /></header>
    <section className="ops-panel books-gate" role="alert">
      <h1>Finish first-day setup first</h1>
      <p className="ops-copy-note">Before the first {action}, tell Tenali what the business already has (cash, bank, stock, dues and
        loans) and open the books. Then every {action} is written into the accounts correctly from day one.</p>
      {books.can_manage
        ? <Link className="btn" to="/portal/company?tab=first-day&step=banks">Go to first-day setup</Link>
        : <p className="ops-copy-note">Ask the owner or an admin to finish first-day setup (Company Setup → First-day setup).</p>}
    </section>
  </main>;
}
