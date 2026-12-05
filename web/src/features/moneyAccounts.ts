import type { Account, PaymentChannel } from "../types";

export type AccountKind = {
  value: string;
  label: string;
  channel: PaymentChannel;
  atStore: boolean;
  help: string;
};

export const ACCOUNT_KINDS: AccountKind[] = [
  { value: "store_cash", label: "Store cash drawer", channel: "cash", atStore: true,
    help: "Notes and coins kept at a shop counter. Cash sales are settled immediately." },
  { value: "store_upi", label: "Store UPI / QR code", channel: "upi", atStore: true,
    help: "Customers scan and pay. The money lands in the bank account this UPI is linked to (set on the Cash & Bank Accounts list), so the sale is settled." },
  { value: "store_card", label: "Store card machine", channel: "card", atStore: true,
    help: "Card swipes. The sale is recorded today, but the bank pays later, so the amount is kept as 'card payments to be received' until the accounts team records the payout in Card & Online Payment Settlements." },
  { value: "company_bank", label: "Company bank account", channel: "bank", atStore: false,
    help: "Savings or current account of the business. Used for purchases, loans and company expenses." },
  { value: "company_cash", label: "Company cash (office / owner's safe)", channel: "cash", atStore: false,
    help: "Cash held by the business outside the shops." },
  { value: "company_upi", label: "Company UPI", channel: "upi", atStore: false,
    help: "A UPI ID that belongs to the business rather than one shop." },
  { value: "other", label: "Other", channel: "other", atStore: false,
    help: "Anything else, such as a wallet. It is treated like a bank account in the books." },
];

const CHANNEL_LABELS: Record<string, string> = {
  cash: "Cash", upi: "UPI", card: "Card machine", bank: "Bank", other: "Other",
};

const GROUP_LABELS: Record<string, string> = {
  cash_in_hand: "Cash in hand",
  bank_accounts: "Bank accounts",
  current_assets: "Money to be received",
};

export function channelOf(account: Pick<Account, "payment_channel" | "account_type">): string {
  return account.payment_channel || account.account_type;
}

export function channelLabel(account: Pick<Account, "payment_channel" | "account_type">): string {
  const channel = channelOf(account);
  return CHANNEL_LABELS[channel] || channel;
}

export function kindOf(account: Pick<Account, "payment_channel" | "account_type" | "store_id">): string {
  const channel = channelOf(account);
  const match = ACCOUNT_KINDS.find(kind => kind.channel === channel && kind.atStore === Boolean(account.store_id))
    || ACCOUNT_KINDS.find(kind => kind.channel === channel);
  return match?.value || "other";
}

export function ledgerGroupLabel(group?: string | null): string {
  return group ? GROUP_LABELS[group] || group.replace(/_/g, " ") : "";
}

/** Payment mode text recorded with a collection, derived from the account instead of typed by hand. */
export function paymentModeFor(account?: Pick<Account, "payment_channel" | "account_type"> | null): string {
  if (!account) return "";
  const channel = channelOf(account);
  return channel === "bank" ? "bank_transfer" : channel;
}

/** Accounts a store may sell into: its own accounts first, then company-level accounts. */
export function accountsForStore(accounts: Account[], storeId: string): Account[] {
  const own = accounts.filter(account => !account.party_id && account.store_id === storeId);
  const company = accounts.filter(account => !account.party_id && !account.store_id);
  return [...own, ...company];
}

/** Payment methods offered on a sale; the money account is picked from the method, not chosen by hand. */
export const PAYMENT_METHODS = [
  { mode: "cash", label: "Cash" },
  { mode: "upi", label: "UPI" },
  { mode: "card", label: "Card" },
  { mode: "bank_transfer", label: "Bank transfer" },
  { mode: "", label: "Not paid yet" },
];

/** The store's (then the company's) accounts that receive a payment method, best match first. */
export function accountsForPaymentMode(storeAccounts: Account[], mode: string): Account[] {
  if (!mode) return [];
  const channel = mode === "bank_transfer" ? "bank" : mode;
  return storeAccounts.filter(account => channelOf(account) === channel);
}
