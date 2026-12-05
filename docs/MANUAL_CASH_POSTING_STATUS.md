# Manual cash ledger posting (opt-in)

This feature is **off by default**. It needs migration 073, both
`TENALI_GENERAL_LEDGER_ENABLED=true` and `TENALI_CASH_GL_ENABLED=true` on every
application instance, an explicit `TENALI_CASH_GL_TEST_COMPANY_IDS` comma-separated
company UUID allowlist, and activation by a workspace owner/admin. The allowlist
is an operator attestation, not automatic detection of test data.
The separate Supabase test project has been migrated through revision 088; the
primary application database remains at revision 069. No tenant was activated.

Owners/admins may use `GET /accounts/cash-gl` to inspect activation and
mappings, `PUT /accounts/cash-gl/mappings/{account_id}` with
`{"ledger_account_id":"..."}` to set a mapping, and
`POST /accounts/cash-gl/activate` with `{"confirmation":"NEW TEST TENANT"}` to
activate. Activation is irreversible and currently accepts only a **new test
tenant** with no recorded activity in the checked operational tables; it is
not a reconciliation process. Local, unapplied revision 097 also allows a
protected test opening voucher if it does not touch any mapped cash/bank
ledger and no other vouchers exist. Cash/bank opening balances remain
unsupported. There is
no migration or reconciliation of historical balances. Only active non-party
cash/bank operational accounts with zero opening balance and an active asset
ledger mapping are supported. Cards, UPI and party-linked accounts are rejected.

For an activated tenant, `POST /accounts/transactions` accepts
`counterpart_ledger_account_id`. A one-sided entry requires an explicitly
selected active ledger account, including an intentionally selected suspense
account if appropriate. A transfer instead uses both mapped operational
accounts and must not specify a counterpart. A mapped cash/bank ledger cannot
be used as a one-sided counterpart; record a transfer instead. Each cash/bank
ledger can map to only one operational account; mapping requires an unused
ledger and cannot be changed after account activity. Manual GL vouchers cannot
directly post to a mapped cash ledger once activated. The destination is debited and
the source credited; identical ledger sides are rejected. The operational row
and voucher are posted in one transaction. Reversals use the original voucher's
exact opposite lines and repeated requests with matching details return the
same reversal. AI account actions use the same service validation. Clients must
explicitly select a counterpart for activated one-sided entries.

Members with Accounts access can use `GET /accounts/cash-gl/activation-status`
for `{"active": boolean}`. Owners, administrators and staff with Accounts
access can also use `GET /accounts/cash-gl/counterparts` for
`{"items": [{"id", "code", "name", "account_type"}]}`. The latter lists active,
unmapped ledgers only when the tenant is active, excluding reserved borrowing
party ledgers; a selection is revalidated at
posting time. Both return 404 when either deployment flag is off and then make
no database queries. A 404 means unavailable, not proof the tenant was never
activated. These reads do not expose the owner/admin mapping configuration.
Viewers may read activation status but cannot request counterpart choices or
post transactions.

## Experimental Accounts UI

The Accounts page has a separate, **default-off** UI gated by
`VITE_CASH_GL_ENABLED`: only the exact string `true` opts in. No flags are
enabled by this change. When the web flag is off, the page makes no cash-GL
requests and preserves existing transaction payloads and workflows.

With the web flag on, owners/admins can inspect and explicitly set mappings.
Activation requires both acknowledgement of the unsupported-workflow warning
and typing `NEW TEST TENANT`. No mappings, ledger accounts or activation are
created automatically. Backend allowlist, empty-history, unused-ledger and
account eligibility checks remain authoritative.

Posting members see activation status without administrator configuration.
For active tenants, one-sided transactions require a current, explicitly
selected counterpart ledger; transfers send no counterpart. The UI refreshes
status and choices immediately before each transaction submission.
Unavailable/failed status or choice requests remain visible and block
recording rather than assuming the tenant is inactive. Backend mapping,
activation and posting errors are also displayed; explicit refresh controls
allow retries. The operational account's actual mapping is always validated
by the backend, never inferred from its name, payment mode or category.

Activation intentionally blocks unsupported account-transaction sources,
including business payments and purchase, sales, and refund flows. Separately
allowlisted experimental integrations support borrowing and reviewed zero-tax
expenses; see [borrowing GL](BORROWING_GL_REVIEW.md) and
[expense status](EXPENSE_GL_STATUS.md). Migration 079 blocks writes to the
separate legacy `expenses` table while cash GL is active.
Posted cash transactions cannot be
deleted or edited; use reversal instead. The DB checks remain in force if the
application flags are turned off later, preventing silent divergence; in that
configuration attempted writes may surface as database errors. Do not turn the
flags off after activation. Unsupported source attempts rejected by database
guards may receive the generic integrity-error response rather than a
source-specific message. Inactive original ledger accounts can prevent a
reversal, and require administrative correction before retrying.

Application manual transactions, business payments, transaction reversals and
borrowing entries require READ COMMITTED and acquire the tenant period lock
before source locks, even with ledger flags off. Legacy refund settlements and
document cancellations and reviewed transaction deletions use the same
ordering and isolation. AI execution acquires it before reference locks.
Online payment confirmation, advance retry, order cancellation/refund, and COD
settlement also use this ordering. Payment verification happens before the
period lock, and the verified payment details are checked again after locking
the order. If a captured payment falls in a closed period, the order is
recorded for review without posting the advance; staff must reconcile it and
retry when permitted.
This does not cover direct SQL or other operational writers.

The full Alembic chain and focused posting, reversal, isolation, guard, period
and concurrency tests were run on an isolated PostgreSQL 17 cluster. They do
not cover every possible race or operational workflow. Before deployment,
independently validate migration 073 on a disposable tenant and verify that
all application instances have the same feature flags. This is not a claim of
full accounting: other operational
sources and opening balances are not posted. General-ledger HTTP reports
default to manual vouchers and exclude these cash vouchers. An explicitly
enabled, administrator-only all-posted reconciliation view includes posted
cash vouchers but is still incomplete; see
[ledger interface](GENERAL_LEDGER_HTTP_INTERFACE.md). The
Accounts cash/bank debit-credit view remains an operational view, not a
general-ledger report.
