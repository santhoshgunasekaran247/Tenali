import { isUuid, exactPositiveDecimal } from "./testInventoryReceipts";

type Line = {
  product_id: string; variant_id: string | null; description: string;
  quantity: string; rate: string; gst_rate: "0";
};
export type GoodsInvoiceInput = {
  mapping_id: string; confirm_zero_tax_unpaid_goods: true;
  invoice: {
    idempotency_key: string; customer_party_id: string; store_id: string; stock_store_id: string;
    invoice_date: string; place_of_supply: string; amount_received: "0"; auto_create_receivable: true;
    lines: [Line];
  };
};
export type SavedGoodsInvoice = { version: 1; company: string; actor: string; body: string };
export type GoodsMapping = { id: string; review_reference: string; notes: string };

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}
function keys(value: Record<string, unknown>, expected: string[]): boolean {
  return Object.keys(value).length === expected.length && expected.every(key => Object.prototype.hasOwnProperty.call(value, key));
}
function dateValid(value: unknown): value is string {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(date.valueOf()) && date.toISOString().slice(0, 10) === value;
}
function units(value: string, scale: number): bigint {
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole) * 10n ** BigInt(scale) + BigInt(fraction.padEnd(scale, "0"));
}
function amount(value: unknown, scale: number): bigint | null {
  if (typeof value !== "string" || value.length > 20
      || !new RegExp(`^(?:0|[1-9]\\d*)(?:\\.\\d{1,${scale}})?$`).test(value)) return null;
  return units(value, scale);
}
function totalPaise(quantity: string, rate: string): bigint {
  return (units(quantity, 3) * units(rate, 2) + 500n) / 1000n;
}
function numeric(value: unknown): number {
  if (typeof value === "string" && !/^(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(value)) return NaN;
  if (typeof value !== "number" && typeof value !== "string") return NaN;
  return Number(value);
}

export function validGoodsInput(value: unknown): value is GoodsInvoiceInput {
  if (!record(value) || !keys(value, ["mapping_id", "confirm_zero_tax_unpaid_goods", "invoice"])
      || !isUuid(value.mapping_id) || value.confirm_zero_tax_unpaid_goods !== true || !record(value.invoice)) return false;
  const invoice = value.invoice;
  if (!keys(invoice, ["idempotency_key", "customer_party_id", "store_id", "stock_store_id", "invoice_date",
    "place_of_supply", "amount_received", "auto_create_receivable", "lines"])
      || typeof invoice.idempotency_key !== "string" || !/^[A-Za-z0-9-]{8,120}$/.test(invoice.idempotency_key)
      || !isUuid(invoice.customer_party_id) || !isUuid(invoice.store_id) || invoice.stock_store_id !== invoice.store_id
      || !dateValid(invoice.invoice_date) || typeof invoice.place_of_supply !== "string"
      || !/^\d{2} - \S.{0,100}$/.test(invoice.place_of_supply)
      || invoice.amount_received !== "0" || invoice.auto_create_receivable !== true
      || !Array.isArray(invoice.lines) || invoice.lines.length !== 1 || !record(invoice.lines[0])) return false;
  const line = invoice.lines[0];
  if (!keys(line, ["product_id", "variant_id", "description", "quantity", "rate", "gst_rate"])
      || !isUuid(line.product_id) || !(line.variant_id === null || isUuid(line.variant_id))
      || typeof line.description !== "string" || !line.description.trim() || line.description.length > 500
      || !exactPositiveDecimal(line.quantity, 9, 3) || !exactPositiveDecimal(line.rate, 10, 2)
      || line.gst_rate !== "0") return false;
  const total = totalPaise(line.quantity, line.rate);
  return total > 0n && total <= 99999999999999n;
}

export function parseSavedGoodsInvoice(value: unknown, company: string, actor: string): SavedGoodsInvoice {
  if (!record(value) || !keys(value, ["version", "company", "actor", "body"])
      || value.version !== 1 || value.company !== company || value.actor !== actor || typeof value.body !== "string") {
    throw new Error("Saved invoice scope or evidence is invalid.");
  }
  let input: unknown;
  try { input = JSON.parse(value.body); } catch { throw new Error("Saved invoice request is invalid."); }
  if (!validGoodsInput(input)) throw new Error("Saved invoice request is invalid.");
  return value as SavedGoodsInvoice;
}

export function parseGoodsMappings(value: unknown, company: string): GoodsMapping[] {
  if (!record(value) || !Array.isArray(value.items)) throw new Error("Invalid goods mapping list.");
  const result = value.items.map(row => {
    if (!record(row) || !isUuid(row.id) || row.company_id !== company || row.state !== "review_only"
        || typeof row.review_reference !== "string" || !row.review_reference.trim()
        || typeof row.notes !== "string" || !row.notes.trim()
        || ![row.receivable_account_id, row.revenue_account_id, row.cogs_account_id, row.inventory_account_id].every(isUuid)) {
      throw new Error("Invalid goods mapping evidence.");
    }
    return { id: row.id, review_reference: row.review_reference, notes: row.notes };
  });
  if (new Set(result.map(row => row.id)).size !== result.length) throw new Error("Duplicate goods mapping evidence.");
  return result;
}

export function validateGoodsResult(value: unknown, company: string, input: GoodsInvoiceInput): string {
  if (!record(value) || value.mapping_id !== input.mapping_id || !isUuid(value.movement_id)
      || !isUuid(value.valuation_request_id) || !isUuid(value.voucher_id) || !record(value.invoice)) {
    throw new Error("Invoice response has incomplete linked evidence.");
  }
  const invoice = value.invoice, expected = input.invoice, line = expected.lines[0];
  if (!isUuid(invoice.id) || invoice.company_id !== company || invoice.customer_party_id !== expected.customer_party_id
      || invoice.store_id !== expected.store_id || invoice.invoice_date !== expected.invoice_date
      || typeof invoice.invoice_number !== "string" || !invoice.invoice_number.trim()
      || invoice.status !== "POSTED" || invoice.collection_status !== "UNPAID"
      || numeric(invoice.amount_received) !== 0 || numeric(invoice.gst_total) !== 0
      || !record(invoice.document_data)) throw new Error("Invoice response does not match the saved request.");
  const document = invoice.document_data;
  if (document.place_of_supply !== expected.place_of_supply || !Array.isArray(document.lines)
      || document.lines.length !== 1 || !record(document.lines[0])) {
    throw new Error("Invoice document evidence is invalid.");
  }
  const postedLine = document.lines[0], total = totalPaise(line.quantity, line.rate);
  if (postedLine.product_id !== line.product_id || postedLine.variant_id !== line.variant_id
      || amount(postedLine.quantity, 3) !== units(line.quantity, 3)
      || amount(postedLine.rate, 2) !== units(line.rate, 2)
      || amount(postedLine.gst_rate, 2) !== 0n
      || amount(postedLine.cgst, 2) !== 0n || amount(postedLine.sgst, 2) !== 0n
      || amount(postedLine.igst, 2) !== 0n || amount(postedLine.taxable, 2) !== total
      || amount(postedLine.total, 2) !== total || amount(document.gst_total, 2) !== 0n
      || amount(document.subtotal, 2) !== total || amount(document.total, 2) !== total
      || !Number.isFinite(numeric(invoice.total)) || Math.round(numeric(invoice.total) * 100) !== Number(total)) {
    throw new Error("Invoice financial evidence does not match the saved request.");
  }
  return invoice.invoice_number;
}
