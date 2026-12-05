import type { Account, AccountTransaction } from "../types";

export function isOwnCashBankAccount(
  account: Pick<Account, "account_type" | "is_company_account"> | undefined
): boolean {
  return account?.is_company_account === true &&
    (account.account_type === "bank" || account.account_type === "cash");
}

export function accountCashSides(
  transaction: Pick<AccountTransaction, "from_account_id" | "to_account_id" | "amount" | "is_pending_refund">,
  account: Pick<Account, "id" | "account_type" | "is_company_account"> | undefined
): { debit: number; credit: number } | null {
  if (!account || !isOwnCashBankAccount(account) || transaction.is_pending_refund ||
      !Number.isFinite(transaction.amount) || transaction.amount <= 0) return null;
  const incoming = transaction.to_account_id === account.id;
  const outgoing = transaction.from_account_id === account.id;
  if (!incoming && !outgoing) return null;
  return {
    debit: incoming ? transaction.amount : 0,
    credit: outgoing ? transaction.amount : 0,
  };
}
