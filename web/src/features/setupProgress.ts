import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { BooksStatus, CompanySetup, Store } from "../types";

export type SetupStepKey = "welcome" | "business" | "shops" | "books" | "banks" | "money" | "check" | "ready";
export const SETUP_STEPS: { key: SetupStepKey; title: string }[] = [
  { key: "welcome", title: "How this works" },
  { key: "business", title: "Your business" },
  { key: "shops", title: "Shops & cash counters" },
  { key: "banks", title: "What you already have" },
  { key: "books", title: "Open the books" },
  { key: "money", title: "Owner's money & new loans" },
  { key: "check", title: "Check the links" },
  { key: "ready", title: "Daily, monthly, yearly" },
];

export function setupStepsDone(company: CompanySetup | null, stores: Store[], books: BooksStatus | null): Record<SetupStepKey, boolean> {
  const shops = stores.filter(store => store.is_active && store.kind === "offline");
  const banks = books?.money_accounts.filter(account => account.kind === "bank" && !account.store_name) ?? [];
  return {
    welcome: true,
    business: !!company?.company_name && !!company.address && (company.gst_registered === false || !!company.gst_number),
    shops: shops.length > 0,
    books: !!books?.books_on,
    banks: banks.length > 0,
    money: !!books?.books_on && (books.loan_accounts.length > 0 || books.money_accounts.some(account => Number(account.balance) !== 0)),
    check: !!books?.books_on && !!books.money_accounts.length && books.money_accounts.every(account => account.linked),
    ready: !!books?.books_on,
  };
}

/** First-day setup is finished when the business, a shop, the books, a bank and every account link are in place.
 * Owner's money and loans are optional: a business may have none. */
export function setupComplete(done: Record<SetupStepKey, boolean>) {
  return done.business && done.shops && done.books && done.banks && done.check;
}

export const SETUP_CHANGED_EVENT = "setup-progress-changed";

/** Opening balances are the closing balance of the day before the books (or the account) start. */
export function yesterdayLabel() {
  const day = new Date(); day.setDate(day.getDate() - 1);
  return day.toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
}

export function todayLabel() {
  return new Date().toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
}

export function useSetupProgress() {
  const [company, setCompany] = useState<CompanySetup | null>(null);
  const [stores, setStores] = useState<Store[]>([]);
  const [books, setBooks] = useState<BooksStatus | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const load = useCallback(async () => {
    try {
      const [companyRow, storeList, status] = await Promise.all([api.company(), api.stores(true), api.booksStatus()]);
      setCompany(companyRow); setStores(storeList.items); setBooks(status); setError("");
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not load the setup.");
    } finally { setLoaded(true); }
  }, []);
  useEffect(() => {
    void load();
    const reload = () => { void load(); };
    window.addEventListener(SETUP_CHANGED_EVENT, reload);
    return () => window.removeEventListener(SETUP_CHANGED_EVENT, reload);
  }, [load]);
  const done = setupStepsDone(company, stores, books);
  return { company, setCompany, stores, books, loaded, error, load, done, complete: loaded && !error && setupComplete(done) };
}
