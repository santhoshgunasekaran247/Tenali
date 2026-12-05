import type { Account } from "../types";

/** Business card-machine and UPI accounts only collect money from customers; nothing is ever paid out of them. */
export const isCollectionAccount = (account: Pick<Account, "payment_channel" | "party_id">) =>
  !account.party_id && (account.payment_channel === "card" || account.payment_channel === "upi");

/**
 * Accounts a supplier bill or expense can be paid from. Cash payments come out of a cash drawer or cash in hand;
 * UPI, debit card, bank transfer and cheque payments come out of a bank account.
 */
export function payOutAccounts<T extends Pick<Account, "payment_channel" | "party_id">>(accounts: T[], mode?: string): T[] {
  const usable = accounts.filter(account => !isCollectionAccount(account));
  if (!mode) return usable;
  const cash = mode.trim().toLowerCase() === "cash";
  const matches = usable.filter(account => (account.payment_channel === "cash") === cash);
  return matches.length ? matches : usable;
}
