import { useEffect, useState } from "react";
import { api } from "../api";
import { useAuth } from "../features/auth";
import { useCashTransactionStatus } from "../features/cashLedger";
import { ExperimentalCashLedger } from "./ExperimentalCashLedger";
import { ExperimentalExpenseLedger } from "./ExperimentalExpenseLedger";
import type { Account } from "../types";

/** Owner-only switches for putting money accounts and approved expenses into the books. */
export function BooksSetupPanels() {
  const { user } = useAuth();
  const cashLedger = useCashTransactionStatus(user);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const administrator = user?.role === "owner" || user?.role === "admin";
  const scope = `${user?.company_id}:${user?.user_id}`;
  const loadAccounts = async () => { setAccounts((await api.accounts({ active_only: true })).items); };
  useEffect(() => {
    if (cashLedger.enabled && administrator) void loadAccounts().catch(() => setAccounts([]));
  }, [scope, cashLedger.enabled, administrator]);
  if (!cashLedger.enabled || !administrator) return null;
  return <>
    <ExperimentalCashLedger key={scope} scope={scope} accounts={accounts}
      onChanged={async () => { await Promise.all([cashLedger.refresh(), loadAccounts()]); }} />
    {import.meta.env.VITE_EXPENSE_GL_REVIEW_ENABLED === "true"
      ? <ExperimentalExpenseLedger key={`expense:${scope}`} scope={scope} accounts={accounts}
        onChanged={async () => { await Promise.all([cashLedger.refresh(), loadAccounts()]); }} />
      : null}
  </>;
}
