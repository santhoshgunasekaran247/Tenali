import { CursorPagination } from "../components/CursorPagination";
import { ALL_DATES, HistoryDateFilter } from "../components/HistoryDateFilter";
import { FloatingAlert } from "../components/Notifications";
import { useDraftState } from "../features/drafts";
import { FormEvent, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Paperclip } from "lucide-react";
import { AttachmentManager, AttachmentPicker } from "../components/Attachments";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { api } from "../api";
import { postingKey } from "../features/postingKey";
import { payOutAccounts } from "../features/payOutAccounts";
import { purchaseGstReviewEnabled } from "../features/purchaseGstReview";
import { ledgerRequest, ledgerPurchasesEnabled, testPurchaseGstEnabled, testPurchaseGstPaymentsEnabled, type LedgerAccount } from "../features/generalLedger";
import { calculateLineTotals } from "../features/taxTotals";
import { StoreSelect, useStores } from "../features/stores";
import { indiaDateKey } from "../features/workflowDates";
import { PartySelect } from "../components/PartySelect";
import type { InventoryProduct } from "../types";
import { TaxLinesEditor, newTaxLine } from "../components/TaxLinesEditor";
import { DeleteTransactionDialog } from "../components/DeleteTransactionDialog";
import { CancelDocumentDialog } from "../components/CancelDocumentDialog";
import { useAuth } from "../features/auth";
import { canDeleteTransactions } from "../features/deletions";
import type { Account, AttachmentInput, DeletionKind, HsnMaster, InvoiceLineInput, Party, Purchase, PurchaseCreateInput, PurchaseGstReview, PurchasePayment } from "../types";

type GstReviewForm = { treatment: "" | PurchaseGstReview["treatment"]; cgst: string; sgst: string; igst: string };
const EMPTY_GST_REVIEW: GstReviewForm = { treatment: "", cgst: "", sgst: "", igst: "" };

type PurchaseForm = {
  vendor_party_id: string;
  purchase_date: string;
  bill_number: string;
  amount_paid: string;
  payment_mode: string;
  account_id: string;
  reference: string;
  due_date: string;
  notes: string;
  receipt_type: "PRODUCT" | "STOCK" | "SERVICE";
  received_now: boolean;
};

type PaymentForm = {
  amount: string;
  account_id: string;
  payment_mode: string;
  idempotency_key: string;
  payment_date: string;
  reference: string;
  notes: string;
};

function createIdempotencyKey(prefix: string): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

type ReceiptForm = {
  receipt_type: "PRODUCT" | "STOCK" | "SERVICE";
  received_at: string;
  received_notes: string;
};

const EMPTY_FORM: PurchaseForm = {
  vendor_party_id: "",
  purchase_date: "",
  bill_number: "",
  amount_paid: "0",
  payment_mode: "",
  account_id: "",
  reference: "",
  due_date: "",
  notes: "",
  receipt_type: "PRODUCT",
  received_now: false,
};

const EMPTY_PAYMENT_FORM: PaymentForm = {
  amount: "",
  account_id: "",
  payment_mode: "",
  idempotency_key: "",
  payment_date: "",
  reference: "",
  notes: "",
};

const EMPTY_RECEIPT_FORM: ReceiptForm = {
  receipt_type: "PRODUCT",
  received_at: "",
  received_notes: "",
};

export function PurchasesPage() {
  const gstReviewEnabled = purchaseGstReviewEnabled();
  const [vendors, setVendors] = useState<Party[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [inventory,setInventory]=useState<InventoryProduct[]>([]);
  const [companyGstRegistered, setCompanyGstRegistered] = useState<boolean | null>(null);
  const [requestKey,setRequestKey]=useDraftState("PurchasesPage.requestKey", postingKey);
  const [purchases, setPurchases] = useState<Purchase[]>([]);
  const [purchasePageSize, setPurchasePageSize] = useState(25);
  const [purchaseCursors, setPurchaseCursors] = useState<Array<string | null>>([null]);
  const [purchasePage, setPurchasePage] = useState(0);
  const [purchaseNext, setPurchaseNext] = useState<string | null>(null);
  const [historyDates, setHistoryDates] = useState(ALL_DATES);
  const [paymentStatus, setPaymentStatus] = useState("");
  const [form, setForm] = useDraftState<PurchaseForm>("PurchasesPage.form", EMPTY_FORM);
  const [gstReview, setGstReview] = useDraftState<GstReviewForm>("PurchasesPage.gstReview", EMPTY_GST_REVIEW);
  const [attachments, setAttachments] = useDraftState<AttachmentInput[]>("PurchasesPage.attachments", []);
  const [attachmentReading, setAttachmentReading] = useState(false);
  const [attachmentTarget, setAttachmentTarget] = useState<Purchase | null>(null);
  const { user } = useAuth();
  const canTestPurchaseGst = gstReviewEnabled && testPurchaseGstEnabled() && (user?.role === "owner" || user?.role === "admin");
  const canTestPurchaseGstPayments = testPurchaseGstEnabled() && testPurchaseGstPaymentsEnabled();
  const canPostGoods = ledgerPurchasesEnabled() && ["owner", "admin", "accountant"].includes(user?.role || "");
  const [testGst, setTestGst] = useDraftState("PurchasesPage.testGst", false);
  const [testGstConfirmed, setTestGstConfirmed] = useDraftState("PurchasesPage.testGstConfirmed", false);
  const [testGstAccounts, setTestGstAccounts] = useDraftState("PurchasesPage.testGstAccounts", {
    payable_account_id: "", expense_account_id: "", cgst_account_id: "", sgst_account_id: "", igst_account_id: "",
  });
  const [ledgerAccounts, setLedgerAccounts] = useState<LedgerAccount[]>([]);
  const [ledgerAccountError, setLedgerAccountError] = useState("");
  const canDelete = canDeleteTransactions(user?.role);
  const [cancelTarget, setCancelTarget] = useState<Purchase | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<{ kind: DeletionKind; id: string; title: string } | null>(null);
  const [lines, setLines] = useDraftState<InvoiceLineInput[]>("PurchasesPage.lines", [newTaxLine()]);
  const [hsnMasters, setHsnMasters] = useState<HsnMaster[]>([]);
  const storeContext = useStores();
  const [storeFilter, setStoreFilter] = useState("");
  const lineTotals = calculateLineTotals(lines, false);
  const selectedVendor = vendors.find(vendor => vendor.id === form.vendor_party_id);
  const supplierWithoutGstin = Boolean(selectedVendor) && !selectedVendor?.gst_number?.trim();
  const gstInCost = supplierWithoutGstin && lineTotals.gstTotal > 0;
  const [gstInCostConfirmed, setGstInCostConfirmed] = useState(false);
  // A supplier without a GSTIN cannot pass GST credit on, so the whole bill is the cost of the goods.
  const subtotal = gstInCost ? lineTotals.total : lineTotals.subtotal;
  const gstTotal = gstInCost ? 0 : lineTotals.gstTotal;
  const total = lineTotals.total;
  const gstTreatment: GstReviewForm["treatment"] = companyGstRegistered === false
    ? "nonrecoverable_cost"
    : gstReview.treatment;
  const [paymentTarget, setPaymentTarget] = useDraftState<Purchase | null>("PurchasesPage.paymentTarget", null);
  const [testGstPaymentAcknowledged, setTestGstPaymentAcknowledged] = useState(false);
  const [testGstRefundDate, setTestGstRefundDate] = useState("");
  const [testGstRefunding, setTestGstRefunding] = useState(false);
  const [paymentForm, setPaymentForm] = useDraftState<PaymentForm>("PurchasesPage.paymentForm", EMPTY_PAYMENT_FORM);
  const [paymentHistory, setPaymentHistory] = useState<PurchasePayment[]>([]);
  const [paymentHistoryLoading, setPaymentHistoryLoading] = useState(false);
  const [paymentHistoryError, setPaymentHistoryError] = useState("");
  const [paymentSize, setPaymentSize] = useState(25);
  const [paymentCursors, setPaymentCursors] = useState<Array<string | null>>([null]);
  const [paymentPage, setPaymentPage] = useState(0);
  const [paymentNext, setPaymentNext] = useState<string | null>(null);
  const [receiptTarget, setReceiptTarget] = useDraftState<Purchase | null>("PurchasesPage.receiptTarget", null);
  const [receiptForm, setReceiptForm] = useDraftState<ReceiptForm>("PurchasesPage.receiptForm", EMPTY_RECEIPT_FORM);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [paying, setPaying] = useState(false);
  const [confirmingReceipt, setConfirmingReceipt] = useState(false);
  const [error, setErrorText] = useState<string | null>(null);
  // Bumped on every failure so the same message shows again after it was dismissed.
  const [errorSeq, setErrorSeq] = useState(0);
  const setError = (text: string | null) => { setErrorText(text); if (text) setErrorSeq(value => value + 1); };
  const [message, setMessage] = useState<string | null>(null);
  const [newSupplier, setNewSupplier] = useState<{ name: string; phone: string; gstin: string } | null>(null);
  const [supplierSaving, setSupplierSaving] = useState(false);
  // With the books on, goods bills put stock, the supplier's dues and GST into the books in one step.
  const postToBooks = canPostGoods && form.receipt_type !== "SERVICE";
  const today = indiaDateKey();
  const paidFromAccounts = payOutAccounts(accounts, form.payment_mode);
  const [loadErrors, setLoadErrors] = useState<string[]>([]);
  const loadVersion = useRef(0);

  const load = async () => {
    const version = ++loadVersion.current;
    setLoading(true);
    setPurchases([]); setPurchaseNext(null);
    setLoadErrors([]);
    const accept = <T,>(set: (value: T) => void) => (value: T) => { if (version === loadVersion.current) set(value); };
    const report = (label: string) => (failure: unknown) => {
      if (version === loadVersion.current) setLoadErrors(previous => [...previous, `${label}: ${failure instanceof Error ? failure.message : "Unable to load data."}`]);
    };
    await Promise.all([
      api.parties({ active_only: true }).then(result => result.items.filter(party => party.party_type === "vendor" || party.party_type === "customer_vendor"))
        .then(accept(setVendors)).catch(report("Suppliers")),
      api.accounts({ active_only: true }).then(result => result.items).then(accept(setAccounts)).catch(report("Accounts")),
      api.purchases({ payment_status: paymentStatus || undefined, store_id: storeFilter || undefined,
        page_size: purchasePageSize, cursor: purchaseCursors[purchasePage],
        from_date: historyDates.from || undefined, to_date: historyDates.to || undefined })
        .then(result => { if (version === loadVersion.current) { setPurchases(result.items); setPurchaseNext(result.next_cursor || null); } }).catch(report("Purchase history")),
      api.hsnMasters().then(result => result.items).then(accept(setHsnMasters)).catch(report("HSN / SAC")),
      api.inventoryProducts().then(result => result.items).then(accept(setInventory)).catch(report("Product inventory")),
      api.company().then(company => accept(setCompanyGstRegistered)(company.gst_registered !== false))
        .catch(report("Company GST registration")),
    ]);
    if (version === loadVersion.current) setLoading(false);
  };

  useEffect(() => {
    void load();
    return () => { loadVersion.current += 1; };
  }, [paymentStatus, storeFilter, purchasePageSize, purchaseCursors, purchasePage, historyDates]);

  useEffect(() => {
    if (!(canTestPurchaseGst && testGst) && !postToBooks) return;
    let active = true;
    setLedgerAccountError("");
    void ledgerRequest<LedgerAccount[]>("/accounts").then(result => {
      if (!Array.isArray(result) || result.some(account =>
        !account || typeof account.id !== "string" || typeof account.code !== "string"
        || typeof account.name !== "string" || typeof account.is_active !== "boolean")) {
        throw new Error("The ledger accounts response was invalid.");
      }
      if (active) setLedgerAccounts(result);
    }).catch(failure => {
      if (active) {
        setLedgerAccounts([]);
        setLedgerAccountError(failure instanceof Error ? failure.message : "Could not load ledger accounts.");
      }
    });
    return () => { active = false; };
  }, [canTestPurchaseGst, testGst, postToBooks]);

  useEffect(() => {
    let active = true;
    if (paymentTarget) {
      setPaymentHistoryLoading(true); setPaymentHistoryError(""); setPaymentHistory([]); setPaymentNext(null);
      api.purchasePayments(paymentTarget.id, paymentSize, paymentCursors[paymentPage]).then(result => {
        if (active) { setPaymentHistory(result.items); setPaymentNext(result.next_cursor || null); }
      }).catch(failure => {
        if (active) setPaymentHistoryError(failure instanceof Error ? failure.message : "Unable to load payment history.");
      }).finally(() => { if (active) setPaymentHistoryLoading(false); });
    }
    return () => { active = false; };
  }, [paymentTarget?.id, paymentSize, paymentCursors, paymentPage]);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    setMessage(null);
    setSaving(true);

    try {
      const amountPaid = Number(form.amount_paid || 0);

      if (!form.vendor_party_id) throw new Error("Choose the supplier (or add a new one with '+ New supplier').");
      if (form.purchase_date && form.purchase_date > today) throw new Error("The purchase date cannot be in the future.");
      const missingHsn = lines.findIndex((line) => !hsnMasters.some((master) => master.code === line.hsn));
      if (missingHsn >= 0) {
        throw new Error(`Item ${missingHsn + 1}: choose its HSN / SAC code (or add one with '+ New HSN code').`);
      }
      if (![subtotal, gstTotal, total].every(Number.isFinite)) {
        throw new Error("Line amounts are invalid or exceed the supported monetary limit.");
      }
      if (!subtotal || subtotal < 0) throw new Error("Subtotal must be greater than or equal to zero.");
      if (total <= 0) throw new Error("Total must be greater than zero.");
      if (gstInCost && !gstInCostConfirmed) {
        throw new Error("This supplier has no GSTIN. Add their GSTIN in Contacts first, or tick 'Record the full amount as purchase cost'.");
      }
      if (amountPaid < 0) throw new Error("Amount paid cannot be negative.");
      if (amountPaid > total) throw new Error("Amount paid cannot exceed total.");
      if (amountPaid > 0 && !form.payment_mode) {
        throw new Error("You entered an amount paid. Choose how it was paid (cash, UPI, card, bank or cheque).");
      }
      if (amountPaid > 0 && !form.account_id) {
        throw new Error("You entered an amount paid. Choose the cash or bank account the money came from.");
      }
      if (gstReviewEnabled && gstTreatment && gstTotal > 0
          && [gstReview.cgst, gstReview.sgst, gstReview.igst].some(value => !/^\d+(?:\.\d{1,2})?$/.test(value))) {
        throw new Error("Enter CGST, SGST and IGST from the supplier's bill (type 0 where the bill has none).");
      }
      if (gstReviewEnabled && gstTreatment && gstTotal > 0
          && Math.abs(Number(gstReview.cgst) + Number(gstReview.sgst) + Number(gstReview.igst) - gstTotal) > 0.005) {
        throw new Error(`CGST + SGST + IGST must add up to ${gstTotal.toFixed(2)}, the GST on the items.`);
      }
      if (gstReviewEnabled && companyGstRegistered === null) {
        throw new Error("Wait until the company's GST registration status has loaded before recording this purchase.");
      }

      const purchase: PurchaseCreateInput = {
        idempotency_key:requestKey,
        store_id: storeContext.selectedId || undefined,
        attachments,
        lines,
        vendor_party_id: form.vendor_party_id,
        purchase_date: form.purchase_date || undefined,
        bill_number: form.bill_number || undefined,
        subtotal,
        gst_total: gstTotal,
        total,
        amount_paid: amountPaid,
        payment_mode: amountPaid > 0 ? form.payment_mode || undefined : undefined,
        account_id: amountPaid > 0 ? form.account_id || undefined : undefined,
        reference: form.reference || undefined,
        due_date: form.due_date || undefined,
        notes: form.notes || undefined,
        receipt_type: form.receipt_type,
        received_now: postToBooks || (form.received_now && form.receipt_type !== "SERVICE"),
        ...(gstReviewEnabled && gstTreatment ? { gst_review: {
          treatment: gstTreatment,
          cgst: gstTotal > 0 ? gstReview.cgst : "0",
          sgst: gstTotal > 0 ? gstReview.sgst : "0",
          igst: gstTotal > 0 ? gstReview.igst : "0",
        } } : {}),
      };
      let created: Purchase;
      if (postToBooks) {
        const manual = lines.findIndex(line => !line.product_id && !line.new_product);
        if (manual >= 0) {
          throw new Error(`Item ${manual + 1} is not a product. In 'Product', pick one from your list or choose '+ New product'. `
            + "Services such as repairs, rent or transport go under Accounting → Expenses.");
        }
        if (gstTotal > 0 && !gstTreatment) {
          throw new Error("Choose how the supplier's GST is treated: claim it back, or add it to the cost.");
        }
        const result = await ledgerRequest<{ purchase: Purchase; voucher_id: string; scope: string }>(
          "/product-purchases", { method: "POST", body: JSON.stringify({
            purchase, payable_account_id: null,
            inventory_account_id: testGstAccounts.expense_account_id || null,
            cgst_account_id: testGstAccounts.cgst_account_id || null,
            sgst_account_id: testGstAccounts.sgst_account_id || null,
            igst_account_id: testGstAccounts.igst_account_id || null,
            confirmation: "POST PURCHASE AND RECEIVE GOODS",
          }) });
        if (!result?.purchase?.id || !result.voucher_id) {
          throw new Error("We could not confirm the purchase was saved. Press Save purchase again — it will not be saved twice.");
        }
        created = result.purchase;
      } else if (testGst) {
        if (!canTestPurchaseGst || !testGstConfirmed || !gstReview.treatment
            || form.receipt_type !== "SERVICE" || form.received_now || amountPaid !== 0
            || form.payment_mode || form.account_id || lines.some(line => line.product_id || line.variant_id || line.new_product)) {
          throw new Error("Confirm an unpaid non-stock service and enter its GST classification.");
        }
        for (const [field, type] of [["payable_account_id", "liability"], ["expense_account_id", "expense"]] as const) {
          if (!ledgerAccounts.some(account => account.id === testGstAccounts[field] && account.is_active && account.account_type === type)) {
            throw new Error("Select active payable and expense ledger accounts.");
          }
        }
        const result = await ledgerRequest<{ purchase: Purchase; voucher_id: string; replayed: boolean; scope: string }>(
          "/test-purchase-gst", { method: "POST", body: JSON.stringify({
            purchase, ...testGstAccounts,
            cgst_account_id: testGstAccounts.cgst_account_id || null,
            sgst_account_id: testGstAccounts.sgst_account_id || null,
            igst_account_id: testGstAccounts.igst_account_id || null,
            confirmation: "POST TEST GST PURCHASE ONLY",
          }) });
        if (!result || result.scope !== "test_only" || typeof result.voucher_id !== "string" || !result.voucher_id
            || typeof result.replayed !== "boolean" || !result.purchase || typeof result.purchase.id !== "string") {
          throw new Error("The GST purchase response was invalid.");
        }
        created = result.purchase;
      } else {
        created = await api.createPurchase(purchase);
      }

      setForm(EMPTY_FORM);
      setGstReview(EMPTY_GST_REVIEW);
      setRequestKey(postingKey());
      setAttachments([]);
      setAttachmentTarget(created);
      setLines([newTaxLine()]);
      setTestGst(false);
      setTestGstConfirmed(false);
      setMessage(postToBooks ? "Purchase saved. Stock went up and the bill is in the books."
        : testGst ? "GST service purchase and ledger voucher posted. Refund all payments before cancelling."
        : created.receipt_status === "RECEIVED" ? "Purchase bill posted and goods added to stock." : "Purchase bill posted.");
      await load();
    } catch (saveError) {
      const detail = saveError instanceof Error ? saveError.message : "Unable to create purchase.";
      setError(detail);
    } finally {
      setSaving(false);
    }
  };

  const saveNewSupplier = async () => {
    if (!newSupplier) return;
    const name = newSupplier.name.trim();
    if (!name) { setError("Type the supplier's name."); return; }
    setSupplierSaving(true);
    try {
      const created = await api.createParty({ party_type: "vendor", legal_name: name,
        phone: newSupplier.phone.trim() || undefined, gst_number: newSupplier.gstin.trim().toUpperCase() || undefined });
      setVendors(previous => [...previous.filter(party => party.id !== created.id), created]);
      setForm(previous => ({ ...previous, vendor_party_id: created.id }));
      setLines([newTaxLine()]);
      setNewSupplier(null);
      setMessage(`${created.legal_name} added as a supplier.`);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not add the supplier.");
    } finally {
      setSupplierSaving(false);
    }
  };

  const startReceiptConfirm = (purchase: Purchase) => {
    setReceiptTarget(purchase);
    setReceiptForm({
      receipt_type: purchase.receipt_type,
      received_at: "",
      received_notes: "",
    });
    setError(null);
    setMessage(null);
  };

  const submitReceiptConfirm = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!receiptTarget) return;

    setConfirmingReceipt(true);
    setError(null);
    setMessage(null);

    try {
      await api.confirmPurchaseReceipt(receiptTarget.id, {
        receipt_type: receiptForm.receipt_type,
        received_at: receiptForm.received_at || undefined,
        received_notes: receiptForm.received_notes || undefined,
      });
      setReceiptTarget(null);
      setReceiptForm(EMPTY_RECEIPT_FORM);
      setMessage("Purchase receipt confirmed.");
      await load();
    } catch (confirmError) {
      setError(
        confirmError instanceof Error
          ? confirmError.message
          : "Unable to confirm purchase receipt."
      );
    } finally {
      setConfirmingReceipt(false);
    }
  };

  const startPayment = (purchase: Purchase) => {
    setPaymentCursors([null]); setPaymentPage(0);
    setTestGstPaymentAcknowledged(false);
    setTestGstRefundDate("");
    setPaymentTarget(purchase);
    setPaymentForm({
      amount: purchase.balance_amount > 0 ? purchase.balance_amount.toFixed(2) : "",
      account_id: "",
      payment_mode: "",
      idempotency_key: createIdempotencyKey("purchase-payment"),
      payment_date: "",
      reference: purchase.reference || "",
      notes: "",
    });
    setError(null);
    setMessage(null);
  };

  const refundTestGstPayment = async (payment: PurchasePayment) => {
    if (!payment.test_gst_transaction_id || payment.reversed_at !== null || !payment.account_name
        || !Number.isFinite(payment.amount) || payment.amount <= 0 || !payment.payment_date
        || !canTestPurchaseGstPayments) return;
    if (!testGstRefundDate || testGstRefundDate < payment.payment_date) {
      setError("Enter the actual refund date, not earlier than the payment date.");
      return;
    }
    if (!window.confirm(`Has the supplier actually refunded the whole payment of ${payment.amount.toFixed(2)} into ${payment.account_name}, its original account? This records the refund; it does not transfer money.`)) return;
    setTestGstRefunding(true);
    setError(null);
    try {
      await api.reverseAccountTransaction(payment.test_gst_transaction_id, { transaction_date: testGstRefundDate });
      setPaymentTarget(null);
      setPaymentHistory([]);
      setTestGstRefundDate("");
      setMessage("Purchase payment refund recorded. Refresh the purchase before cancelling.");
      await load();
    } catch (refundError) {
      const detail = refundError instanceof Error ? refundError.message : "Unable to record the refund.";
      setError(`${detail} If the outcome is uncertain, refresh payment history before retrying; do not refund twice.`);
    } finally {
      setTestGstRefunding(false);
    }
  };

  const submitPayment = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!paymentTarget) return;

    setPaying(true);
    setError(null);
    setMessage(null);
    try {
      if (paymentTarget.test_purchase_gst_voucher_id &&
          (!canTestPurchaseGstPayments || !testGstPaymentAcknowledged)) {
        throw new Error("Confirm the test payment limitations before recording this payment.");
      }
      const amount = Number(paymentForm.amount);
      if (!amount || amount <= 0) throw new Error("Payment amount must be greater than zero.");
      if (amount - paymentTarget.balance_amount > 0.0001) {
        throw new Error("Payment amount cannot exceed purchase balance.");
      }
      if (!paymentForm.account_id) throw new Error("Select account for payment.");
      if (!paymentForm.payment_mode) throw new Error("Payment mode is required.");

      await api.addPurchasePayment(paymentTarget.id, {
        amount,
        account_id: paymentForm.account_id,
        payment_mode: paymentForm.payment_mode,
        idempotency_key: paymentForm.idempotency_key,
        payment_date: paymentForm.payment_date || undefined,
        reference: paymentForm.reference || undefined,
        notes: paymentForm.notes || undefined,
      });

      setPaymentTarget(null);
      setPaymentForm(EMPTY_PAYMENT_FORM);
      setPaymentHistory([]);
      setMessage("Purchase payment recorded.");
      await load();
    } catch (payError) {
      setError(payError instanceof Error ? payError.message : "Unable to record purchase payment.");
    } finally {
      setPaying(false);
    }
  };

  const exportPurchaseRegisterCsv = (enteredGstOnly = false) => {
    void (async () => {
      setError(null);
      setMessage(null);
      try {
        const blob = await api.exportPurchaseRegisterCsv({
          all_dates: true, from_date: historyDates.from || undefined, to_date: historyDates.to || undefined,
          payment_status: paymentStatus || undefined, store_id: storeFilter || undefined,
          ...(enteredGstOnly ? { entered_gst_only: true } : {}),
        });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `purchase_register_${enteredGstOnly ? "entered_gst_" : ""}${new Date().toISOString().slice(0, 10)}.csv`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
        setMessage(enteredGstOnly ? "Purchase register with entered GST exported." : "Purchase register exported.");
      } catch (exportError) {
        setError(exportError instanceof Error ? exportError.message : "Unable to export purchase register.");
      }
    })();
  };

  const exportApAgingCsv = () => {
    void (async () => {
      setError(null);
      setMessage(null);
      try {
        const blob = await api.exportApAgingCsv();
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `ap_aging_${new Date().toISOString().slice(0, 10)}.csv`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
        setMessage("AP aging exported.");
      } catch (exportError) {
        setError(exportError instanceof Error ? exportError.message : "Unable to export AP aging.");
      }
    })();
  };

  return (
    <div className="ops-page purchases-page">
      <section className="ops-hero">
        <PortalHomeLink />
        <p className="eyebrow">Operations</p>
        <h1>Purchases</h1>
        <p>
          Record supplier bills and track unpaid balances. Partial or full payment can be posted while
          creating the purchase.
        </p>
        {user?.role === "owner" || user?.role === "admin"
          ? <p><Link className="ops-action-link" to="/portal/bulk-upload" state={{ kind: "purchases" }}>Many bills? Upload them from Excel</Link>
            {" · "}<Link className="ops-action-link" to="/portal/accounting/purchase-returns">Returning goods to a supplier?</Link></p> : null}
      </section>

      <section className="ops-grid">
        <article className="ops-card">
          <div className="ops-card-head">
            <h2>Create Purchase Bill</h2>
          </div>

          {error ? <FloatingAlert key={errorSeq}>{error}</FloatingAlert> : null}
          {loadErrors.map(failure => <FloatingAlert key={failure}>{failure}</FloatingAlert>)}
          {storeContext.error ? <FloatingAlert>{storeContext.error}</FloatingAlert> : null}
          {loading ? <p role="status">Loading purchase data...</p> : null}
          {loadErrors.length || storeContext.error ? <button className="ops-link-btn" type="button" disabled={loading} onClick={() => { void load(); void storeContext.reload(); }}>Retry loading purchase data</button> : null}
          {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}

          <form className="ops-form" onSubmit={submit}>
            <StoreSelect value={storeContext.selectedId} onChange={storeContext.setSelectedId} stores={storeContext.stockStores} label="Receiving store" />
            <PartySelect parties={vendors} value={form.vendor_party_id} label="Supplier" required disabled={saving}
              onChange={id => { setForm(previous => ({ ...previous, vendor_party_id: id })); setLines([newTaxLine()]); setGstInCostConfirmed(false); }} />
            {newSupplier ? <div className="purchase-inline-create" role="group" aria-label="New supplier" onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); void saveNewSupplier(); } }}>
              <strong>New supplier</strong>
              <label>Name<input autoFocus value={newSupplier.name} maxLength={200}
                onChange={event => setNewSupplier(previous => previous && ({ ...previous, name: event.target.value }))} /></label>
              <label>Phone (optional)<input value={newSupplier.phone} inputMode="tel" maxLength={20}
                onChange={event => setNewSupplier(previous => previous && ({ ...previous, phone: event.target.value }))} /></label>
              <label>GSTIN (optional)<input value={newSupplier.gstin} maxLength={15}
                onChange={event => setNewSupplier(previous => previous && ({ ...previous, gstin: event.target.value }))} /></label>
              <div className="purchase-inline-actions">
                <button type="button" className="btn" disabled={supplierSaving} onClick={() => void saveNewSupplier()}>
                  {supplierSaving ? "Adding..." : "Add supplier"}</button>
                <button type="button" className="btn light" disabled={supplierSaving} onClick={() => setNewSupplier(null)}>Cancel</button>
              </div>
            </div> : <button type="button" className="ops-action-link" disabled={saving}
              onClick={() => setNewSupplier({ name: "", phone: "", gstin: "" })}>+ New supplier</button>}

            <label>
              Purchase date (date on the supplier's bill)
              <input
                type="date"
                max={today}
                value={form.purchase_date}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, purchase_date: event.target.value }))
                }
              />
            </label>

            <label>
              Supplier's bill number
              <input
                required
                value={form.bill_number}
                onChange={(event) => setForm((prev) => ({ ...prev, bill_number: event.target.value }))}
              />
            </label>
            <p className="ops-copy-note">Leave the date empty for today. Older bills can be entered with their own date. The same supplier, date, amount and bill number cannot be entered twice.</p>

            <label>
              What did you buy?
              <select
                value={form.receipt_type}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    receipt_type: event.target.value as "PRODUCT" | "STOCK" | "SERVICE",
                  }))
                }
              >
                <option value="PRODUCT">Goods / stock items</option>
                <option value="SERVICE">Services or things we use ourselves (no stock)</option>
              </select>
            </label>
            {form.receipt_type === "SERVICE" ? <p className="ops-copy-note">Things used up in the shop — electricity, rent, repairs, cleaning
              supplies, stationery, tea — are expenses, not stock. To get them into the books, record them under Accounting → Expenses.</p> : null}

            <TaxLinesEditor lines={lines} masters={hsnMasters} products={inventory} vendorId={form.vendor_party_id} onChange={setLines} disabled={saving}
              onHsnCreated={master => setHsnMasters(previous => [...previous.filter(item => item.id !== master.id), master])} />

            {gstInCost ? <div className="purchase-books-note" role="note">
              <p><strong>{selectedVendor?.legal_name || "This supplier"} has no GSTIN saved.</strong> GST on a bill can only be
                claimed back when the supplier is GST registered. You have two choices:</p>
              <ol>
                <li>If the supplier's bill shows a GSTIN, add it to the supplier in <Link to="/portal/parties">Contacts</Link> first,
                  then come back ? the GST of {lineTotals.gstTotal.toFixed(2)} will be recorded separately.</li>
                <li>If they are not GST registered, record the whole bill of {total.toFixed(2)} as the cost of the goods. No GST is recorded.</li>
              </ol>
              <label className="ops-toggle"><input type="checkbox" checked={gstInCostConfirmed} disabled={saving}
                onChange={event => setGstInCostConfirmed(event.target.checked)} />Record the full amount as purchase cost</label>
            </div> : null}

            {postToBooks ? <div className="purchase-books-note">
              <p><strong>Saving this bill will:</strong> add the items to stock at this shop, add the bill to
                "Suppliers we owe", put claimable GST into "GST we paid", and take any amount paid now out of the account you choose.</p>
              <p className="ops-copy-note">Enter the bill when the goods arrive. New products are added to Product Inventory as drafts — set their selling price there before selling.</p>
              <details className="purchase-advanced">
                <summary>Accounts used (change only if your accountant asks)</summary>
                {ledgerAccountError ? <p role="alert">{ledgerAccountError}</p> : null}
                <p className="ops-copy-note">What you owe always goes to "Suppliers we owe" automatically.</p>
                {([["expense_account_id", "Stock value", "asset"],
                   ["cgst_account_id", "CGST paid", "asset"], ["sgst_account_id", "SGST paid", "asset"],
                   ["igst_account_id", "IGST paid", "asset"]] as const).map(([field, label, type]) =>
                  <label key={field}>{label}
                    <select value={testGstAccounts[field]} disabled={saving}
                      onChange={event => setTestGstAccounts(previous => ({ ...previous, [field]: event.target.value }))}>
                      <option value="">Standard account (recommended)</option>
                      {ledgerAccounts.filter(account => account.is_active && account.account_type === type)
                        .map(account => <option key={account.id} value={account.id}>{account.name}</option>)}
                    </select>
                  </label>)}
              </details>
            </div> : null}
            {!canTestPurchaseGst && testGst ? <p role="alert">
              A saved GST ledger posting is unavailable for this account.
              <button type="button" className="ops-link-btn" disabled={saving} onClick={() => {
                setTestGst(false); setTestGstConfirmed(false);
              }}>Discard test posting selection</button>
            </p> : null}
            {canPostGoods && form.receipt_type !== "SERVICE" ? <p className="ops-copy-note">Paying for a service (repairs, transport, rent, electricity)? Record it under Accounting → Expenses instead — this page is for buying goods.</p> : null}
            {canTestPurchaseGst && !canPostGoods ? <>
              <label className="ops-toggle"><input type="checkbox" checked={testGst} disabled={saving}
                onChange={event => {
                  setTestGst(event.target.checked);
                }} />Post this service purchase to the GST ledger</label>
              {testGst ? <>
                <p className="ops-error" role="note">Test only: unpaid non-stock services with explicit supplier GST components.
                  Receipt changes are unavailable. Refund every test payment before cancelling.
                  This does not complete GST accounting or determine input tax eligibility.</p>
                {ledgerAccountError ? <p className="ops-error" role="alert">{ledgerAccountError}</p> : null}
                {([["payable_account_id", "Payable", "liability"], ["expense_account_id", "Expense", "expense"],
                   ["cgst_account_id", "CGST input", "asset"], ["sgst_account_id", "SGST input", "asset"],
                   ["igst_account_id", "IGST input", "asset"]] as const).map(([field, label, type]) =>
                  <label key={field}>{label} ledger account
                    <select value={testGstAccounts[field]} disabled={saving}
                      required={field === "payable_account_id" || field === "expense_account_id"}
                      onChange={event => setTestGstAccounts(previous => ({ ...previous, [field]: event.target.value }))}>
                      <option value="">Select account</option>
                      {ledgerAccounts.filter(account => account.is_active && account.account_type === type)
                        .map(account => <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
                    </select>
                  </label>)}
                <label className="ops-toggle"><input type="checkbox" checked={testGstConfirmed} disabled={saving}
                  onChange={event => setTestGstConfirmed(event.target.checked)} />I confirm this is a service purchase.</label>
              </> : null}
            </> : null}
            {gstReviewEnabled && companyGstRegistered !== null ? <>{companyGstRegistered === false ?
              <p className="ops-copy-note"><strong>Supplier GST is part of this purchase cost.</strong> Your company is not GST registered, so it cannot claim this GST back. Include the supplier's GST in the goods' cost or expense.</p> :
              <label>
                GST on this bill
                <select value={gstReview.treatment} onChange={event => setGstReview(prev => ({ ...prev, treatment: event.target.value as GstReviewForm["treatment"] }))}>
                  <option value="">Choose one</option>
                  <option value="recoverable_input_tax">We will claim this GST back (usual for goods we sell)</option>
                  <option value="nonrecoverable_cost">We cannot claim it — add it to the cost</option>
                </select>
              </label>}
            {companyGstRegistered !== false ? <p className="ops-copy-note">Claimed GST is reduced from the GST you collect on sales. If unsure, ask your accountant.</p> : null}
            {gstTreatment && gstTotal > 0 ? <>
              <div className="purchase-gst-split">
                {(["cgst", "sgst", "igst"] as const).map(component => <label key={component}>
                  {component.toUpperCase()}
                  <input type="text" inputMode="decimal" required value={gstReview[component]} placeholder="0"
                    onChange={event => setGstReview(prev => ({ ...prev, [component]: event.target.value }))} />
                </label>)}
              </div>
              <p className="ops-copy-note">Copy these from the supplier's bill (0 if not shown). Same state: CGST + SGST. Other state: IGST. Together they must be {gstTotal.toFixed(2)}.</p>
            </> : null}
            </> : null}

            <label>
              Amount paid now
              <input
                type="number"
                step="0.01"
                min="0"
                value={form.amount_paid}
                onChange={(event) => setForm((prev) => ({ ...prev, amount_paid: event.target.value }))}
              />
            </label>
            <p className="ops-copy-note">Leave 0 if you will pay later. The unpaid part stays in "Suppliers we owe" until you press Pay in the list.</p>

            {Number(form.amount_paid) > 0 ? <>
              <label>
                Paid by
                <select
                  required
                  value={form.payment_mode}
                  onChange={(event) => {
                    const mode = event.target.value;
                    const matches = payOutAccounts(accounts, mode);
                    setForm((prev) => ({ ...prev, payment_mode: mode,
                      account_id: matches.length === 1 ? matches[0].id : matches.some(account => account.id === prev.account_id) ? prev.account_id : "" }));
                  }}
                >
                  <option value="">Choose</option>
                  <option value="cash">Cash</option>
                  <option value="upi">UPI (from the bank)</option>
                  <option value="card">Debit card</option>
                  <option value="bank">Bank transfer</option>
                  <option value="cheque">Cheque</option>
                </select>
              </label>

              <label>
                Paid from account
                <select
                  required
                  value={form.account_id}
                  onChange={(event) => setForm((prev) => ({ ...prev, account_id: event.target.value }))}
                >
                  <option value="">Choose account</option>
                  {paidFromAccounts.map((account) => (
                    <option key={account.id} value={account.id}>
                      {account.nickname}
                    </option>
                  ))}
                </select>
              </label>
              <p className="ops-copy-note">Pay suppliers from your bank account, or from cash for small bills paid at the shop. Card machine and UPI collection accounts only receive customer money, so they are not listed.</p>

              <label>
                Payment reference (UPI / cheque no., optional)
                <input
                  value={form.reference}
                  onChange={(event) => setForm((prev) => ({ ...prev, reference: event.target.value }))}
                />
              </label>
            </> : null}

            {Number(form.amount_paid || 0) < total ? <label>
              Pay by (due date, optional)
              <input
                type="date"
                value={form.due_date}
                onChange={(event) => setForm((prev) => ({ ...prev, due_date: event.target.value }))}
              />
            </label> : null}

            <label>
              Notes
              <textarea
                rows={2}
                value={form.notes}
                onChange={(event) => setForm((prev) => ({ ...prev, notes: event.target.value }))}
              />
            </label>

            {form.receipt_type !== "SERVICE" && !postToBooks ? <label className="ops-toggle">
              <input
                type="checkbox"
                checked={!!form.received_now}
                onChange={(event) => setForm((prev) => ({ ...prev, received_now: event.target.checked }))}
              />
              Goods have arrived in the shop (stock goes up now)
            </label> : null}

            <AttachmentPicker value={attachments} onChange={setAttachments} disabled={saving} onBusyChange={setAttachmentReading} />
            {error ? <p className="ops-error purchase-submit-error" role="alert">{error}</p> : null}
            {!loading && !hsnMasters.length ? <p className="ops-copy-note">Add at least one HSN code (use '+ New HSN code' in Items) before saving.</p> : null}
            {loadErrors.length || storeContext.error ? <p className="ops-error">Some details did not load. Press 'Retry loading purchase data' at the top.</p> : null}
            <button className="btn" type="submit" disabled={saving || loading || !!loadErrors.length || !!storeContext.error || attachmentReading || !hsnMasters.length}>
              {saving ? "Saving..." : "Save purchase"}
            </button>
          </form>
        </article>

        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Purchase Bills</h2>
            <span className="catalog-count">{purchases.length} records on this page</span>
          </div>

          <div className="purchase-list-filters">
            <HistoryDateFilter onChange={range => { setPurchaseCursors([null]); setPurchasePage(0); setHistoryDates(range); }} />
            <label>Payment
              <select value={paymentStatus} onChange={(event) => { setPaymentStatus(event.target.value); setPurchaseCursors([null]); setPurchasePage(0); }}>
                <option value="">All bills</option>
                <option value="UNPAID">Not paid</option>
                <option value="PARTIAL">Part paid</option>
                <option value="PAID">Fully paid</option>
              </select>
            </label>
            <button className="btn light" type="button" onClick={() => void load()}>
              Refresh
            </button>
            <details className="purchase-download-menu">
              <summary className="btn light">Download</summary>
              <div>
                <button className="ops-link-btn" type="button" onClick={() => exportPurchaseRegisterCsv()}>
                  Purchase register (bills shown)
                </button>
                {gstReviewEnabled ? <button className="ops-link-btn" type="button" title="Leaves GST blank where it was not entered from the bill"
                  onClick={() => exportPurchaseRegisterCsv(true)}>
                  Purchase register — GST as entered
                </button> : null}
                <button className="ops-link-btn" type="button" onClick={exportApAgingCsv}>
                  What we owe suppliers (by age)
                </button>
              </div>
            </details>
          </div>

          {loading ? <p>Loading...</p> : null}

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Voucher</th>
                  <th>Supplier</th>
                  <th>Bill #</th>
                  <th>Total</th>
                  <th>Paid</th>
                  <th>Balance</th>
                  <th>Status</th>
                  {gstReviewEnabled ?                   <th>GST</th> : null}
                  <th>Goods</th>
                  <th>Due</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {purchases.length === 0 ? (
                  <tr>
                    <td colSpan={gstReviewEnabled ? 12 : 11}>{loading ? "Loading purchases..." : loadErrors.some(error => error.startsWith("Purchase history:")) ? "Unable to load purchases." : "No purchases on this page."}</td>
                  </tr>
                ) : (
                  purchases.map((item) => {
                    const goodsLinked = !!item.test_purchase_gst_voucher_id &&
                      (item.receipt_type === "PRODUCT" || item.receipt_type === "STOCK");
                    return (
                    <tr key={item.id}>
                      <td>{item.purchase_date}</td>
                      <td>{item.voucher_number || ""}</td>
                      <td>{item.vendor_name}</td>
                      <td>{item.bill_number || "-"}</td>
                      <td>{item.total.toFixed(2)}</td>
                      <td>{item.amount_paid.toFixed(2)}</td>
                      <td>{item.balance_amount.toFixed(2)}</td>
                      <td>{item.status==='CANCELLED'?'CANCELLED':item.payment_status}</td>
                      {gstReviewEnabled ? <td>{item.gst_review ? <span>{item.gst_review.treatment === "recoverable_input_tax" ? "Claimed" : "Added to cost"}{item.test_purchase_gst_voucher_id ? item.status === "CANCELLED" ? " (reversed)" : " (in books)" : ""}<br />CGST {item.gst_review.cgst}, SGST {item.gst_review.sgst}, IGST {item.gst_review.igst}</span> : "—"}</td> : null}
                      <td>{item.receipt_status === "RECEIVED" ? "Received" : "Not yet"}</td>
                      <td>{item.due_date || "-"}</td>
                      <td>
                        <div className="ops-list-tools">
                          {goodsLinked ? <span className="ops-copy-note">In the books.</span> :
                            item.test_purchase_gst_voucher_id ? <span>GST ledger linked; receipt changes are unavailable.
                            {item.amount_paid > 0 ? " Refund all test payments before cancelling." :
                              canTestPurchaseGstPayments ? " Test payments require explicit refund recording." : " Payments are unavailable."}</span> : null}
                          <button className="ops-link-btn" type="button" title="Receipts and bills" aria-label={`Attachments for purchase ${item.bill_number || item.id}`}
                            onClick={() => setAttachmentTarget(item)}><Paperclip size={16} aria-hidden="true" /> Files</button>
                          {item.status!=='CANCELLED' && !goodsLinked && !(item.test_purchase_gst_voucher_id && item.amount_paid > 0)?<button className="ops-link-btn" type="button" title={item.amount_paid>0?"Cancel this bill; its payments become refunds the supplier owes":"Cancel this unpaid bill"} onClick={()=>setCancelTarget(item)}>Cancel Bill</button>:null}
                          {item.status!=='CANCELLED' && item.test_purchase_gst_voucher_id && item.amount_paid > 0 &&
                            (item.balance_amount <= 0 || !canTestPurchaseGstPayments) ?
                            <button className="ops-link-btn" type="button" onClick={() => startPayment(item)}>View payments</button> : null}
                          {item.status!=='CANCELLED'&&item.balance_amount > 0 && (!item.test_purchase_gst_voucher_id || canTestPurchaseGstPayments) ? (
                            <button
                              className="ops-link-btn"
                              type="button"
                              onClick={() => void startPayment(item)}
                            >
                              Pay
                            </button>
                          ) : null}
                          {item.status!=='CANCELLED'&&item.receipt_status !== "RECEIVED" && !item.test_purchase_gst_voucher_id ? (
                            <button
                              className="ops-link-btn"
                              type="button"
                              onClick={() => startReceiptConfirm(item)}
                            >
                              Confirm Receipt
                            </button>
                          ) : null}
                          {canDelete && !item.test_purchase_gst_voucher_id ? <button className="ops-link-btn" type="button" onClick={() => setDeleteTarget({ kind: "purchase", id: item.id,
                            title: `bill ${item.voucher_number || item.bill_number || item.vendor_name}` })}>Delete</button> : null}
                        </div>
                      </td>
                    </tr>
                  ); })
                )}
              </tbody>
            </table>
          </div>
          <CursorPagination size={purchasePageSize} page={purchasePage} hasNext={!!purchaseNext} busy={loading} onSize={size => { setPurchasePageSize(size); setPurchaseCursors([null]); setPurchasePage(0); }} onPrevious={() => setPurchasePage(page => page - 1)} onNext={() => { if (purchaseNext) { setPurchaseCursors(previous => [...previous.slice(0, purchasePage + 1), purchaseNext]); setPurchasePage(page => page + 1); } }} />

          {cancelTarget ? <CancelDocumentDialog kind="purchase" id={cancelTarget.id} number={cancelTarget.bill_number || cancelTarget.voucher_number || cancelTarget.id.slice(0, 8)}
            paid={Number(cancelTarget.amount_paid || 0)} onClose={() => setCancelTarget(null)} onDone={result => {
              const refunds = result.refunds?.length || 0; setCancelTarget(null);
              setMessage(`Bill cancelled.${refunds ? ` ${refunds} supplier refund(s) are pending in Settlements ? Refunds.` : ""}`); void load();
            }} /> : null}

          {deleteTarget ? <DeleteTransactionDialog kind={deleteTarget.kind} id={deleteTarget.id} title={deleteTarget.title}
            onClose={() => setDeleteTarget(null)} onDone={async result => {
              setDeleteTarget(null); setPaymentTarget(null); setMessage(`Deleted ${result.label}.`); await load();
            }} /> : null}

          {attachmentTarget ? <AttachmentManager key={attachmentTarget.id} entity="purchase" recordId={attachmentTarget.id}
            title={attachmentTarget.bill_number || attachmentTarget.vendor_name} onClose={() => setAttachmentTarget(null)} /> : null}

          {paymentTarget ? (
            <div className="ops-inline-block">
              <h3>
                Record Payment: {paymentTarget.vendor_name} ({paymentTarget.bill_number || "No bill #"})
              </h3>
              <p>Outstanding Balance: {paymentTarget.balance_amount.toFixed(2)}</p>
              {paymentTarget.balance_amount > 0 && (!paymentTarget.test_purchase_gst_voucher_id || canTestPurchaseGstPayments) ? <form className="ops-form" onSubmit={submitPayment}>
                {paymentTarget.test_purchase_gst_voucher_id ? <label className="ops-toggle">
                  <input type="checkbox" checked={testGstPaymentAcknowledged}
                    onChange={event => setTestGstPaymentAcknowledged(event.target.checked)} />
                  I understand this test payment requires a whole refund to the original account before cancellation.
                </label> : null}
                <label>
                  Amount
                  <input
                    type="number"
                    step="0.01"
                    value={paymentForm.amount}
                    onChange={(event) =>
                      setPaymentForm((prev) => ({ ...prev, amount: event.target.value }))
                    }
                    required
                  />
                </label>

                <label>
                  Account
                  <select
                    value={paymentForm.account_id}
                    onChange={(event) =>
                      setPaymentForm((prev) => ({ ...prev, account_id: event.target.value }))
                    }
                    required
                  >
                    <option value="">Select account</option>
                    {payOutAccounts(accounts, paymentForm.payment_mode).map((account) => (
                      <option key={account.id} value={account.id}>
                        {account.nickname}
                      </option>
                    ))}
                  </select>
                </label>

                <label>
                  Payment Mode
                  <select
                    value={paymentForm.payment_mode}
                    onChange={(event) => {
                      const mode = event.target.value;
                      const matches = payOutAccounts(accounts, mode);
                      setPaymentForm((prev) => ({ ...prev, payment_mode: mode,
                        account_id: matches.some(account => account.id === prev.account_id) ? prev.account_id
                          : matches.length === 1 ? matches[0].id : "" }));
                    }}
                    required
                  >
                    <option value="">Choose</option>
                    <option value="cash">Cash</option>
                    <option value="upi">UPI (from the bank)</option>
                    <option value="card">Debit card</option>
                    <option value="bank">Bank transfer</option>
                    <option value="cheque">Cheque</option>
                  </select>
                </label>

                <label>
                  Payment Date
                  <input
                    type="date"
                    value={paymentForm.payment_date}
                    onChange={(event) =>
                      setPaymentForm((prev) => ({ ...prev, payment_date: event.target.value }))
                    }
                  />
                </label>

                <label>
                  Reference
                  <input
                    value={paymentForm.reference}
                    onChange={(event) =>
                      setPaymentForm((prev) => ({ ...prev, reference: event.target.value }))
                    }
                  />
                </label>

                <label>
                  Notes
                  <textarea
                    rows={2}
                    value={paymentForm.notes}
                    onChange={(event) =>
                      setPaymentForm((prev) => ({ ...prev, notes: event.target.value }))
                    }
                  />
                </label>

                <div className="ops-list-tools">
                  <button className="btn" type="submit" disabled={paying || (!!paymentTarget.test_purchase_gst_voucher_id && !testGstPaymentAcknowledged)}>
                    {paying ? "Saving..." : "Save Payment"}
                  </button>
                  <button
                    className="btn"
                    type="button"
                    onClick={() => {
                      setPaymentTarget(null);
                      setPaymentForm(EMPTY_PAYMENT_FORM);
                      setPaymentHistory([]);
                    }}
                  >
                    Cancel
                  </button>
                </div>
              </form> : <button className="btn" type="button" onClick={() => setPaymentTarget(null)}>Close payments</button>}

              {paymentTarget.test_purchase_gst_voucher_id && canTestPurchaseGstPayments ? <>
                <p role="note">Record a refund only after the supplier has returned the entire payment to its original account.
                  This does not transfer money. Partial refunds and other accounts are unsupported.</p>
                <label>Actual refund date
                  <input type="date" value={testGstRefundDate} onChange={event => setTestGstRefundDate(event.target.value)} />
                </label>
              </> : null}
              {paymentHistoryError ? <FloatingAlert>{paymentHistoryError}</FloatingAlert> : null}
              <div className="ops-table-wrap">
                <table className="ops-table">
                  <thead>
                    <tr>
                      <th>Date</th>
                      <th>Amount</th>
                      <th>Mode</th>
                      {paymentTarget.test_purchase_gst_voucher_id ? <th>Original account</th> : null}
                      <th>Reference</th>
                      {paymentTarget.test_purchase_gst_voucher_id ? <th>Test refund</th> : null}
                      {canDelete && !paymentTarget.test_purchase_gst_voucher_id ? <th>Actions</th> : null}
                    </tr>
                  </thead>
                  <tbody>
                    {paymentHistoryLoading ? (
                      <tr>
                        <td colSpan={5}>Loading payment history...</td>
                      </tr>
                    ) : paymentHistory.length === 0 ? (
                      <tr>
                        <td colSpan={5}>{paymentHistoryError ? "Unable to load payment history." : "No payments recorded on this page."}</td>
                      </tr>
                    ) : (
                      paymentHistory.map((entry) => (
                        <tr key={entry.id}>
                          <td>{entry.payment_date}</td>
                          <td>{entry.amount.toFixed(2)}</td>
                          <td>{entry.payment_mode}</td>
                          {paymentTarget.test_purchase_gst_voucher_id ? <td>{entry.account_name || "Unavailable"}</td> : null}
                          <td>{entry.reference || "-"}</td>
                          {paymentTarget.test_purchase_gst_voucher_id ? <td>
                            {entry.reversed_at ? `Refunded${entry.reversal_date ? ` on ${entry.reversal_date}` : ""}` :
                              entry.reversed_at === undefined ? "Status unavailable" :
                              canTestPurchaseGstPayments && entry.test_gst_transaction_id && entry.account_name &&
                              Number.isFinite(entry.amount) && entry.amount > 0 && entry.payment_date ?
                                <button className="ops-link-btn" type="button" disabled={testGstRefunding}
                                  onClick={() => void refundTestGstPayment(entry)}>Record full refund</button> : "Not refunded"}
                          </td> : null}
                          {canDelete && !paymentTarget.test_purchase_gst_voucher_id ? <td><button className="ops-link-btn" type="button" onClick={() => setDeleteTarget({ kind: "purchase_payment", id: entry.id,
                            title: `payment of ${entry.amount.toFixed(2)} on ${entry.payment_date}` })}>Delete</button></td> : null}
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
              <CursorPagination size={paymentSize} page={paymentPage} hasNext={!!paymentNext} busy={paymentHistoryLoading}
                onSize={size => { setPaymentSize(size); setPaymentCursors([null]); setPaymentPage(0); }}
                onPrevious={() => setPaymentPage(page => page - 1)}
                onNext={() => { if (paymentNext) { setPaymentCursors(previous => [...previous.slice(0, paymentPage + 1), paymentNext]); setPaymentPage(page => page + 1); } }} />
            </div>
          ) : null}

          {receiptTarget ? (
            <div className="ops-inline-block">
              <h3>
                Confirm Receipt: {receiptTarget.vendor_name} ({receiptTarget.bill_number || "No bill #"})
              </h3>
              <form className="ops-form" onSubmit={submitReceiptConfirm}>
                <label>
                  What was bought
                  <select
                    value={receiptForm.receipt_type}
                    onChange={(event) =>
                      setReceiptForm((prev) => ({
                        ...prev,
                        receipt_type: event.target.value as "PRODUCT" | "STOCK" | "SERVICE",
                      }))
                    }
                  >
                    <option value="PRODUCT">Goods / stock items</option>
                    {receiptForm.receipt_type === "STOCK" ? <option value="STOCK">Goods / stock items (older bill)</option> : null}
                    <option value="SERVICE">Services or things we use ourselves (no stock)</option>
                  </select>
                </label>

                <p className="ops-copy-note">{receiptForm.receipt_type === "SERVICE" ? "Confirming a service receipt does not add stock." : "Confirming adds the full quantities of all product lines to stock. Partial receipt quantities are not supported."}</p>
                <label>
                  Received At
                  <input
                    type="datetime-local"
                    value={receiptForm.received_at}
                    onChange={(event) =>
                      setReceiptForm((prev) => ({ ...prev, received_at: event.target.value }))
                    }
                  />
                </label>

                <label>
                  Receipt Notes
                  <textarea
                    rows={2}
                    value={receiptForm.received_notes}
                    onChange={(event) =>
                      setReceiptForm((prev) => ({ ...prev, received_notes: event.target.value }))
                    }
                  />
                </label>

                <div className="ops-list-tools">
                  <button className="btn" type="submit" disabled={confirmingReceipt}>
                    {confirmingReceipt ? "Saving..." : "Confirm"}
                  </button>
                  <button
                    className="btn"
                    type="button"
                    onClick={() => {
                      setReceiptTarget(null);
                      setReceiptForm(EMPTY_RECEIPT_FORM);
                    }}
                  >
                    Cancel
                  </button>
                </div>
              </form>
            </div>
          ) : null}
        </article>
      </section>
    </div>
  );
}
