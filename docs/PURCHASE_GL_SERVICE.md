# Reviewed service purchase GL subset (experimental, default off)

`075_purchase_gl_service` follows `074_sales_gl_service`. It adds immutable
tenant-approved payable/expense mappings, review metadata, document-to-voucher
links and fail-closed database guards. It creates no opening balances and
backfills no purchases. Migrations have been applied to disposable test
clusters and the separate Supabase test project, not the primary database.

Application cancellation also rejects an existing unlinked purchase with a
non-service receipt type, product/variant line, or nonzero header GST when its purchase policy is
active, including when the process flag is off. This does not backfill legacy
accounting or implement a goods return. Migration 086 also fences runtime-role
SQL cancellations and removal of recognized goods/tax classification; it takes
the tenant period and company locks before document row locks. It cannot
reconstruct evidence already missing before activation and does not fence
privileged writers. Direct SQL callers must take the tenant period lock before
their own row locks. The fence recognizes header and line GST values, including
invalid nonnumeric values. Targeted document updates acquire these locks even
when no policy is active.
The application precheck also recognizes line-only tax and returns HTTP 422
before staging writes. At revision 086 it uses the database's tax-line
classifier; before 086 a conservative fallback treats malformed or unusually
large numeric text as taxable. The database fence remains in place.
The existing refund-settlement path returns HTTP 422 before editing a
ledger-linked reversal; the database still rejects direct in-place updates.

## Explicit opt-in

Revision `090_purchase_duplicate_guard` prevents a new purchase in the same
company when the vendor contact ID, purchase date, supplier invoice/reference
number and calculated total all match an existing purchase.
Contacts displays that existing UUID as the vendor code; it is not a custom
supplier code. Enter either supplier invoice number or supplier reference in
the bill-number field; it is separate from the payment reference, which can
change with payments. Comparisons ignore case and surrounding spaces.
Cancelled purchases are included, and new purchases require a nonblank number.
Historical duplicates and missing numbers remain unchanged, but matching new
entries are rejected. The database guard covers inserts and identity-changing
updates, including direct SQL, and serializes concurrent writers under READ
COMMITTED. Other isolation levels are rejected for these writes. Privileged
database owners can bypass database safeguards. The normal purchase and AI
purchase paths apply the same rule whether or not the database guard is
installed, so purchases keep working on a database that has not been migrated;
there the rule covers API and AI entries but not direct SQL writes. Renaming a
vendor does not change its ID or the check.

The duplicate migration is a prerequisite of revision 091. It is installed on
the separate Supabase test project and not on the primary database.
Duplicate detection is distinct from revision 091's experimental protection
for saved purchase retry responses. It neither validates nor replaces that
revision's ledger-link and retry-response integrity safeguards.

The backend environment variable `TENALI_PURCHASE_GL_ENABLED` must equal `true`.
This is separate from GST review, sales, cash and valuation flags. No browser
switch or automatic AI opt-in is added. When no policy is active (or migration
075 is absent), ordinary omitted-input requests remain legacy requests. Once a
tenant approves an active policy, **every new purchase** must be explicitly
reviewed, supported and linked; ordinary purchases are rejected. Turning the
global flag off then disables new purchase creation for that tenant, rather
than allowing unposted purchases. Existing legacy records are not backfilled.

A separately authorized deployment administrator must provision
`purchase_gl_policies`: the tenant's explicit active liability **payable**
account, active **expense** account, and the actual reviewing tenant owner/admin
user. The database verifies account ownership/types and active owner/admin
membership on activation. Runtime can read but cannot approve/change policies.
Active policies cannot be edited, deleted or disabled. Mapping changes and
cutover from existing accounting require a future reviewed workflow.
Activation serializes with purchase insertion using the company row and shared
period lock; the company row version advances so stale repeatable-read
transactions cannot miss cutover.
From migration 081, activation requires READ COMMITTED and the purchase expense
ledger must not be reserved by an approved reviewed-expense category.

Revision 090 adds a proof-authorized database activation function only for
explicitly allowlisted disposable test tenants with no purchase or purchase-retry
history or posted activity on the selected ledgers. It is not connected to the UI or a
general deployment workflow; the experimental general-ledger API exposes a
separately flagged test-only endpoint. The policy remains irreversible and rejects
unsupported purchases; do not activate it for normal business use.

Revision 091 adds immutable tenant-scoped links between service purchases and
their original submission key, hash, request and response. The link stores the
exact request text. The database recomputes its SHA-256 and requires it to equal
the saved hash, and requires the request's submission key, vendor, store, dates,
supplier number, reference, notes, receipt type, attestation and line
descriptions, quantities and rates to match the purchase actually recorded. It
also checks the initial response against the purchase and voucher, requires a
link at commit, and prevents linked retry records from being changed or deleted.
The stored request can contain attachment contents, so the runtime role cannot
read it back. Application replay verifies the link before returning the saved
response. The purchase service returns HTTP 503 for this experimental path if
revision 091 is absent.

The existing purchase guard already makes a ledger-linked purchase immutable
except for linked payment and cancellation, and refuses to switch service
attestation on for a purchase created without it; revision 091's tests cover
both.

The migration refuses to upgrade a database containing existing ledger-linked
service purchases because their original evidence cannot safely be assumed.
It has been applied to disposable clusters and to the separate Supabase test
project, which held no purchases; it has not been applied to the primary
database. Its downgrade refuses to discard evidence. This is not a general
guarantee against privileged writers or an authorization to enable the feature
in normal use.

For each supported API purchase, a tenant owner/admin must explicitly supply
`purchase_gl_service_attestation: true` together with a submission key. The
database records the application-supplied reviewer ID and verifies active membership when the
purchase is inserted. The historical reviewer ID is immutable and is not
rewritten when user status changes. The reviewer check is a narrowly scoped
security-definer boolean function, with fixed `pg_catalog,public,pg_temp` search
path and no public execution grant; this migration assumes Tenali's existing
`public` schema. It does not grant runtime access to private identity tables.
Migration 082 additionally requires that the recorded reviewer match the
current database actor, preventing a staff session from naming another
administrator as the reviewer.

At revision 089, the purchase reviewer gate additionally requires a
transaction-bound staff-session proof on a protected restricted connection;
setting `app.actor_user_id` or `app.tenant_id` alone is insufficient. The
optional scoped connection and proof protection remain experimental and
default off. This gate does not authenticate the separate privileged policy
activation path, and it does not prevent privileged database owners from
bypassing protections. See [multi-tenant deployment](MULTI_TENANT_DEPLOYMENT.md)
and [purchase GST review](PURCHASE_GST_REVIEW.md) for the remaining limits.

Explicit integration inputs, including false/null, are rejected when disabled,
without an active policy, or if not properly reviewed. The supported source is:

- `receipt_type: "SERVICE"`; `received_now: false`; no products, variants or new
  product requests.
- At least one line, with exact positive quantity and nonnegative rate. Both
  supplied and final master-resolved GST must be zero.
- No GST review decision, account/payment mode input or amount paid.
- Positive exact paise subtotal equal to the final document total.

The API returns `purchase_gl_voucher_id` on integrated creation and replay.
Creation debits approved expense and credits approved payable for the **exact
source total**, with source `purchase_service` / purchase UUID. Line values,
policy and source identity are verified by deferred database constraints.
Integration functions never commit: the purchase service's existing
`commit=False` option allows a caller to roll back purchase, voucher and
submission response together. READ COMMITTED is required.

## Cancellation and permanent safeguards

Purchase cancellation acquires the shared `gl-period:{tenant}` lock before the
linked source row lock. It exactly swaps the original voucher debit/credit lines,
using `purchase_service_cancellation` / original purchase UUID, and changes
document status in the same transaction. Same reason/date retries replay;
changed cancellation details conflict. Closed periods and backdated reversal
dates and payment-reversal inputs are rejected. Cancellation still reverses linked purchases when feature
flags later turn off; it never guesses an original amount or today's mapping.

An active policy also enforces reviewed, linked posting for all new purchases
at the database boundary, regardless of global flags. The database prohibits
edits, unlinking, receipt confirmation, deletion, unsupported payments and
source-linked stock changes on integrated purchases. Raw account-transaction and
purchase-payment writes are guarded, as are orphan or arbitrary manual
reversals of linked vouchers. Receipt mutations remain unsupported. Calling code
must roll back any failed transaction and must not swallow a deferred commit failure.

Application vendor payments, including legacy payments with ledger flags off,
require READ COMMITTED and acquire the shared tenant period lock before the
purchase row. AI execution takes that lock before its reference locks. This
serializes these application paths with period close; it does not protect
direct SQL or other writers.
Application purchase creation follows the same isolation and lock ordering.

Migration 084 adds a **test-only** payment path for these service purchases.
It requires the general-ledger, cash-ledger and purchase-ledger settings,
`TENALI_PURCHASE_PAYMENT_GL_ENABLED=true`, the tenant ID in
`TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS`, and a DBA-controlled row in
`purchase_payment_gl_test_allowlist`. It debits the approved payable and credits
the mapped cash/bank ledger, with atomic payment, voucher and retry links.
Reverse linked payments before cancelling a purchase; automatic refunds are not
supported, and the cancellation date cannot precede a payment reversal. This
path returns HTTP 503 before staging a linked payment reversal if the
general-ledger or cash-ledger flag is off. This experimental work is not ready for deployment or migration of
the configured database.

## Not complete operational accounting

Unsupported: taxable purchases (including input GST), mixed recoverability,
cess, merchandise/assets/stock, capitalization, landed costs, partial receipts,
initially paid purchases, settlements/refunds, partial returns or credit notes, editing
or voiding a reversal, retrospective import, opening balances, and mapping
replacement. Inactive ledger accounts can prevent reversal until an authorized
administrator restores the approved account. Approval and accounting UI remain
future work. Policy activation does not assert that the firm's historic
payables, expenses or trial balance are complete or correct.

The HTTP general-ledger reports default to **manual-only** and explicitly
exclude/disclose `purchase_service` and its reversals. An explicitly enabled,
administrator-only all-posted reconciliation view includes these vouchers but
is still not a complete operational trial balance or P&L; see
[ledger interface](GENERAL_LEDGER_HTTP_INTERFACE.md).
The purchase register retains its existing scope and GST behavior.

## Isolated validation

From the repository root, run
`.\api\.venv\Scripts\python.exe .\api\tests\run_purchase_gl_isolated.py`.
The runner provisions a unique repository-local cluster using official
PostgreSQL binaries, random SCRAM credentials, loopback-only listening and an
unused local port. It forces `DATABASE_URL` to that cluster. Before any
application/Alembic import or migration, the harness compares its database name
against `api/.env` with the shared `validated_test_url`, checks its unique
runner-owned directory/token, and verifies the live connection's user, host,
port, database and data directory. `dotenv.load_dotenv` is patched only around
verified application imports and migrations and is restored even on failure;
skipped imports do not patch it. It applies the actual complete migration graph from 001 through 091,
uses a restricted reviewer login and the non-superuser/non-BYPASSRLS tenant runtime role, and tests committed
posting/retry races, exact cancellation/replay, period-close serialization,
payment/cancellation races, rollback atomicity, runtime approval denial,
deferred linkage failures and permanent mutation guards. The runner stops and
deletes only its own cluster after `pg_ctl` proves it non-running. Failed startup
or shutdown cannot cause a live/unknown-status data directory to be deleted.
The harness reads `api/.env` only to reject a colliding database name; it never
connects to the configured application database.
