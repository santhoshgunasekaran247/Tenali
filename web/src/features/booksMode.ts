import { useSyncExternalStore } from "react";
import type { BooksStatus } from "../types";
import { generalLedgerEnabled } from "./generalLedger";

/**
 * Which way this workspace keeps its accounts:
 * - Simple accounting (books off): sales, purchases, stock, money in/out, expenses, collections and loans.
 * - Full books (ledgers): everything above, also written as double-entry vouchers, with profit & loss, balance sheet,
 *   GST and day-end closing.
 * The API (GET /company/books) is the source of truth; api.ts feeds every books response into this store.
 */
let current: BooksStatus | null = null;
const listeners = new Set<() => void>();
const CACHE_KEY = "tenali.books-on";

function cached(): boolean {
  try { return typeof sessionStorage !== "undefined" && sessionStorage.getItem(CACHE_KEY) === "1"; } catch { return false; }
}

export function setBooksStatus(status: BooksStatus | null) {
  current = status;
  try {
    if (typeof sessionStorage !== "undefined") {
      if (status?.books_on) sessionStorage.setItem(CACHE_KEY, "1");
      else sessionStorage.removeItem(CACHE_KEY);
    }
  } catch { /* private mode */ }
  listeners.forEach(listener => listener());
}

export function booksStatusNow(): BooksStatus | null {
  return current;
}

/** True when this workspace keeps full books (ledgers). Before the first answer arrives, the last known value is used. */
export function booksOn(): boolean {
  return current ? current.books_on : cached();
}

/** Ledger-only screens (journal, ledgers, balance sheet, day close…) are shown only when the books are on. */
export function ledgerScreensOn(): boolean {
  return generalLedgerEnabled() && booksOn();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** Re-renders when the books are opened or removed. */
export function useBooksMode() {
  const status = useSyncExternalStore(subscribe, () => current, () => current);
  const on = status ? status.books_on : cached();
  return { status, loaded: status !== null, booksOn: on, ledgerScreens: generalLedgerEnabled() && on };
}
