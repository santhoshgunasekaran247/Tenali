import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { BooksStatus, CompanySetup, Store } from "../types";

export type SetupStepKey = "welcome" | "business" | "shops" | "lists" | "banks" | "books" | "money" | "check" | "ready";
export type SetupStep = { key: SetupStepKey; title: string };
export type SetupLists = { products: number; contacts: number };

/** Simple accounting: no ledgers, so no "open the books" or "check the links" steps. */
export const SIMPLE_SETUP_STEPS: SetupStep[] = [
  { key: "welcome", title: "Simple accounting or full books" },
  { key: "business", title: "Your business" },
  { key: "shops", title: "Shops & cash counters" },
  { key: "lists", title: "Products, contacts & accounts" },
  { key: "banks", title: "What you already have" },
  { key: "money", title: "Owner's money & loans" },
  { key: "ready", title: "Daily, monthly, yearly" },
];

/** Full books (ledgers): what the business has is carried into the books, then every account is linked to its ledger. */
export const BOOKS_SETUP_STEPS: SetupStep[] = [
  { key: "welcome", title: "Simple accounting or full books" },
  { key: "business", title: "Your business" },
  { key: "shops", title: "Shops & cash counters" },
  { key: "lists", title: "Products, contacts & accounts" },
  { key: "banks", title: "What you already have" },
  { key: "books", title: "Open the books" },
  { key: "money", title: "Owner's money & loans" },
  { key: "check", title: "Check the ledger links" },
  { key: "ready", title: "Daily, monthly, yearly" },
];

/** The books steps apply once the books are on, or once the owner has chosen to open them. */
export function plansBooks(books: BooksStatus | null) {
  return !!books && (books.books_on || books.mode_choice === "books");
}

export function setupSteps(books: BooksStatus | null): SetupStep[] {
  return plansBooks(books) ? BOOKS_SETUP_STEPS : SIMPLE_SETUP_STEPS;
}

export function setupStepsDone(company: CompanySetup | null, stores: Store[], books: BooksStatus | null,
  lists: SetupLists | null = null): Record<SetupStepKey, boolean> {
  const shops = stores.filter(store => store.is_active && store.kind === "offline");
  const banks = books?.money_accounts.filter(account => account.kind === "bank" && !account.store_name) ?? [];
  const ledgers = !!books?.books_on;
  const balances = !!books && books.money_accounts.some(account => Number(account.balance) !== 0);
  return {
    welcome: !!books && (ledgers || !!books.mode_choice || !books.needs_choice),
    business: !!company?.company_name && !!company.address && (company.gst_registered === false || !!company.gst_number),
    shops: shops.length > 0,
    lists: !!lists && lists.products > 0 && lists.contacts > 0,
    books: ledgers,
    banks: banks.length > 0,
    money: !!books && (books.loan_accounts.length > 0 || balances),
    check: ledgers && !!books.money_accounts.length && books.money_accounts.every(account => account.linked),
    ready: plansBooks(books) ? ledgers : !!company?.company_name && shops.length > 0,
  };
}

/** First-day setup is finished when the business, a shop and a bank are in place; with the full books, also when the books
 * are open and every account is linked. Lists, owner's money and loans are optional: a business may have none yet. */
export function setupComplete(done: Record<SetupStepKey, boolean>, books: BooksStatus | null = null) {
  const base = done.business && done.shops && done.banks;
  return plansBooks(books) ? base && done.books && done.check : base;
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
  const [lists, setLists] = useState<SetupLists | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const load = useCallback(async () => {
    try {
      const [companyRow, storeList, status] = await Promise.all([api.company(), api.stores(true), api.booksStatus()]);
      setCompany(companyRow); setStores(storeList.items); setBooks(status); setError("");
      const [products, contacts] = await Promise.allSettled([
        api.inventoryProductPage(1, null, "", "", false), api.parties({ active_only: true })]);
      setLists({
        products: products.status === "fulfilled" ? products.value.items.length : 0,
        contacts: contacts.status === "fulfilled" ? contacts.value.items.filter(party => party.party_type !== "employee").length : 0,
      });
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
  const done = setupStepsDone(company, stores, books, lists);
  return { company, setCompany, stores, books, lists, loaded, error, load, done, steps: setupSteps(books),
    complete: loaded && !error && setupComplete(done, books) };
}
