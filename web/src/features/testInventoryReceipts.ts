import { tenantFetch } from "./tenantTransport";

export function testInventoryReceiptsEnabled(): boolean {
  return import.meta.env.VITE_TEST_INVENTORY_RECEIPTS_ENABLED === "true";
}

export type ReceiptReviewInput = {
  external_reference: string; store_id: string; product_id: string; variant_id: string | null;
  receipt_date: string; quantity: string; total_cost: string; liability_account_id: string;
  no_tax_or_landed_cost: true; standalone_unlinked_receipt: true; notes: string;
};

export type ReceiptReview = {
  id: string; company_id: string; external_reference: string; store_id: string; product_id: string;
  variant_id: string | null; receipt_date: string; quantity: string; total_cost: string;
  liability_account_id: string; reviewed_by: string; notes: string;
  tax_treatment: "non_taxable_no_landed_cost"; source_kind: "standalone_no_purchase"; created_at: string;
  movement_id: string | null; valuation_request_id: string | null; voucher_id: string | null;
  statusUnknown?: boolean;
};

export type ReceiptPost = {
  review_id: string; movement_id: string; valuation_request_id: string; voucher_id: string; replayed: boolean;
};

export type SavedReceipt =
  | { version: 1; company: string; actor: string; kind: "review"; input: ReceiptReviewInput }
  | { version: 1; company: string; actor: string; kind: "post"; row: ReceiptReview };

export class ReceiptRequestError extends Error {
  constructor(message: string, readonly definitive: boolean) { super(message); }
}

const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export const isUuid = (value: unknown): value is string => typeof value === "string" && uuidPattern.test(value);

export function exactPositiveDecimal(value: unknown, wholeDigits: number, scale: number): value is string {
  if (typeof value !== "string" || !new RegExp(`^(?:0|[1-9]\\d{0,${wholeDigits - 1}})(?:\\.\\d{1,${scale}})?$`).test(value)) return false;
  return /[1-9]/.test(value);
}

function decimalUnits(value: string, scale: number): bigint {
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole) * (10n ** BigInt(scale)) + BigInt(fraction.padEnd(scale, "0"));
}

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function nullableUuid(value: unknown): value is string | null {
  return value === null || isUuid(value);
}

function validDate(value: unknown): value is string {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(`${value}T00:00:00.000Z`);
  return !Number.isNaN(date.valueOf()) && date.toISOString().slice(0, 10) === value;
}

export function receiptInputFromRow(row: ReceiptReview): ReceiptReviewInput {
  return { external_reference: row.external_reference, store_id: row.store_id, product_id: row.product_id,
    variant_id: row.variant_id, receipt_date: row.receipt_date, quantity: row.quantity, total_cost: row.total_cost,
    liability_account_id: row.liability_account_id, notes: row.notes, no_tax_or_landed_cost: true,
    standalone_unlinked_receipt: true };
}

export function parseSavedReceipt(value: unknown, company: string, actor: string): SavedReceipt {
  if (!record(value) || value.version !== 1 || value.company !== company || value.actor !== actor) {
    throw new Error("Invalid saved receipt scope.");
  }
  if (value.kind === "review" && record(value.input)) {
    const input = value.input;
    if (typeof input.external_reference !== "string" || !input.external_reference.trim()
        || input.external_reference !== input.external_reference.trim() || input.external_reference.length > 200
        || !isUuid(input.store_id) || !isUuid(input.product_id) || !nullableUuid(input.variant_id)
        || !validDate(input.receipt_date) || !exactPositiveDecimal(input.quantity, 11, 3)
        || !exactPositiveDecimal(input.total_cost, 12, 2) || !isUuid(input.liability_account_id)
        || typeof input.notes !== "string" || !input.notes.trim() || input.notes !== input.notes.trim()
        || input.notes.length > 1000 || input.no_tax_or_landed_cost !== true
        || input.standalone_unlinked_receipt !== true
        || Object.keys(input).some(key => !["external_reference", "store_id", "product_id", "variant_id",
          "receipt_date", "quantity", "total_cost", "liability_account_id", "notes",
          "no_tax_or_landed_cost", "standalone_unlinked_receipt"].includes(key))) {
      throw new Error("Invalid saved receipt review.");
    }
    return { version: 1, company, actor, kind: "review", input: input as ReceiptReviewInput };
  }
  if (value.kind === "post") {
    const row = review(value.row, company, true);
    if (row.voucher_id !== null) throw new Error("Invalid saved receipt posting.");
    parseSavedReceipt({ version: 1, company, actor, kind: "review", input: receiptInputFromRow(row) }, company, actor);
    return { version: 1, company, actor, kind: "post", row };
  }
  throw new Error("Invalid saved receipt request.");
}

export function validateSavedPostRow(found: ReceiptReview, saved: ReceiptReview, company: string): void {
  if (found.id !== saved.id || found.reviewed_by !== saved.reviewed_by || found.created_at !== saved.created_at) {
    throw new Error("Saved receipt posting does not match the listed review.");
  }
  parseCreatedReview({ ...found, replayed: true }, company, receiptInputFromRow(saved));
}

function review(value: unknown, company: string, withLinks: boolean): ReceiptReview {
  if (!record(value) || !isUuid(value.id) || value.company_id !== company || !isUuid(value.store_id)
      || !isUuid(value.product_id) || !nullableUuid(value.variant_id) || !isUuid(value.liability_account_id)
      || !isUuid(value.reviewed_by) || typeof value.external_reference !== "string" || !value.external_reference.trim()
      || !validDate(value.receipt_date)
      || !exactPositiveDecimal(value.quantity, 11, 3) || !exactPositiveDecimal(value.total_cost, 12, 2)
      || typeof value.notes !== "string" || !value.notes.trim() || typeof value.created_at !== "string" || !value.created_at
      || value.tax_treatment !== "non_taxable_no_landed_cost" || value.source_kind !== "standalone_no_purchase") {
    throw new Error("The receipt service returned an invalid review. Refresh before retrying.");
  }
  const links = withLinks ? [value.movement_id, value.valuation_request_id, value.voucher_id] : [null, null, null];
  if (!links.every(nullableUuid) || !(links.every(id => id === null) || links.every(isUuid))) {
    throw new Error("The receipt service returned incomplete posting evidence. Refresh before proceeding.");
  }
  return { ...value, movement_id: links[0], valuation_request_id: links[1], voucher_id: links[2], statusUnknown: false } as ReceiptReview;
}

export function parseReceiptList(value: unknown, company: string): ReceiptReview[] {
  if (!record(value) || !Array.isArray(value.items)) throw new Error("The receipt service returned an invalid review list.");
  const rows = value.items.map(item => review(item, company, true));
  if (new Set(rows.map(row => row.id)).size !== rows.length) throw new Error("The receipt service returned duplicate reviews.");
  return rows;
}

export function parseCreatedReview(value: unknown, company: string, input: ReceiptReviewInput): ReceiptReview {
  if (!record(value) || typeof value.replayed !== "boolean") throw new Error("The receipt service returned an invalid review result.");
  const row = review(value, company, false);
  if (row.external_reference.toLowerCase() !== input.external_reference.toLowerCase()
      || row.store_id !== input.store_id || row.product_id !== input.product_id || row.variant_id !== input.variant_id
      || row.receipt_date !== input.receipt_date || row.liability_account_id !== input.liability_account_id
      || row.notes !== input.notes || decimalUnits(row.quantity, 3) !== decimalUnits(input.quantity, 3)
      || decimalUnits(row.total_cost, 2) !== decimalUnits(input.total_cost, 2)) {
    throw new Error("The receipt review does not match your submission. Refresh before retrying.");
  }
  return row;
}

export function parsePostedReceipt(value: unknown, reviewId: string): ReceiptPost {
  if (!record(value) || value.review_id !== reviewId || !isUuid(value.movement_id)
      || !isUuid(value.valuation_request_id) || !isUuid(value.voucher_id) || typeof value.replayed !== "boolean") {
    throw new Error("The receipt service returned an invalid posting result. Refresh before retrying.");
  }
  return value as ReceiptPost;
}

export async function receiptRequest(path: string, options?: RequestInit): Promise<unknown> {
  const response = await tenantFetch(`/api/general-ledger/test-inventory-receipt-reviews${path}`, {
    ...options, headers: { "Content-Type": "application/json", ...options?.headers },
  });
  let body: unknown;
  try { body = await response.json(); }
  catch { throw new ReceiptRequestError(`Receipt service returned an invalid response (HTTP ${response.status}).`,
    response.status >= 400 && response.status < 500 && response.status !== 408); }
  if (!response.ok) {
    const detail = record(body) ? body.detail : null;
    const message = Array.isArray(detail) ? detail.map(item =>
      record(item) && typeof item.msg === "string" ? item.msg.replace(/^Value error, /, "") : "Invalid input").join(" ") : detail;
    throw new ReceiptRequestError(typeof message === "string" && message ? message : `Receipt request failed (HTTP ${response.status}).`,
      response.status >= 400 && response.status < 500 && response.status !== 408);
  }
  return body;
}
