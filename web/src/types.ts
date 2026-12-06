export type FeatureStatus = {
  platform_allowed: boolean;
  tenant_enabled: boolean;
  effective_enabled: boolean;
  reason: string | null;
  version: number;
  /** Books only: the workspace has opened or started its books, so the platform cannot switch them off. */
  in_use?: boolean;
};
export type CompanyFeatures = {
  ai: FeatureStatus;
  storefront: FeatureStatus;
  books?: FeatureStatus;
  ai_settings_version: number;
  support_url: string;
  document_inputs_enabled?: boolean;
  voice_inputs_enabled?: boolean;
};

export type Company = {
  id: string;
  company_name: string;
  nickname?: string;
  tenant_slug?: string;
  logo_url?: string;
  site_theme?: SiteTheme;
  storefront_template?: StorefrontTemplate;
  storefront_content?: StorefrontContent;
  storefront_enabled?: boolean;
  workflow_guidance_enabled?: boolean;
  features?: CompanyFeatures;
  gst_number?: string;
  gst_registered?: boolean;
  whatsapp_number?: string | null;
  udyam_number?: string;
  phone?: string;
  email?: string;
  address?: string;
  website?: string;
  social_links?: Record<string, string>;
  is_active: boolean;
};

export type StorefrontDisplay = {
  show_bulk_pricing: boolean;
  whatsapp_enquiry_enabled: boolean;
  corner_style: "rounded" | "square";
  logo_shape?: "original" | "square" | "circle";
};

export type StorefrontMenuItem = {
  key: string;
  label: string;
  href: string;
  is_enabled: boolean;
};

export type StorefrontContent = {
  images?: Record<string, string | null>;
  header_menu?: StorefrontMenuItem[] | null;
  links?: Record<string, { label?: string; href?: string }>;
  display?: StorefrontDisplay;
  navigation: Record<string, string>;
  home: Record<string, string>;
  catalog: Record<string, string>;
  product: Record<string, string>;
  footer: Record<string, string | null>;
};

export type InvoiceSettings = {
  title: string;
  thank_you_note: string;
  signatory_label: string;
  signatory_name: string;
  signatory_designation: string;
  signature_image: string | null;
  footer_text: string;
  primary_color: string;
  accent_color: string;
  footer_text_color: string;
  bill_to_label: string;
  ship_to_label: string;
  amount_in_words_label: string;
  logo_width_mm: number;
  signature_width_mm: number;
};

export type SiteTheme = {
  primary_color: string;
  accent_color: string;
  background_color: string;
  surface_color: string;
  text_color: string;
  muted_text_color: string;
  border_color: string;
};

export type StorefrontTemplate = "current" | "marketplace" | "category_first" | "boutique" | "heritage" | "supermarket" | "jewellery";
export type CompanySetup = Company & { tenant_slug: string; storefront_content: StorefrontContent; invoice_settings: InvoiceSettings; site_theme: SiteTheme; storefront_template: StorefrontTemplate };
export type CompanyUpdateInput = Omit<CompanySetup, "id" | "is_active" | "features">;

export type AttachmentEntity = "purchase" | "business_payment";
export type OperationsDashboard = {
  month: string;
  from_date: string;
  to_date: string;
  store_id: string | null;
  inventory: { total_products: number; active_products: number; categories: number; quantity_in_hand: number; low_stock_items: number } | null;
  orders: {
    to_confirm: number; to_ship: number; to_deliver: number; to_collect: number; needs_review: number; to_invoice: number;
    channels: { channel: string; total: number; awaiting_payment: number; confirmed: number; to_ship: number; dispatched: number; completed: number; closed: number; needs_review: number; ready_for_pickup: number }[];
  } | null;
  purchases: { bills: number; total: number; pending_receipts: number; quantity_to_receive: number } | null;
  sales: { invoices: number; total: number; gross_total?: number; returns?: number; returns_total?: number; top_items: { product_id: string; name: string; image_url: string | null; uom: string; quantity: number }[] } | null;
  outflow: { entries: number; total: number } | null;
  cash_flow: { inflow: number; outflow: number; net: number } | null;
  receivables: { open: number; outstanding?: number; bad_debt: number; reminders_due: number } | null;
  borrowing_outstanding: number | null;
  lending_outstanding?: number | null;
  refunds_pending?: RefundSummary | null;
};
export type RefundSummary = { customer_count: number; customer_amount: number; vendor_count: number; vendor_amount: number };
export type RefundAsOfSummary = RefundSummary & { as_of: string; excluded_invalid_count: number; limitation: string };
export type RefundSettlement = {
  id: string; direction: "PAY_CUSTOMER" | "RECEIVE_VENDOR"; document_type: "invoice" | "purchase"; document_id: string;
  document_number: string | null; amount: number; status: "PENDING" | "SETTLED"; reason: string | null;
  party_id: string | null; party_name: string | null; paid_on: string; original_payment_mode: string | null;
  original_account_id: string | null; original_account_name: string | null;
  account_id: string | null; account_name: string | null; reversal_date: string; reversal_payment_mode: string | null;
  settled_on: string | null; payment_mode: string | null; reference: string | null; notes: string | null; settled_at: string | null; created_at: string;
};
export type RefundSettleInput = { account_id: string; settled_on?: string; payment_mode?: string; reference?: string; notes?: string };
export type CancellationResult = { id: string; status: "CANCELLED"; refunds?: { id: string; amount: number }[] };
export type AttachmentInput = {
  file_name: string;
  mime_type: "application/pdf" | "image/jpeg" | "image/png" | "image/webp";
  data_base64: string;
};
export type Attachment = {
  id: string;
  file_name: string;
  mime_type: string;
  file_size: number;
  created_at: string;
  download_url?: string | null;
};

export type HsnMaster = {
  id: string;
  company_id: string;
  code: string;
  description: string;
  gst_rate: number;
  is_active: boolean;
  created_at: string;
  updated_at: string;
};
export type HsnMasterInput = Pick<HsnMaster, "code" | "description" | "gst_rate" | "is_active">;
export type HsnMasterUpdateInput = Omit<HsnMasterInput, "code">;

export type InventoryItemInput = {
  item_name?: string | null; description?: string | null; size?: string | null; colour?: string | null;
  weight?: number | null; height?: number | null; width?: number | null; length?: number | null;
  attributes: Record<string, string>; sku?: string | null;
  pricing_mode: "price" | "discount" | "inherit"; selling_price: number | null; discount_percent: number;
  preferred_vendor_id: string | null; reorder_level: number; reorder_target: number;
  reorder_enabled: boolean; reorder_reminder_date: string | null; is_active: boolean;
};
export type InventoryProductInput = InventoryItemInput & {
  name: string; brand_id: string | null; category_id: string | null; hsn_code: string | null;
  category_ids?: string[];
  tags: string[];
  minimum_order_quantity: number;
  image_url: string | null; image_urls: string[]; image_background?: string | null; catalog_visible: boolean;
  best_seller: boolean; sru_special: boolean; home_order: number;
  inventory_purpose?: "for_sale" | "own_use";
};
export type PurchaseRequestStatus = "requested" | "approved" | "rejected" | "purchased" | "cancelled";
export type PurchaseRequestItem = { description: string; quantity: number; estimated_rate: number };
export type PurchaseRequestInput = {
  store_id: string; title: string; items: PurchaseRequestItem[]; estimated_amount?: number | null;
  needed_by?: string | null; notes?: string | null;
};
export type PurchaseRequest = {
  id: string; store_id: string; store_name: string; title: string; items: PurchaseRequestItem[];
  estimated_amount: number; needed_by: string | null; notes: string | null; status: PurchaseRequestStatus;
  decided_at: string | null; decision_note: string | null; purchase_id: string | null;
  purchase_voucher: string | null; purchase_bill: string | null; purchase_total: number | null; created_at: string;
};
export type InventoryOfferInput = {
  vendor_id: string; variant_id: string | null; mrp: number | null; buying_price: number | null;
  available_quantity: number; availability: "AVAILABLE" | "OUT_OF_STOCK" | "ON_ORDER" | "UNKNOWN";
  lead_time_days: number; sku: string | null; vendor_reference: string | null; vendor_product_url: string | null; is_active: boolean;
};
export type InventoryOffer = InventoryOfferInput & {
  id: string; product_id: string; vendor_name: string; vendor_active: boolean;
  contact_person?: string; phone?: string; email?: string; address?: string;
};
export type InventoryItem = InventoryItemInput & {
  id: string; effective_mrp: number | null; effective_buying_price: number | null;
  catalog_price: number | null; effective_discount: number | null; preferred_vendor_name: string | null;
  stock_qty: number; vendor_count: number; offers: InventoryOffer[]; pricing_error: string | null;
  store_stocks: Array<{ store_id: string; store_code: string; store_name: string; quantity: number }>;
  vendor_available_quantity: number | null; vendor_availability: string; vendor_lead_time_days: number | null;
};
export type InventoryVariant = InventoryItem & { product_id: string; variant_name: string; image_url: string | null; image_original_url: string | null };
export type InventoryProduct = InventoryItem & Omit<InventoryProductInput, "image_urls"> & {
  image_urls: string; image_originals?: Record<string, string>; portal_product_id: string; brand_name?: string; category_name?: string;
  base_stock_qty: number; variants: InventoryVariant[]; is_draft?: boolean;
};
export type InventoryLookups = {
  brands: Array<{ id: string; name: string; code: string }>;
  categories: Array<{ id: string; name: string; code: string }>;
  tags: string[];
  vendors: Array<{ id: string; legal_name: string; contact_person?: string; phone?: string; email?: string; address?: string }>;
};
export type InventoryAlert = {
  product_id: string; variant_id: string | null; product_name: string; variant_name?: string;
  stock_qty: number; reorder_level: number; reorder_quantity: number;
  reminder_date: string | null; reminder_due: boolean; low_stock: boolean;
};
export type InventoryMovement = { id: string; store_id?: string | null; variant_id: string | null; movement_type: string; quantity: number; notes: string; created_at: string; reference_type?: string | null; reference_id?: string | null };
export type InventoryReconciliation = {
  store_id: string; store_code: string;
  product_id: string; product_name: string; variant_id: string | null; variant_name: string | null;
  balance_quantity: number; movement_quantity: number; difference: number;
  movement_count: number; missing_document_references: number;
};
export type Store = {
  id: string; company_id: string; code: string; invoice_code: string; name: string; kind: 'offline' | 'warehouse' | 'online'; holds_stock: boolean;
  fulfilment_store_id: string | null; allows_pickup: boolean; address: string | null; state_code: string | null; pincode: string | null;
  latitude: number | null; longitude: number | null; gst_number: string | null; whatsapp_number: string | null;
  settlement_account_id: string | null; is_default: boolean; is_active: boolean;
};
export type StoreInput = Omit<Store, 'id' | 'company_id' | 'invoice_code' | 'holds_stock' | 'is_default'>;
export type StockTransfer = {
  id: string; from_store_id: string; to_store_id: string; from_store_code: string; to_store_code: string; transfer_date: string;
  reference: string | null; notes: string; lines: Array<{ product_id: string; variant_id: string | null; quantity: number }>;
  reversal_of_transfer_id: string | null; reversed_by_transfer_id: string | null; created_at: string;
};
export type StockTransferInput = {
  idempotency_key?: string; from_store_id: string; to_store_id: string; transfer_date?: string; reference?: string | null; notes: string;
  lines: Array<{ product_id: string; variant_id: string | null; quantity: number }>;
};
export type DeletionKind = "purchase" | "purchase_payment" | "receivable_payment" | "account_transaction" | "stock_adjustment"
  | "stock_transfer" | "borrowing" | "cod_settlement" | "invoice" | "shop_order" | "all";
export type DeletionPreview = {
  kind: DeletionKind; id: string | null; label: string; confirm_text: string; cascade: boolean; token: string; can_delete: boolean;
  deletes: Array<{ table: string; title: string; count: number; items: Array<{ id: string; label: string; critical: string | null }> }>;
  critical: Array<{ table: string; title: string; id: string; label: string; reason: string }>;
  stock_changes: Array<{ store_code: string; product_name: string; current: number; change: number; after: number }>;
  account_changes: Array<{ account_id: string; account_name: string; change: number }>;
  blockers: string[]; warnings: string[];
};
export type DeletionRequest = { kind: DeletionKind; id: string | null; cascade: boolean; token: string; confirm_text: string; reason: string };
export type DeletionResult = { deletion_id: string; label: string; deleted: Record<string, number> };
export type DeletionHistoryItem = {
  id: string; kind: DeletionKind; label: string; reason: string; deleted_at: string; deleted_by: string | null;
  deletes: DeletionPreview["deletes"] | null;
};
export type InventoryMissingSource = {
  store_id: string; store_code: string;
  id: string; product_id: string; product_name: string; variant_id: string | null; variant_name: string | null;
  movement_type: string; quantity: number; reference_type: string; reference_id: string | null; notes: string | null; created_at: string;
};

export type Brand = {
  id: string;
  code: string;
  name: string;
  description?: string;
  image_url?: string | null;
};

export type CatalogCategory = {
  id: string;
  category_slug: string;
  name: string;
  category_title: string;
  category_description: string;
  image_url: string;
  home_order: number;
};

export type CatalogProduct = {
  image_background?: string | null;
  id: string;
  minimum_order_quantity: number;
  portal_product_id: string;
  name: string;
  description: string;
  image_url: string;
  image_urls: string;
  mrp_display: string;
  selling_price_display: string;
  best_seller: boolean;
  sru_special: boolean;
  tags?: string[];
  home_order: number;
  is_active: boolean;
  brand_code: string;
  brand_name: string;
  category_slug: string;
  category_title: string;
  category_description: string;
  stock_qty: number;
  gallery?: string[];
  item_name?: string; size?: string; colour?: string;
  weight?: number; height?: number; width?: number; length?: number;
  attributes?: Record<string, string>; discount_percent?: number | null;
  variants?: Array<{ id: string; variant_name: string; image_url?: string | null; sku?: string; size?: string; colour?: string;
    item_name?: string; description?: string; weight?: number; height?: number; width?: number; length?: number;
    attributes?: Record<string, string>; mrp_display?: string; selling_price_display?: string; discount_percent?: number | null; stock_qty: number }>;
};

export type CatalogHomeResponse = {
  catalog_products: CatalogProduct[];
  company: Company;
  brands: Brand[];
  categories: CatalogCategory[];
  best_sellers: CatalogProduct[];
  sru_specials: CatalogProduct[];
  sections: StorefrontSection[];
  classic_sections_configured?: boolean;
};

export type CatalogStorefrontPreviewResponse = CatalogHomeResponse & {
  catalog_products: CatalogProduct[];
};

export type StorefrontSection = {
  id?: string;
  section_key: string;
  section_type: "hero" | "products" | "categories" | "brands";
  title: string;
  eyebrow: string;
  description: string;
  image_url?: string | null;
  sort_order: number;
  is_enabled: boolean;
  configuration: Record<string, string | number | boolean | null>;
  product_ids?: string[];
  category_ids?: string[];
  brand_ids?: string[];
  products?: CatalogProduct[];
  categories?: CatalogCategory[];
  brands?: Brand[];
};

export type StorefrontSectionsUpdate = { sections: StorefrontSection[] };
export type ProductTag = { id?: string; code: string; name: string; product_ids: string[] };

export type CatalogProductResponse = {
  product: CatalogProduct;
  company?: Company;
};

export interface CatalogListResponse {
  company: Company;
  brands: Brand[];
  categories: CatalogCategory[];
  products: CatalogProduct[];
  selected_brand: Brand | null;
  selected_category: CatalogCategory | null;
  selected_label?: { code: string; name: string } | null;
}

export type PartyType =
  | "customer"
  | "vendor"
  | "customer_vendor"
  | "friend"
  | "employee"
  | "other";

export type Party = {
  id: string;
  company_id: string;
  party_type: PartyType;
  nickname?: string;
  legal_name: string;
  contact_person?: string;
  phone?: string;
  email?: string;
  address?: string;
  gst_number?: string;
  is_active: boolean;
};

export type PartyListResponse = {
  items: Party[];
};

export type PartyCreateInput = {
  party_type: PartyType;
  legal_name: string;
  nickname?: string;
  contact_person?: string;
  phone?: string;
  email?: string;
  address?: string;
  gst_number?: string;
};

export type PartyUpdateInput = Partial<PartyCreateInput> & {
  is_active?: boolean;
};

export type PaymentChannel = "cash" | "upi" | "card" | "bank" | "other";

export type Account = {
  id: string;
  company_id: string;
  nickname: string;
  account_type: string;
  payment_channel?: PaymentChannel | null;
  store_id?: string | null;
  store_name?: string | null;
  ledger_account_id?: string | null;
  ledger_name?: string | null;
  ledger_group?: string | null;
  /** UPI accounts: the bank account the UPI QR pays straight into. */
  deposits_into_account_id?: string | null;
  party_id?: string;
  holder_name?: string;
  phone?: string;
  email?: string;
  opening_balance: number;
  is_company_account: boolean;
  is_active: boolean;
};

export type AccountListResponse = {
  items: Account[];
};

export type CardSettlementPendingItem = {
  id: string;
  nickname: string;
  store_id?: string | null;
  store_name?: string | null;
  payment_channel: PaymentChannel;
  to_receive: number | string;
  last_settled_on?: string | null;
};

export type CardSettlementPending = { items: CardSettlementPendingItem[]; total_to_receive: number | string };

export type CardSettlementInput = {
  card_account_id: string;
  bank_account_id?: string | null;
  amount_received: number;
  fee: number;
  settlement_date?: string;
  reference?: string | null;
};

export type CardSettlementResult = {
  transfer_transaction_id?: string | null;
  fee_transaction_id?: string | null;
  still_to_receive: number | string;
};

export type AccountCreateInput = {
  nickname: string;
  account_type: string;
  payment_channel?: PaymentChannel;
  store_id?: string | null;
  party_id?: string;
  holder_name?: string;
  phone?: string;
  email?: string;
  opening_balance?: number;
  is_company_account?: boolean;
};

export type AccountUpdateInput = Partial<AccountCreateInput> & {
  is_active?: boolean;
  deposits_into_account_id?: string | null;
};

export type AccountTransaction = {
  id: string;
  company_id: string;
  from_account_id?: string;
  from_account_name?: string;
  to_account_id?: string;
  to_account_name?: string;
  direction?: "INFLOW" | "OUTFLOW" | "TRANSFER";
  amount: number;
  payment_mode?: string;
  reference?: string;
  category?: string;
  description?: string;
  transaction_date: string;
  source_type?: string;
  source_id?: string;
  reversal_of_transaction_id?: string;
  is_reversed?: boolean;
  is_pending_refund?: boolean;
  created_at: string;
};

export type AccountTransactionListResponse = {
  items: AccountTransaction[];
  next_cursor?: string | null;
};

export type SpendingSummary = {
  items: Array<{ kind: "expenses" | "supplier_payments" | "card_fees" | "interest_paid" | "interest_received";
    label: string; entries: number; total: number }>;
  total_spent: number;
  from_date: string;
  to_date: string;
};

export type SimpleReturnableSale = {
  id: string; invoice_number: string; invoice_date: string; customer_name: string; store_name: string | null;
  total: string; fully_collected: boolean;
  lines: Array<{ line: number; name: string; quantity: string; returned: string; returnable: string; total: string }>;
};

export type SimpleSaleReturn = {
  id: string; return_date: string; invoice_id: string; invoice_number: string; customer_name: string; total: string;
  refund_account_name: string | null; reason: string;
};

export type AccountTallyRow = {
  account_id: string;
  account_name: string;
  account_type: string;
  is_company_account: boolean;
  opening_balance: number;
  total_inflow: number;
  total_outflow: number;
  current_balance: number;
  transaction_count: number;
  last_transaction_date?: string;
};

export type AccountTallyResponse = {
  as_of: string;
  total_opening_balance: number;
  total_inflow: number;
  total_outflow: number;
  total_current_balance: number;
  items: AccountTallyRow[];
};

export type AuditJournalEntry = {
  transaction_id: string;
  transaction_date: string;
  period_key: string;
  direction: "INFLOW" | "OUTFLOW" | "TRANSFER";
  amount: number;
  from_account_id?: string;
  from_account_name?: string;
  to_account_id?: string;
  to_account_name?: string;
  payment_mode?: string;
  reference?: string;
  category?: string;
  description?: string;
  source_type?: string;
  source_id?: string;
  reversal_of_transaction_id?: string;
  is_reversed?: boolean;
  is_pending_refund?: boolean;
  created_at: string;
};

export type AuditJournalBucket = {
  period_key: string;
  entry_count: number;
  total_inflow: number;
  total_outflow: number;
  total_transfer: number;
  net_flow: number;
};

export type AuditJournalPeriod =
  "daily" | "weekly" | "monthly" | "quarterly" | "half_yearly" | "yearly" | "financial_yearly";

export type AuditJournalResponse = {
  period: AuditJournalPeriod;
  from_date: string;
  to_date: string;
  items: AuditJournalEntry[];
  buckets: AuditJournalBucket[];
  next_cursor?: string | null;
};

export type AccountTransactionCreateInput = {
  from_account_id?: string;
  to_account_id?: string;
  amount: number;
  payment_mode?: string;
  reference?: string;
  category?: string;
  description?: string;
  transaction_date?: string;
  counterpart_ledger_account_id?: string;
};

export type TransactionReverseCreateInput = {
  transaction_date?: string;
  reference?: string;
  notes?: string;
};

export type TransactionReverseResponse = {
  original_transaction: AccountTransaction;
  reversal_transaction: AccountTransaction;
};

export type PeriodLock = {
  id: string;
  company_id: string;
  period_start: string;
  period_end: string;
  reason?: string;
  closed_by?: string;
  is_active: boolean;
  created_at: string;
  reopened_at?: string;
  reopened_by?: string;
  reopen_reason?: string;
};

export type PeriodLockListResponse = {
  items: PeriodLock[];
};

export type PeriodLockCreateInput = {
  period_start: string;
  period_end: string;
  reason?: string;
  closed_by?: string;
};

export type PeriodLockReopenInput = {
  reopened_by?: string;
  reopen_reason?: string;
};

export type BorrowingDirection = "borrow" | "repay" | "lend" | "collect";

export type BorrowingEntry = {
  id: string;
  company_id: string;
  party_id: string;
  party_name: string;
  direction: BorrowingDirection;
  amount: number;
  transaction_date: string;
  account_id?: string;
  reference?: string;
  notes?: string;
  is_reversed?: boolean;
  created_at: string;
};

export type BorrowingEntryCreateInput = {
  party_id: string;
  direction: BorrowingDirection;
  amount: number;
  transaction_date?: string;
  account_id?: string;
  reference?: string;
  notes?: string;
  create_account_transaction?: boolean;
};

export type BorrowingListResponse = {
  items: BorrowingEntry[];
  next_cursor?: string | null;
};

export type BorrowingSummary = {
  party_id: string;
  party_name: string;
  borrowed_amount: number;
  repaid_amount: number;
  net_outstanding: number;
  lent_amount?: number;
  collected_amount?: number;
  net_receivable?: number;
};

export type BorrowingSummaryResponse = {
  items: BorrowingSummary[];
};

export type LoanSide = "borrow" | "lend";

export type LoanTerm = {
  party_id: string;
  party_name: string;
  side: LoanSide;
  outstanding: number;
  annual_rate: number;
  monthly_instalment: number | null;
  start_date: string | null;
  notes: string | null;
  interest_this_month: number;
  suggested_principal: number | null;
  suggested_interest: number | null;
};

export type BooksNextStep = "open" | "start_from_today" | "finish" | "done";

export type BooksStatus = {
  available: boolean;
  /** False when the Tenali team has not made the books available for this workspace. */
  platform_allowed?: boolean;
  can_manage: boolean;
  books_on: boolean;
  /** "simple" = sales, stock, money and expenses only; "books" = full double-entry ledgers. */
  mode?: "simple" | "books";
  /** What the owner chose before the first entry; null until they choose. */
  mode_choice?: "simple" | "books" | null;
  /** True until an owner/admin chooses between simple accounting and the full books. */
  needs_choice?: boolean;
  loans_in_books: boolean;
  opened_from_setup: boolean;
  started_from: string | null;
  has_history: boolean;
  trading?: boolean;
  next_step: BooksNextStep;
  standard_ledgers: { id: string | null; code: string; name: string; type: string; ready: boolean }[];
  main_store: { id: string; name: string } | null;
  money_accounts: { id: string; name: string; kind: string; store_name: string | null; is_main_bank: boolean;
    ledger_name: string | null; linked: boolean; balance: number }[];
  loan_accounts: { party_id: string; party_name: string; side: "asset" | "liability"; ledger_code: string; ledger_name: string;
    annual_rate: number | null; monthly_instalment: number | null }[];
};

export type BooksStartPreview = {
  start_date: string;
  money_accounts: { id: string; name: string; store_name: string | null; balance: number; replace: boolean }[];
  stock: { store_name: string; product_name: string; quantity: number; unit_cost: number; value: number }[];
  customer_dues: number;
  supplier_dues: number;
  loans: { party_id: string; party_name: string; side: LoanSide; outstanding: number }[];
  what_we_own: number;
  what_we_owe: number;
  owners_share: number;
  problems: string[];
  can_start: boolean;
  confirmation: string;
};

export type BusinessPaymentCreateInput = {
  idempotency_key?: string;
  attachments?: AttachmentInput[];
  from_account_id: string;
  amount: number;
  purpose: "purchase" | "billing" | "expense";
  related_party_id?: string;
  payment_mode?: string;
  reference?: string;
  notes?: string;
  transaction_date?: string;
  create_borrowing?: boolean;
  expense_ledger_account_id?: string;
};

export type BusinessPaymentResponse = {
  account_transaction: AccountTransaction;
  borrowing_id?: string;
};

export type Receivable = {
  id: string;
  company_id: string;
  party_id: string;
  party_name: string;
  invoice_id?: string;
  reference?: string;
  amount_due: number;
  amount_received: number;
  balance_amount: number;
  status: "UNPAID" | "PARTIAL" | "SETTLED" | "BAD_DEBT";
  due_date?: string;
  reminder_date?: string;
  bad_debt_reason?: string;
  notes?: string;
  created_at: string;
};

export type ReceivableListResponse = {
  items: Receivable[];
  next_cursor?: string | null;
};

export type ReceivableCreateInput = {
  party_id: string;
  invoice_id?: string;
  reference?: string;
  amount_due: number;
  due_date?: string;
  reminder_date?: string;
  notes?: string;
};

export type ReceivablePaymentCreateInput = {
  amount: number;
  account_id: string;
  payment_mode: string;
  idempotency_key: string;
  reference?: string;
  payment_date?: string;
  notes?: string;
};

export type ReceivablePayment = {
  id: string;
  receivable_id: string;
  company_id: string;
  account_id?: string;
  amount: number;
  payment_mode: string;
  reference?: string;
  payment_date: string;
  notes?: string;
  created_at: string;
};

export type TestGstCollection = {
  id: string;
  transaction_id: string;
  account_name: string;
  amount: string;
  payment_date: string;
  payment_mode: string;
  reference: string | null;
  reversed_at: string | null;
  reversal_date: string | null;
};

export type TestGstCollectionList = {
  items: TestGstCollection[];
  next_cursor: string | null;
};

export type ReceivableStatusUpdateInput = {
  status: "UNPAID" | "PARTIAL" | "SETTLED" | "BAD_DEBT";
  bad_debt_reason?: string;
  reminder_date?: string;
};

export type ReceivableReminderUpdateInput = {
  next_reminder_date?: string;
  notes?: string;
  reminded_by?: string;
};

export type ReceivableReminderLog = {
  id: string;
  receivable_id: string;
  company_id: string;
  reminder_date?: string;
  next_reminder_date?: string;
  reminded_at: string;
  reminded_by?: string;
  notes?: string;
};

export type ReceivableReminderLogListResponse = {
  items: ReceivableReminderLog[];
};

export type InvoiceLineInput = {
  product_id?: string | null;
  variant_id?: string | null;
  description: string;
  hsn: string;
  quantity: number;
  rate: number;
  gst_rate: number;
  price_includes_gst?: boolean | null;
  /** Purchases only: create a draft inventory product from this line. */
  new_product?: boolean;
};

export type InvoiceDocument = {
  seller: Pick<Company, "company_name" | "address" | "gst_number" | "udyam_number" | "logo_url" | "phone" | "email" | "website"> & { invoice_settings?: Partial<InvoiceSettings> };
  bill_to: { name: string; address: string; gst_number?: string };
  ship_to: { name: string; address: string };
  place_of_supply: string;
  interstate: boolean;
  pricing?: "inclusive" | "exclusive";
  document_title?: string;
  gst_registered?: boolean;
  lines: Array<Omit<InvoiceLineInput, "quantity" | "rate" | "gst_rate"> & {
    quantity: string; rate: string; gst_rate: string;
    taxable: string; cgst: string; sgst: string; igst: string; total: string;
  }>;
  subtotal: string;
  gst_total: string;
  total: string;
};

export type Invoice = {
  id: string;
  company_id: string;
  store_id?: string | null;
  store_code?: string | null;
  invoice_number: string;
  customer_party_id: string;
  customer_name: string;
  customer_gst?: string;
  invoice_date: string;
  subtotal: number;
  gst_total: number;
  total: number;
  payment_mode?: string;
  account_id?: string;
  reference?: string;
  status: string;
  collection_status: "UNPAID" | "PARTIAL" | "SETTLED" | "BAD_DEBT";
  amount_received: number;
  due_date?: string;
  reminder_date?: string;
  bad_debt_reason?: string;
  created_at: string;
  document_data?: InvoiceDocument | null;
  cancelled_at?: string | null;
  cancellation_reason?: string | null;
  sales_gl_voucher_id?: string | null;
  test_sales_gst_voucher_id?: string | null;
};

export type InvoiceListResponse = {
  items: Invoice[];
  next_cursor?: string | null;
};

export type Quotation = {
  id: string;
  company_id: string;
  store_id: string;
  store_code: string;
  customer_party_id: string;
  quotation_number: string;
  quotation_date: string;
  reference: string | null;
  notes: string | null;
  document_data: InvoiceDocument;
  created_at: string;
};

export type QuotationCreateInput = {
  idempotency_key?: string;
  store_id?: string;
  customer_party_id: string;
  quotation_date?: string;
  reference?: string;
  notes?: string;
  lines: InvoiceLineInput[];
  billing_address?: string;
  shipping_name?: string;
  shipping_address?: string;
  place_of_supply?: string;
};

export type InvoiceReconcileResponse = {
  healed_count: number;
};

export type InvoiceReconcileRun = {
  id: string;
  company_id: string;
  healed_count: number;
  triggered_by?: string;
  created_at: string;
};

export type InvoiceReconcileRunListResponse = {
  items: InvoiceReconcileRun[];
  total: number;
  limit: number;
  offset: number;
};

export type InvoiceCreateInput = {
  idempotency_key?: string;
  store_id?: string | null;
  customer_party_id: string;
  invoice_date?: string;
  subtotal: number;
  gst_total: number;
  total?: number;
  payment_mode?: string;
  account_id?: string;
  reference?: string;
  due_date?: string;
  reminder_date?: string;
  amount_received?: number;
  notes?: string;
  auto_create_receivable?: boolean;
  lines?: InvoiceLineInput[];
  billing_address?: string;
  shipping_name?: string;
  shipping_address?: string;
  place_of_supply?: string;
};

export type PurchaseGstReview = {
  treatment: "recoverable_input_tax" | "nonrecoverable_cost";
  cgst: string;
  sgst: string;
  igst: string;
};

export type Purchase = {
  id: string;
  company_id: string;
  store_id?: string | null;
  store_code?: string | null;
  voucher_number?: string | null;
  vendor_party_id: string;
  vendor_name: string;
  bill_number?: string;
  purchase_date: string;
  subtotal: number;
  gst_total: number;
  total: number;
  amount_paid: number;
  balance_amount: number;
  payment_status: "UNPAID" | "PARTIAL" | "PAID";
  payment_mode?: string;
  account_id?: string;
  reference?: string;
  due_date?: string;
  notes?: string;
  receipt_type: "PRODUCT" | "STOCK" | "SERVICE";
  receipt_status: "PENDING" | "RECEIVED";
  received_at?: string;
  received_notes?: string;
  status: string;
  created_at: string;
  gst_review?: PurchaseGstReview | null;
  test_purchase_gst_voucher_id?: string | null;
};

export type PurchaseListResponse = {
  items: Purchase[];
  next_cursor?: string | null;
};

export type PurchaseCreateInput = {
  idempotency_key?: string;
  store_id?: string | null;
  attachments?: AttachmentInput[];
  lines?: InvoiceLineInput[];
  vendor_party_id: string;
  purchase_date?: string;
  bill_number?: string;
  subtotal: number;
  gst_total?: number;
  total?: number;
  amount_paid?: number;
  payment_mode?: string;
  account_id?: string;
  reference?: string;
  due_date?: string;
  notes?: string;
  receipt_type?: "PRODUCT" | "STOCK" | "SERVICE";
  received_now?: boolean;
  gst_review?: PurchaseGstReview;
};

export type PurchasePaymentCreateInput = {
  amount: number;
  account_id: string;
  payment_mode: string;
  idempotency_key: string;
  payment_date?: string;
  reference?: string;
  notes?: string;
};

export type PurchasePayment = {
  id: string;
  purchase_id: string;
  company_id: string;
  account_id: string;
  amount: number;
  payment_mode: string;
  idempotency_key?: string;
  reference?: string;
  payment_date: string;
  notes?: string;
  created_at: string;
  reversed_at?: string | null;
  reversal_date?: string | null;
  test_gst_transaction_id?: string | null;
  account_name?: string | null;
};

export type PurchasePaymentListResponse = {
  items: PurchasePayment[];
  next_cursor?: string | null;
};

export type PurchaseReceiptConfirmInput = {
  receipt_type?: "PRODUCT" | "STOCK" | "SERVICE";
  received_at?: string;
  received_notes?: string;
};
