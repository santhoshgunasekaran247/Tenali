# Purchase GST review foundation

For the independent **zero-tax non-stock service** posting subset, see
`PURCHASE_GL_SERVICE.md`. GST review alone is metadata only and is not accepted
by that zero-tax subset. Local revision 096 adds a separate restricted
test-only GST service-purchase posting path described below.

## Default-off deployment compatibility

The backend requires the explicit environment value
`TENALI_PURCHASE_GST_REVIEW_ENABLED=true`; the browser build independently
requires `VITE_PURCHASE_GST_REVIEW_ENABLED=true`. Both default off. With the
backend off, all purchase SQL omits the new column and no GST-review DDL is
attempted, including unmanaged-schema mode. A supplied review is rejected with
HTTP 422 before any database access or posting replay. Omitted review preserves
legacy creation, retrieval, register calculations and submission hashes.
The browser hides all review controls, table columns and review-specific notes
when off, ignores previously saved review draft values and omits the request
field entirely. This is independent of an approved purchase GL policy:
an active GL policy forbids new unposted purchases even when integration flags
are off; see `PURCHASE_GL_SERVICE.md`.

Do not enable either flag on an unmigrated deployment. Migration 072 must
first be installed in a separately authorized deployment process, then both
flags deliberately enabled. Flags do not enable inventory valuation or GL
posting. The separate Supabase test project was migrated through revision
094; the primary database was last recorded at revision 069 and was not changed
by those test migrations.

The optional **GST accounting review** on a purchase records the user's whole-bill
decision: recoverable input tax or nonrecoverable cost/expense. It also requires
the actual supplier-bill CGST, SGST and IGST amounts (including explicit zeroes).
The server checks nonnegative, finite paise amounts and requires their exact sum
to equal the final calculated document GST, after HSN rates are applied. No
classification or components are inferred. A bill without a decision remains
unclassified; existing submissions and their idempotency hashes are unchanged.

This classification is **review metadata only**, not a GST eligibility determination, tax
return, inventory valuation, or general-ledger posting by itself. The separate
test-only posting path below can use it to create a voucher. The purchase list and
API show the decision and source components alongside the document status.
The existing purchase register uses these components for classified bills and
labels them `USER_ENTERED_COMPONENTS`. For unclassified bills it retains its
legacy state-based estimates, including treating unknown state as IGST: do not
rely on those estimates for tax accounting. The intra-state estimate splits
odd paise using half-up rounding. When review metadata is enabled, the export
rejects invalid or non-reconciling saved review components rather than producing
an inconsistent register. Cancellation retains the original
decision and marks the document cancelled; it does not produce a signed GST
reversal. Purchase returns and partial credits are not supported here.

With the backend review flag enabled, the purchase-register endpoint also
accepts `entered_gst_only=true`. It retains all matching accessible bills and
the normal filters, but leaves CGST, SGST and IGST blank and marks the supply
type `UNCLASSIFIED` when components were not entered. It returns HTTP 503 if
the backend flag is off, rather than silently exporting estimates. The purchase
page offers this as a separate export when its review flag is enabled; the
export includes a `gst_treatment` column with the user's classification or a
blank for unclassified bills. The standard export is unchanged. Entered
components and treatment are user-provided, not independently verified, and
neither export is a GST return.

## Test-only GST service purchase posting (local revision 096)

Revision 096 is **not applied to the hosted test database**. The opt-in endpoint
`POST /api/general-ledger/test-purchase-gst` creates a new unpaid, itemized,
non-stock service purchase and its balanced voucher in one transaction. It
requires explicit supplier-bill components, a whole-bill treatment, payable and
expense accounts, and input GST asset accounts for nonzero recoverable
components. Recoverable tax debits the input accounts; nonrecoverable tax is
included in expense. Both credit the payable. A registered business is required
for recoverable input tax, but registration and user classification do not
establish eligibility.

The endpoint requires the ledger and purchase GST review backend flags,
`TENALI_TEST_PURCHASE_GST_ENABLED=true`, the tenant UUID in
`TENALI_TEST_PURCHASE_GST_COMPANY_IDS`, a protected owner/admin reviewer session
and the database test allowlist. The purchase screen separately requires
`VITE_PURCHASE_GST_REVIEW_ENABLED=true` and
`VITE_TEST_PURCHASE_GST_ENABLED=true`. All new flags default off.
The function accepts only purchases created in the same transaction, blocks
pre-existing active purchase-service policies, enforces retry and voucher
linkage, and rejects receipt mutations for linked test purchases. Unpaid
cancellation reverses the linked voucher atomically. Local revision 098 adds
the restricted payment path below. Partial or alternate-account refund settlements
and GST goods purchases are **not implemented** by this path. It is not a GST return or a complete
financial statement. The purchase list identifies linked test vouchers even
after reload or flag changes and hides receipt and deletion actions.
The test purchase GST activity report totals expense, payable and recoverable
input GST from linked vouchers and cancellation reversals by voucher date.
Nonrecoverable tax is included in expense. It requires the ledger reconciliation
and test-purchase flags, test-tenant allowlist and a protected owner/admin session;
the browser additionally requires both reconciliation and test-purchase flags.
It excludes other purchases and is not a GST return.

Revision 096 adds statement-level period locks to runtime writes on purchases
and purchase payments for **all tenants**, not just the test allowlist. It
requires READ COMMITTED and may affect concurrency; compatibility and lock
ordering must be reviewed before any hosted deployment. Isolated tests cover
balanced recoverable and nonrecoverable postings, retries, rollback, access,
closed periods, protected links and selected legacy regressions; they do not
substitute for a qualified accountant's review or end-to-end hosted testing.

## Test-only GST service purchase payments (local revision 098)

Revision 098 is **not applied to the hosted test database**. It supports partial
and full payments against a revision-096 purchase, posting debit to the purchase's
original payable account and credit to a mapped cash/bank ledger atomically.
The backend requires both purchase GST flags and allowlists, the cash ledger
flags and activation, `TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED=true`,
`TENALI_TEST_PURCHASE_GST_PAYMENT_COMPANY_IDS`, and a separate protected
database `test_purchase_gst_payment_allowlist` entry. The browser independently
requires `VITE_TEST_PURCHASE_GST_ENABLED=true` and
`VITE_TEST_PURCHASE_GST_PAYMENTS_ENABLED=true`; it requires acknowledging the
limitations before each test payment. All new flags default off.

Payment and retry evidence is immutable and checked against the source, mapped
account, voucher and purchase totals. The database scopes links to the runtime
tenant context, enforces period locking and prohibits unlinked mutations.
The shared runtime tenant setting is not an independently authenticated
identity. A payment may be reversed only in full to its original account, after
the supplier has actually returned the money; the screen records the event and
does not transfer funds. The refund date cannot be in the future. Cancellation is allowed only after every payment has
been refunded, on or before the cancellation date. Pending refund obligations,
partial payment refunds and alternate accounts are unsupported. Do not use this
path for real transactions. This narrow flow is not complete GST accounting and
requires independent tax/accounting review and hosted end-to-end verification.

On the revision-090 test project, a rollback-only check exercised classified
register exports and rejection of inconsistent stored components for three
synthetic tenants, including an unregistered business. It used a privileged
login with `SET ROLE`; restricted-login authentication, ledger posting and
purchase retry were not tested. Tenant absence was verified after rollback.

The choice applies to the **entire bill**. Do not use it for mixed recoverability,
cess, or source component amounts that differ from Tenali's calculated GST;
leave the bill unclassified and consult an accountant. It cannot be edited after
creation. The review-only control warns that it does not itself post ledger or
stock accounting. Existing purchase posting remains available without the optional
review and no tenant accounting feature is enabled by this change.

## Unwired service-purchase voucher calculation

`purchase_gst_plan.plan_service_purchase` calculates a candidate balanced voucher
for an explicitly reviewed, unpaid, non-stock service purchase. Recoverable
components debit their separately supplied input-tax accounts; nonrecoverable
tax is included in expense. Both credit the payable for the exact document
total. An unregistered business may use the nonrecoverable calculation, but
not the recoverable one. Registered status and a recorded review do not by
themselves establish eligibility to claim input tax.

The planner checks tenant-owned active account mappings, exact component and
line sums, service attestation and payment history. It does not verify its
inputs against the database, authorize a reviewer, post a voucher or integrate
with purchase creation. Do not call it to post accounting entries. GST policy,
database-enforced links, cancellation, payments and independent tax review
remain prerequisites.

## Integration contract and blockers

**Operational GST purchase GL posting remains unsupported.** The limited local
test-only service path above is not a production integration. A
review decision is not an approval to post. In particular, a new GST flag or
ledger mapping alone would not meet the direct-database-write requirements:

- The database actor and tenant are application-set session variables.
  Migration 082 compares the reviewer with `app.actor_user_id`, but a writer
  using the shared `tenali_runtime` role can set that variable to an active
  owner's ID. The same trust boundary applies to `app.tenant_id`. A trusted,
  database-authenticated actor and tenant binding (or an equivalent protected
  authorization mechanism) is needed before direct SQL can prove actual
  reviewer authorization and tenant isolation. The existing API checks are
  not such a binding.
- The zero-tax purchase policy is immutable and requires `gst_review` null,
  zero GST and exactly two mapped lines. It cannot safely be repurposed as a
  GST mapping. A separate reviewed, tenant-scoped mapping and cutover policy,
  including explicit component and nonrecoverable-expense treatment, is needed.
- Migration 084 permits test-allowlisted payments for linked service purchases.
  A new unpaid-only GST source would need database-enforced exclusion from
  those payment and reversal paths, not just application feature flags.
- A new GST source needs its own database-verified, immutable purchase retry
  linkage and bidirectional voucher/source checks. Revision 091 adds a narrow
  zero-tax service-purchase retry link that verifies the saved hash against the
  stored original request; it does not support a GST source. Direct voucher
  posting must serialize with period close. Runtime-role ledger and period-lock
  writes now share the application lock, but privileged database writers remain
  outside that guard. Exact reversal and all source mutation paths must be
  verified against the new source.

These are prerequisites, not claims that the current experimental zero-tax
path protects against a writer that can issue arbitrary SQL as the runtime
role. No operational inventory integration was added.
The existing zero-tax database gate still rejects a taxable source and balanced
voucher even when a runtime writer forges the reviewer setting. Reproduce the
gate check with:

```
.\api\.venv\Scripts\python.exe .\api\tests\run_purchase_gst_gate_isolated.py
```

It uses the owned purchase cluster runner and migrates only that disposable
cluster through 084.

The three-tenant GST metadata test creates taxable service purchases using the
same HSN code with different tenant-specific rates, checks the explicit
component values in each tenant's register, and verifies isolation and
rejection of mismatched components. It does not test GST ledger posting,
statutory returns, or eligibility for input tax credit. Run it on a disposable
cluster through revision 085:

```powershell
$env:PYTHONPATH = "$PWD\api\tests"
.\api\.venv\Scripts\python.exe -c "import sys; from run_borrowing_gl_isolated import main; sys.exit(main('test_three_tenant_gst_review_owned_postgres.py'))"
```

The same scope was also checked in rollback-only transactions on the separate
revision 090 test project, including a GST-unregistered purchaser with
nonrecoverable tax. That check used privileged `SET ROLE`, not restricted-login
authentication, and did not exercise purchase retries or post ledger vouchers.

The same metadata scenario also passed through revision 086 using
`test_086_three_tenant_gst_review_owned_postgres.py`.

Migration `072_purchase_gst_policy` depends on `071_inventory_valuation` and adds
nullable `purchases.gst_review` JSON. Its fields are `treatment`
(`recoverable_input_tax` or `nonrecoverable_cost`) and decimal-string `cgst`,
`sgst`, `igst`. Null means unknown, never zero or nonrecoverable. Posting
idempotency includes a present decision; a retry with a changed decision must
conflict. The API returns the decision on creation, listing, payment, and
receipt confirmation. The decision must not be interpreted as approval or
authority to claim ITC.

Future accounting must use tenant-specific approved account mappings and immutable
source-linked balanced vouchers; separate invoice, payment, receipt, cancellation
and return events; reverse the actual original postings exactly once; respect
period locks; and expose operational sources in reports. Inventory valuation
requires explicit per-receipt product/variant, quantity, receipt date, stable
source/line identity and exact acquisition cost, excluding recoverable GST and
including approved nonrecoverable GST/landed costs. Document-level decisions
alone do not provide safe per-line allocation. The independent valuation
foundation does not integrate purchase receipt, merge, deletion, or other stock
paths; no valuation or GL activation is safe until these paths, historical
opening balances, partial returns, reconciliation and concurrent idempotency
are designed and tested. The separate Supabase test project was migrated
through revision 086; this did not enable GST posting.
