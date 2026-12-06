import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Send } from "lucide-react";
import { supportRequest, type Ticket } from "./SupportCenter";
import { FloatingAlert } from "./Notifications";

export type RequestKind = "enable_books" | "enable_ai" | "enable_storefront" | "remove_books" | "start_from_scratch" | "accounting_only";
export type OpenRequest = { id: string; ticket_number: number; request_kind: RequestKind; status: string; created_at: string; created_by_name: string };

export const BOOKS_BENEFITS = [
  "See your real profit every month: sales minus what the goods cost you and every expense.",
  "Know what you own and what you owe at any moment: cash, bank, stock, customer dues, supplier dues and loans.",
  "GST collected and GST paid are added up for you, ready for filing.",
  "Close each day in one step: the shop's cash is counted and the day's sales are posted together.",
  "Bank, UPI, card and cash all agree with the books, so mistakes and missing money show up quickly.",
  "Reports your accountant, bank or investor understand: trial balance, profit and loss, balance sheet.",
];
export const SIMPLE_ACCOUNTING_COVERS = [
  "Sales bills and quotations, purchases and supplier bills, with GST on every bill.",
  "Stock in every shop and warehouse, moving in and out with each sale and purchase.",
  "Money in and out of each cash drawer, UPI, card machine and bank account, with their balances.",
  "Expenses (rent, salary, electricity…), money customers owe you, money you owe suppliers, and loans with interest.",
  "Reports to hand to your accountant: sales, purchases, GST registers, expenses and stock.",
];
export const AI_BENEFITS = [
  "Ask questions in plain words: \"What did we sell this week?\", \"Who owes us money?\"",
  "Photograph a supplier bill and Tenali AI fills in the purchase for you to check.",
  "Speak or type an entry and AI prepares it as a draft; nothing is saved until you approve it.",
  "Saves typing time every day and helps new staff use Tenali without training.",
];
export const STOREFRONT_BENEFITS = [
  "Your own shop on the internet, at your own web address, open day and night.",
  "Customers see the same products, prices and stock you keep in Tenali, so there is nothing to type twice.",
  "Online orders, UPI/card payments (Razorpay), cash on delivery, delivery charges and store pickup are all built in.",
  "Every online order becomes a sale here, with its stock and money recorded like a shop sale.",
];

/** What each request asks for, shown before the owner or admin confirms it. */
export const REQUEST_TEXT: Record<RequestKind, { button: string; confirm: string }> = {
  enable_books: { button: "Request the books",
    confirm: "Ask the Tenali team to switch on the books (accounting) for this workspace?\n\nA request ticket is raised. When the Tenali team allows it, you open the books in First-day setup." },
  enable_ai: { button: "Request Tenali AI",
    confirm: "Ask the Tenali team to switch on Tenali AI for this workspace?\n\nA request ticket is raised. When the Tenali team allows it, you can switch AI on here." },
  enable_storefront: { button: "Request the online store",
    confirm: "Ask the Tenali team to switch on the online store for this workspace?\n\nA request ticket is raised. When the Tenali team allows it, you design the store and set up payments and delivery in Company Setup." },
  remove_books: { button: "Request: stop using the books",
    confirm: "Ask the Tenali team to REMOVE THE BOOKS?\n\nKept: every sale, purchase, payment, stock, money account, customer and supplier.\nRemoved: all ledgers, vouchers, opening balances, day-end closings and accounting reports.\n\nYou can open the books again later, starting from that day. Two Tenali admins must approve before anything changes." },
  accounting_only: { button: "Request: clear accounting, keep setup",
    confirm: "Ask the Tenali team to CLEAR ALL ACCOUNTING?\n\nRemoved: every sale, purchase, payment, expense, stock movement and the books. All stock becomes 0.\nKept: the product catalog, money accounts, customers, suppliers, stores, team, website, domain, Razorpay, sign-in and shipping settings.\n\nThis cannot be undone. Two Tenali admins must approve before anything changes." },
  start_from_scratch: { button: "Request: start from scratch",
    confirm: "Ask the Tenali team to START THIS WORKSPACE FROM SCRATCH?\n\nRemoved: every sale, purchase, payment, expense, stock movement, money account, customer, supplier and the books. All stock becomes 0.\nKept: the product catalog, stores, team, website and settings.\n\nThis cannot be undone. Two Tenali admins must approve before anything changes." },
};

export function BenefitList({ items }: { items: string[] }) {
  return <ul className="feature-benefits">{items.map(item => <li key={item}>{item}</li>)}</ul>;
}

/** Open request tickets of this workspace, by kind. Only owners and admins can load them. */
export function useOpenRequests(enabled = true) {
  const [open, setOpen] = useState<Partial<Record<RequestKind, OpenRequest>>>({});
  const reload = useCallback(() => enabled
    ? supportRequest<{ open: Partial<Record<RequestKind, OpenRequest>> }>("tenant", "/requests").then(result => setOpen(result.open)).catch(() => undefined)
    : Promise.resolve(), [enabled]);
  useEffect(() => { void reload(); }, [reload]);
  return { open, reload };
}

/** Raises a request ticket with the Tenali team after a confirmation, or shows the request that is already open. */
export function RequestButton({ kind, open, onSent, light = false }: { kind: RequestKind; open: Partial<Record<RequestKind, OpenRequest>>; onSent: () => unknown; light?: boolean }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = open[kind];
  if (pending) return <p className="social-caption" role="status">Request <Link to={`/portal/support?ticket=${pending.id}`}>T-{pending.ticket_number}</Link> is with the Tenali team ({pending.status === "in_progress" ? "being worked on" : "waiting"}). You will get a notification when it is done.</p>;
  const send = () => {
    if (!window.confirm(REQUEST_TEXT[kind].confirm)) return;
    const note = window.prompt("Anything the Tenali team should know? (optional; press OK to send)", "");
    if (note === null) return;
    setBusy(true); setError("");
    void supportRequest<Ticket>("tenant", "/requests", { method: "POST", body: JSON.stringify({ kind, note }) })
      .then(() => onSent()).catch(failure => setError(failure instanceof Error ? failure.message : String(failure))).finally(() => setBusy(false));
  };
  return <>{error ? <FloatingAlert>{error}</FloatingAlert> : null}
    <button type="button" className={light ? "btn light" : "btn"} disabled={busy} onClick={send}><Send size={15} />{busy ? "Sending…" : REQUEST_TEXT[kind].button}</button></>;
}
