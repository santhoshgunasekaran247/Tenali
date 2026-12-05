# Experimental borrowing and lending GL

Migration 078 adds **default-off, test-tenant-only** borrowing GL posting.
There is no automatic activation and this is not full operational accounting.
No configured database is migrated or activated by the tests.

## Explicit configuration

An operator must enable `TENALI_GENERAL_LEDGER_ENABLED`,
`TENALI_CASH_GL_ENABLED`, `TENALI_BORROWING_GL_REVIEW_ENABLED` and
`TENALI_BORROWING_GL_ENABLED`, each set to `true`. Both
`TENALI_CASH_GL_TEST_COMPANY_IDS` and `TENALI_BORROWING_GL_TEST_COMPANY_IDS`
must contain the test tenant UUID. Independently, a database administrator
must explicitly insert that tenant and a reason into
`borrowing_gl_test_allowlist`; the tenant runtime cannot modify that table.

An owner/admin first configures and activates the existing cash GL with an
active, non-party cash/bank account mapped to an active asset ledger. Then:

1. `POST /settlements/borrowings/gl-reviews` records a review with `party_id`,
   `ledger_account_id`, `side` (`liability` for borrowing/repayment or `asset`
   for lending/collection), and `notes`. A review alone never activates posting.
2. `POST /settlements/borrowings/gl/mappings` with `review_id` explicitly
   approves that exact party/side/ledger mapping. Multiple parties cannot share
   a party ledger, and party ledgers cannot be cash ledgers.
3. `POST /settlements/borrowings/gl/activate` with
   `{"confirmation":"NEW TEST TENANT"}` activates only if both allowlists,
   actual owner/admin membership, active reviewed mappings, mapped cash, and
   zero operational account openings are valid. The tenant must have no prior
   borrowing records or archived borrowing deletions and its selected party
   ledgers must have no posted history.
   The database serializes activation with legacy writes and ledger posting.

The owner and database administrator must attest that this really is a new
test tenant with no earlier borrowing or opening history. Current rows and the
deletion archive cannot prove that history deleted before archival began, or a
previously edited opening balance, never existed. Do not activate if that
absence cannot be independently established.

`GET /settlements/borrowings/gl` returns activation and approved mappings to an
allowlisted owner/admin. Reviews are visible at
`GET /settlements/borrowings/gl-reviews`; `posting_available` reports whether
the feature is enabled and the tenant is active. Review-only proposals are not
selected automatically. Approval, activation, party mappings, and cash
mappings are irreversible/frozen after activation; create another disposable
tenant to correct a mistake. Attempts to change or resubmit a cash mapping
after activation return a conflict explaining that it is frozen.

## Posting and limits

The existing `POST /settlements/borrowings` requires an `idempotency_key`,
`account_id` and `create_account_transaction: true` for an activated tenant.
Borrow debits cash and credits liability; repay debits liability and credits
cash; lend debits asset and credits cash; collect debits cash and credits
asset. The borrowing, cash transaction, balanced voucher, retry record, and
cap update commit or roll back together. The account-transaction reversal
endpoint creates an exact voucher reversal. Retried requests and reversals
return the existing result; conflicting keys or reversal details are rejected.

Repayment and collection cannot exceed their respective outstanding balances.
For this experimental integration, new entries and reversals must not precede
the latest entry or reversal for the same party and side. Reversing borrowing
or lending must not leave an unsupported settlement. Period close/reopen and
direct period writes serialize with posting.

Database guards enforce tenant-scoped reviewed mappings, source/voucher links,
immutable posted sources and retry history, exact reversal links, reserved
party ledgers, balance caps, and frozen mappings independently of application
flags. If flags are later disabled, existing activated tenants remain protected
and new borrowing writes or unsupported reversal paths are rejected rather
than silently recorded without GL. An activated tenant must remain on both
environment test allowlists and the database allowlist for new postings or
reversals; removing an allowlist entry blocks writes but does not deactivate or
remove the guards. Cash counterpart selection excludes reserved party ledgers
even while the borrowing application flag is off.
If the general-ledger or cash-ledger flag is off, a linked cash transaction
reversal returns HTTP 503 before staging a reversal. Restore the required
settings before retrying; legacy unlinked reversals remain available.

Legacy openings, pre-existing borrowing history, party-linked/card cash
accounts, unlinked borrowings, backdated events, business-payment borrowing
shortcuts, arbitrary party-ledger vouchers, and deletion of linked sources are
not supported. Cash GL also rejects other unsupported cash transaction sources.
Historical data is not imported or reconciled. The general-ledger HTTP reports
may filter to manual vouchers and must not be described as complete operational
reports.

`api/tests/run_borrowing_gl_posting_isolated.py` provisions and removes its own
password-protected PostgreSQL 17 loopback cluster, verifies its identity before
imports/migrations, and tests posting, reversal, concurrency and rollback.
`api/tests/run_borrowing_gl_isolated.py` separately tests the review-only
migration on a fresh isolated cluster.
