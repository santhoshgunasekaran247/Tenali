import { useEffect, useRef, useState } from "react";
import { tenantFetch } from "./tenantTransport";
import type { Identity } from "./auth";
import type { Account } from "../types";
import type { LedgerAccount } from "./generalLedger";

export function cashLedgerEnabled(): boolean {
  return import.meta.env.VITE_CASH_GL_ENABLED === "true";
}

export type CashMapping = {
  account_id: string;
  ledger_account_id: string;
  nickname: string;
  code: string;
  name: string;
};
export type CashConfiguration = { active: boolean; mappings: CashMapping[] };
export type CashCounterpart = Pick<LedgerAccount, "id" | "code" | "name" | "account_type">;
export type CashTransactionStatus = { active: boolean; counterparts: CashCounterpart[] };

export const CASH_BOOKS_ON_NOTE =
  "The books are switched on: every cash, UPI, card and bank account has its own ledger, and every sale, " +
  "purchase, expense, transfer and payout is written into the books automatically.";
export const CASH_BOOKS_OFF_NOTE =
  "Simple accounting: to move money between two of your accounts (for example cash drawer to bank), choose both From " +
  "and To. For money coming in or going out from outside, choose one account and say what it was for. Balances, money " +
  "in/out and the reports are kept here; no ledgers are written. The owner can turn on the full books in First-day setup.";

export async function cashLedgerRequest<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await tenantFetch(`/api/accounts/cash-gl${path}`, {
    ...options, headers: { "Content-Type": "application/json", ...options?.headers },
  });
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new Error(`Cash ledger returned an invalid response (HTTP ${response.status}).`);
  }
  if (!response.ok) {
    const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
    const message = Array.isArray(detail) ? detail.map(entry =>
      entry && typeof entry.msg === "string" ? entry.msg : "Invalid input").join(" ") : detail;
    throw new Error(typeof message === "string" ? message : `Cash ledger request failed (HTTP ${response.status}).`);
  }
  return body as T;
}

export function canMapCashAccount(account: Account): boolean {
  return account.is_active && !account.party_id && account.opening_balance === 0 &&
    (account.account_type === "bank" || account.account_type === "cash");
}

export function validateCashTransaction(
  status: CashTransactionStatus, from: string, to: string, counterpart: string
): { counterpart_ledger_account_id?: string } {
  if (!status.active) return {};
  if (!from && !to) throw new Error("Select a source or destination account.");
  if (from && to) {
    if (from === to) throw new Error("Source and destination accounts must differ.");
    return {};
  }
  if (!counterpart || !status.counterparts.some(account => account.id === counterpart)) {
    throw new Error("Select an available counterpart ledger for this one-sided cash transaction.");
  }
  return { counterpart_ledger_account_id: counterpart };
}

export function useCashTransactionStatus(user: Identity | null) {
  const enabled = cashLedgerEnabled();
  const scope = `${user?.company_id || ""}:${user?.user_id || ""}:${user?.role || ""}`;
  const [data, setData] = useState<{ scope: string; value: CashTransactionStatus } | null>(null);
  const [failure, setFailure] = useState<{ scope: string; message: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const version = useRef(0);
  const refresh = async (): Promise<CashTransactionStatus | null> => {
    if (!enabled) return null;
    const current = ++version.current;
    setBusy(true); setData(null); setFailure(null);
    try {
      const status = await cashLedgerRequest<{ active: boolean }>("/activation-status");
      if (typeof status?.active !== "boolean") throw new Error("Invalid cash ledger activation status.");
      const choices = status.active && user?.role !== "viewer"
        ? await cashLedgerRequest<{ items: CashCounterpart[] }>("/counterparts") : { items: [] };
      if (!Array.isArray(choices?.items)) throw new Error("Invalid cash ledger counterpart list.");
      const counterparts = choices.items;
      const value = { active: status.active, counterparts };
      if (current !== version.current) throw new Error("Workspace changed; refresh cash ledger status.");
      setData({ scope, value });
      return value;
    } catch (error) {
      const message = error instanceof Error ? error.message : "Unable to determine cash ledger status.";
      if (current === version.current) setFailure({ scope, message });
      throw new Error(message);
    } finally {
      if (current === version.current) setBusy(false);
    }
  };
  useEffect(() => {
    if (enabled && user) void refresh().catch(() => {});
    return () => { version.current++; };
  }, [enabled, scope]);
  return {
    enabled, refresh, busy,
    status: data?.scope === scope ? data.value : null,
    error: failure?.scope === scope ? failure.message : null,
  };
}
