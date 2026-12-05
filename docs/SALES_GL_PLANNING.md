# Limited service-invoice ledger integration

The integration is off by default. It requires migration 074, the API process
setting `TENALI_SALES_GL_ENABLED=true`, and an active `sales_gl_policies` row
for the tenant. A database administrator must insert that row only after a
tenant owner or administrator reviews the service-only and zero-tax policy and
the tenant's active asset receivable and income accounts. Runtime users can read
but cannot write the policy. Active policies are immutable; there is no UI or
historical import. Activation applies to future invoice inserts, not prior invoices.
If the process setting is enabled before migration 074 is installed, invoice
posting fails visibly. Supplying the service attestation without an active tenant
policy also fails; omitting it preserves legacy invoice behavior while disabled.
The administrator may insert the reviewed row in a controlled transaction:

```sql
insert into sales_gl_policies
    (company_id, receivable_account_id, revenue_account_id, reviewed_by,
     service_only, zero_tax_only, active)
values (:company_id, :receivable_id, :revenue_id, :reviewer_id, true, true, true);
```

The reviewer must be an active owner or administrator of that company. The
database validates account ownership and types. Runtime cannot write the table
directly; the experimental function below is not a self-service approval interface.
Activation advances the tenant company row version so an invoice using an older
repeatable-read snapshot cannot silently miss the policy; it must retry.

Revision 090 adds a separate proof-authorized database activation function for
explicitly allowlisted disposable test tenants. It is not connected to the UI
or a general deployment workflow. The experimental general-ledger API offers
a separately flagged test-only endpoint; it cannot activate tenants with existing
invoice or invoice-retry history or posted activity on the selected ledgers. Existing policies
remain irreversible and still reject unsupported sales. Do not use this test
path to activate accounting for normal business use.

`sales_gst_plan.plan_service_invoice` is an unwired calculation for a
GST-registered tenant's unpaid non-stock service invoice. It returns an
immutable candidate-specific type rather than the `VoucherCreate` accepted by
the general-ledger posting service, and it has no conversion or posting path.
This is only an accidental-wiring safeguard, not a security boundary or
authorization. It uses the
document's explicit CGST, SGST and IGST line amounts and requires distinct
tenant-owned receivable, revenue and relevant output-tax accounts. It does not
authorize or post anything, verify database evidence, or provide GST returns.
Unregistered businesses use the existing zero-tax calculation instead. Three
synthetic tenant tests compared the calculations with actual invoice documents;
GST operational posting remains unsupported.
Company setup has an explicit GST registration setting; an update that omits it
preserves the current value. An unregistered seller's invoices do not charge
GST, while a registered seller's line rates come from the HSN/SAC master,
including zero where appropriate. A zero rate is not a general opt-out from
tax obligations and should be confirmed by a qualified tax adviser.

Only itemized, unpaid invoices explicitly submitted with
`sales_gl_service_attestation=true` and an idempotency key are supported. Every
line must be a non-stock service, have no product or variant, and have zero GST.
The invoice creates one source-linked receivable/revenue voucher in the caller's
transaction. Cancellation reverses that voucher in the cancellation transaction,
even if the process setting is later disabled. A linked invoice cannot be deleted
or altered, and unsupported receipts, stock movements and receivable changes are
rejected by database triggers. An active policy cannot be switched
off; if the process flag is disabled, new invoices fail closed rather than silently
skip postings.
Invoice creation copies its input before resolving product and HSN data, so
reusing the same request object replays the original invoice; changing its
contents with the same submission key remains a conflict.
The service-invoice voucher planner checks the exact sum of line amounts using
local decimal precision, independently of a lower caller precision.

Migration 083 adds an experimental collection path **only for isolated test
tenants**. It requires the general-ledger, cash-ledger and sales-ledger settings,
`TENALI_SALES_COLLECTION_GL_ENABLED=true`, the tenant ID in
`TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS`, and a DBA-controlled row in
`sales_collection_gl_test_allowlist`. It posts a cash/bank debit and receivable
credit, links the payment and voucher atomically, and supports exact reversal.
Reverse all linked collections before cancelling the invoice; automatic refunds
for this path are not supported. The cancellation date cannot precede a
collection reversal. If the general-ledger or cash-ledger flag is off, a
linked collection reversal returns HTTP 503 before staging any reversal.
This work is not ready for production deployment or normal business use.

On the separate configured test project at revision 090, a rollback-only
exercise created three synthetic tenants, including GST-registered and
unregistered businesses. For each, it posted a zero-tax service invoice and
collection, reversed the collection, cancelled the invoice and checked the
balanced ledger and tenant isolation. A taxed service invoice was rejected by
the zero-tax fence. Deferred checks were forced before rollback, and tenant
absence was verified afterward. This used a privileged login with `SET ROLE`
and privileged temporary policy setup; it did not test restricted-login
authentication, policy approval, GST posting or the browser.
Separately, with sales ledger integration disabled, rollback-only invoices and
sales-register exports for three synthetic tenants on that test project matched
intra-state CGST/SGST, inter-state IGST and unregistered zero-tax amounts.
Those are operational invoice calculations, not GST ledger postings or returns.
The sales-register export rejects an invoice with partial, invalid or
non-reconciling saved GST line components instead of exporting misleading
component totals. Older snapshots with no component fields still use the
legacy header-based split, which is an estimate and can differ from a sum of
per-line rounded components; review those invoices before relying on the export.
An isolated PostgreSQL test checked the export for three synthetic registered
and unregistered tenants and verified that mismatched saved components are
rejected. The same checks passed on the revision-090 test project in a
rollback-only transaction using a privileged login with `SET ROLE`; tenant
absence was verified afterward. These checks did not test restricted-login
authentication or post GST to the ledger.

Application collection payments, including legacy unlinked collections, and
receivable status changes take the tenant period lock before invoice/receivable
locks and require READ COMMITTED isolation. This serializes these application
paths with period close; AI execution takes the same lock before its references.
Application invoice creation also takes that lock before writing or locking
business records, as do online dispatch and pickup before locking an order.
Shipping SAC creation stays in the invoice transaction instead of committing it.
Legacy COD settlements likewise acquire the lock before locking orders and
receivables; this does not add COD support to the service-sales GL experiment.

On a disposable PostgreSQL cluster at migration 085, synthetic COD dispatch
and pay-at-pickup tests exercise stock quantities, receipts, cancellation and
pending refunds. With an active service-sales policy, both goods paths go to
fulfilment review without posting. If the sales process flag is disabled while
the policy remains active, application invoice posting checks the active policy
first and returns HTTP 503 without changing the order; the database fence still
rejects direct unlinked inserts. A prior unattested submission replay remains
available.
Enabling flags without a tenant sales policy does not link these goods invoices
to the ledger. These tests do not establish stock or GST valuation.

For an existing unlinked invoice, application cancellation rejects recognized
goods (product/variant lines or invoice stock movements) and nonzero header GST
while the sales policy is active, even if the process flag is off. This does
not backfill the original invoice or provide a return/credit-note workflow.
Migration 086 additionally fences these runtime-role SQL cancellations and
prevents removing recognized classification or invoice stock attribution to
evade that fence. It takes the tenant period lock and company share lock before
document row locks. Privileged writers bypass this new fence, and evidence
already missing before activation cannot be reconstructed. Direct SQL callers
must acquire the tenant period lock before taking their own row locks.
The fence also recognizes line CGST, SGST, IGST, GST amount and GST rate,
including invalid nonnumeric values. Targeted document/stock updates take
these locks even when no policy is active. Sales-policy changes acquire the
period lock before the company lock.
The application precheck also recognizes line-only tax and returns HTTP 422
before staging writes. At revision 086 it uses the database's tax-line
classifier; before 086 a conservative fallback treats malformed or unusually
large numeric text as taxable. The database fence remains in place.
Refund settlement is also unsupported if either the original payment or its
reversal is ledger-linked: the application returns HTTP 422 before modifying
the settlement. The database still rejects in-place changes to linked
transactions. Tests use a synthetic pending settlement; they do not establish a
supported way to create or settle one.
Legacy refund settlement also checks that the original payment and reversal
belong to the tenant, match the refund amount and direction, and link to each
other before changing the reversal. It also checks the cancelled document and
party against the original payment source; payment-record sources must match
the reversal, amount and account. Inconsistent or missing evidence requires
reconciliation. These application checks do not replace database-enforced
document and settlement links. Isolated PostgreSQL tests at revision 090 cover
legacy customer and vendor cancellation/settlement and mismatched source
documents or parties; they do not enable linked-refund posting.

### Customer refund settlement blockers

`sales_refund_plan` is an unwired calculation experiment. Given explicitly supplied
tenant-owned receivable, refund-liability and cash ledger accounts, it calculates
the proposed reclassification of collected money after reversing the sale
(debit receivable, credit refund liability) and later payouts (debit refund
liability, credit cash). It limits partial payouts to the supplied outstanding
amount. It neither proves that the sale was reversed nor verifies any balances,
payments, source links, account mappings or dates against database records.
It does not post, change the existing refund workflow, or establish tax treatment.
The proposed accounting requires qualified review before any use.

The legacy pending-refund workflow treats a payment reversal as a provisional
cash movement, then changes its account, date and details when money actually
moves. A linked collection reversal is instead already an immutable cash
transaction and an exactly inverted, posted voucher. The ledger also rejects
reversing a reversal. Changing the legacy row or simply posting a second payout
would therefore either violate the existing fence or double-count cash.

Paid linked-invoice cancellation currently requires collections to be reversed
first and does not create pending refunds. The collection database checks also
require a reversal to use the original cash account and to predate or coincide
with cancellation. Separating cancellation from a later payout needs an
explicitly reviewed accounting and operational model, including how the unpaid
refund is represented and how corrections are reversed; a synthetic pending
row is not that model.

The legacy `refund_settlements` table has tenant RLS but its transaction and
account references are not tenant-composite foreign keys, and it has no
commit-time check tying its document, amount, settlement state and voucher
exactly together. A safe experimental path needs new tenant-scoped immutable
links and deferred checks for the entire lifecycle, retry and period-close
serialization, without weakening collection, cash or voucher fences. Until
those prerequisites are designed and tested together, linked refund
settlements remain rejected and no opt-in posting path is available.

There is no tax, inventory, COGS, opening-balance, vendor-payment, refund, return,
bad-debt or historic posting support in the sales integration. A separate restricted
service-purchase payment experiment is described in
[purchase service GL](PURCHASE_GL_SERVICE.md). Prepaid orders are rejected; all other
sales types are rejected while a tenant policy is active. The inventory
foundation does not yet value operational stock. Default HTTP reports exclude these
non-manual vouchers and show their excluded count. An explicitly enabled,
administrator-only all-posted reconciliation view includes posted vouchers but
is still incomplete; see [ledger interface](GENERAL_LEDGER_HTTP_INTERFACE.md).
Neither view should be treated as complete financial statements.
