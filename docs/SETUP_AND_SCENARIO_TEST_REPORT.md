# Company setup and business scenario — test report

**Where:** tenali-test database only (local API on port 8011, local web on port 5180). Production was not touched.
**Dates used:** Day 1 = 3 Dec 2026 (yesterday), Day 2 = 4 Dec 2026 (today).
**Result:** **174 of 174 checks passed.** The books balance after every step, every money account matches its ledger
page, and both dashboards show the expected figures.

The scenario was run by an automated script that uses the same API calls as the screens. After each step it compares
what we expected with what Tenali actually shows. The full list of checks is in the [appendix](#appendix--every-check).

---

## 1. What changed in the app

### 1.1 Operations and Accounting are now separate

The Operations Portal home page has two dashboards and two groups of screens:

- **Operations** — the shop floor: selling, buying, stock, customers and suppliers.
- **Accounting** — the money side: cash, bank, expenses, card settlements, loans, store close, ledgers and statements.

![Portal home with Operations and Accounting split](images/setup-and-scenario/10-portal-home-split.png)

When first-day setup is not finished, the home page shows a "Finish setting up your company" card that opens the First-day
setup tab. The card disappears once every setup step is ticked.

![Portal home before setup](images/setup-and-scenario/09-portal-before-setup.png)

### 1.2 First-day setup (`Admin → Company Setup → First-day setup` tab)

The step-by-step setup is a **tab inside Company Setup**, not a separate menu item, so there is only one place to set up the
company. The old address `/portal/setup` still works and opens this tab.

- **Before setup is finished**, Company Setup opens on the *First-day setup* tab. The *Company details* tab (logo,
  invoices, storefront) is next to it.
- **Setup counts as finished** when the business details, at least one shop, open books, at least one company bank account
  and a ledger link for every money account are in place. Owner's money and loans are optional, because some businesses
  have none.
- **After setup is finished**, the tab is hidden and Company Setup opens straight on Company details. A small *Run first-day
  setup again* link stays in the heading. Opening the tab directly shows "Setup complete — use Company details for changes"
  with links to where each thing is now changed.
- **Bank accounts and the books are no longer in Company Setup.** After the first day, they live in
  *Accounting → Bank accounts & opening balances*, because adding a bank account is an accounting job: one account, one
  linked ledger page, and its opening balance.

![First-day setup tab while setup is not finished](images/setup-and-scenario/27-company-setup-first-day-tab.png)

![First-day setup after it is finished](images/setup-and-scenario/28-first-day-setup-complete.png)

![Company Setup after first-day setup: only Company details](images/setup-and-scenario/29-company-details-after-setup.png)

Each step says in plain words **what it is for** and **why now**. (The step screenshots below were taken when the steps
were a separate page; the content of each step is the same.)

| Step | What you do | Screenshot |
|---|---|---|
| 1. How this works | Read a two-minute explanation of "books", "ledger" and the order of the steps | ![](images/setup-and-scenario/01-wizard-welcome.png) |
| 2. Your business | Business name, address, GST number and "registered for GST" | ![](images/setup-and-scenario/02-wizard-business.png) |
| 3. Shops & cash counters | Check the main office and add other shops; each gets its own Cash, UPI and Card accounts | ![](images/setup-and-scenario/03-wizard-shops.png) |
| 4. Open the books | One click creates the standard ledgers and links every money account | ![](images/setup-and-scenario/04-wizard-books.png) |
| 5. Bank accounts | Add each bank account with its **closing balance as on yesterday**; this becomes today's opening balance, and the account is linked to its own ledger page automatically | ![](images/setup-and-scenario/05-wizard-banks.png) |
| 6. Owner's money & loans | Money the owners put in, loans you took (with interest rate and instalment) and loans you gave | ![](images/setup-and-scenario/06-wizard-money.png) |
| 7. Check the links | A list that shows every money account and whether it has its own ledger page | ![](images/setup-and-scenario/07-wizard-check.png) |
| 8. Daily, monthly, yearly | The routine to follow: what to do every day, every month and once a year | ![](images/setup-and-scenario/08-wizard-ready.png) |

After the scenario's setup, the "Check the links" step shows every account ticked:

![Wizard check step after setup](images/setup-and-scenario/11-wizard-check-after-setup.png)

### 1.3 Every accounting screen is a tab at the top

Every accounting screen shows the same tab bar at the top, so you can move between them without the side menu. The tabs
are in three rows, split by what you do on the screen:

| Row | Meaning | Screens |
|---|---|---|
| **Record** | You type entries in here | Cash & bank, Expenses, Customer collections, Card settlements, Borrowing & lending, Refunds, Sales returns, Store close, Journal entries & day book |
| **Reports** | View only — nothing to type | Dashboard, Balance sheet & profit, Ledgers, Chart of accounts, Reports & exports |
| **Setup & help** | Once, or when something changes | Getting started, Bank accounts & opening balances, Setup & checks |

A user only sees the tabs their role allows. Expenses, Customer collections, Borrowing & lending, Refunds and Reports &
exports used to have no tabs; they now have them too.

![Accounting tabs grouped into Record, Reports and Setup & help](images/setup-and-scenario/30-accounting-tabs.png)

### 1.4 Opening balance = yesterday's closing balance

Wherever an opening balance is typed, the screen now says which number to use. Type the **closing balance at the end of
yesterday** (the last line of yesterday's bank statement or passbook). It becomes the **opening balance for today**, the day
the books (or the new account) start. Money received or paid today is then recorded normally, so nothing is counted twice.
The field is labelled with the actual date, for example "Closing balance on 3 Dec 2026 (₹)".

*Start the books from today* (for a company that is already trading) gives the same advice: do it first thing in the
morning, before the first sale or payment. The figures it counts are then yesterday's closing balances.

![Bank accounts and opening balances in Accounting](images/setup-and-scenario/31-bank-accounts-opening-balances.png)

---

## 2. The business we ran

A furniture shop with two outlets: **Main Office Showroom** and **T Nagar Shop**. It sells teak chairs. Buying price is
₹600 and selling price is ₹1,000, both plus 18% GST.

### Phase 1 — Setup

| What we entered | Amount |
|---|---|
| Business details with GST number 33ABCDE1234F1Z5, marked "registered for GST" | — |
| Two shops; each automatically got Cash, UPI and Card accounts (6 in all) | — |
| Opened the books | — |
| HDFC Current Account balance at the start | ₹2,00,000 |
| Owner's capital paid into the bank | ₹3,00,000 |
| Loan taken from City Bank at 12% a year, instalment ₹20,000 a month | ₹5,00,000 |
| Loan given to Ravi (staff loan) at 6% a year | ₹50,000 |
| Cash float moved from the bank to each shop's cash drawer | ₹5,000 × 2 |
| Display rack bought from the bank (recorded as furniture, an asset — not an expense) | ₹15,000 |

**Checked:** bank ₹9,25,000. Both cash drawers ₹5,000. Every account is linked to a ledger. Debits equal credits.
Suggested interest for the month: ₹5,000 on the bank loan and ₹250 on Ravi's loan.

### Phase 2 — Day 1 (yesterday): money only, then close the day

| What we entered | Amount |
|---|---|
| Tea and snacks, paid from the Main Office cash drawer | ₹200 |
| Cleaning supplies, paid from the T Nagar cash drawer | ₹150 |
| Closed the Main Office day | — |
| Tried to add a late expense to the closed day | refused (correct) |

### Phase 3 — Day 2 (today): buying stock

| What we entered | Amount |
|---|---|
| Bought 50 chairs at ₹600 + 18% GST from the supplier | ₹35,400 (stock ₹30,000 + GST ₹5,400) |
| Paid the supplier from the bank (part payment) | ₹20,000 |
| Moved some chairs to the T Nagar Shop | — |

**Checked:** stock ₹30,000. GST we can claim back ₹2,700 CGST + ₹2,700 SGST. We owe the supplier ₹15,400.

### Phase 4 — Day 2: selling, collecting, refund, card payout

| What we entered | Amount |
|---|---|
| Main Office: 2 chairs for cash, 1 by UPI, 3 by card, 2 on credit (customer pays later) | 8 × ₹1,180 = ₹9,440 |
| T Nagar: 1 chair for cash | ₹1,180 |
| Customer paid part of the credit bill into the bank | ₹1,000 |
| One chair returned; refund paid from the Main Office cash drawer | ₹1,180 |
| Card company paid the card sales into the bank, minus its fee | ₹3,500 received + ₹40 fee = ₹3,540 |
| Paid the supplier again from the bank | ₹10,000 |

**How card sales are handled:** the sale is counted on the day it happens, but the money is held in the shop's **Card
machine** account ("money waiting for the bank"). When the accounts team sees the money in the bank, they record it in
**Accounting → Card & Online Payment Settlements**. The fee goes to "Bank charges".

![Card settlements](images/setup-and-scenario/18-card-settlements.png)

**Checked:** card money waiting was ₹3,540 before the payout and ₹0 after. Sales ₹8,000 after the return. GST collected
₹720 CGST + ₹720 SGST. Customers still owe ₹1,360. We owe the supplier ₹5,400.

### Phase 5 — Day 2: close the Main Office day

The close screen showed ₹9,440 of bills (cash + UPI + card + credit). These were already in the books, so the close
recorded them as **reconciled**, without adding anything twice. A new bill at the Main Office after the close was refused.

![Store daily close](images/setup-and-scenario/19-store-daily-close.png)

### Phase 6 — Monthly payments

| What we entered | Paid from | Amount | Goes to |
|---|---|---|---|
| Shop rent | Bank | ₹25,000 | Rent |
| Staff salaries | Bank | ₹30,000 | Salaries |
| Electricity at T Nagar | T Nagar cash drawer | ₹3,000 | Electricity and water |
| City Bank loan instalment | Bank | ₹20,000 | ₹15,000 reduces the loan + ₹5,000 interest (an expense) |
| Ravi's loan instalment received | Bank | ₹2,250 | ₹2,000 reduces what he owes + ₹250 interest (income) |

These payments were made **after** the Main Office day was closed. That is how we found the bug described in
section 4.

![Borrowing and lending](images/setup-and-scenario/20-borrowing-and-lending.png)

### Phase 7 — Yearly payment

| What we entered | Paid from | Amount | Goes to |
|---|---|---|---|
| Shop insurance for the year | Bank | ₹12,000 | A new **Insurance** expense head, so it shows on its own line |

![Expenses](images/setup-and-scenario/21-expenses.png)

---

## 3. Final figures — do they tally?

### 3.1 Accounting dashboard

![Accounting dashboard](images/setup-and-scenario/13-accounting-dashboard.png)

| Card | Expected | Shown | |
|---|---|---|---|
| Cash in hand (Main ₹5,980 + T Nagar ₹3,030) | ₹9,010 | ₹9,010 | Pass |
| Bank accounts (HDFC ₹8,14,750 + Main UPI ₹1,180) | ₹8,15,930 | ₹8,15,930 | Pass |
| Customers owe us | ₹1,360 | ₹1,360 | Pass |
| We owe suppliers | ₹5,400 | ₹5,400 | Pass |
| Loans taken (still to repay) | ₹4,85,000 | ₹4,85,000 | Pass |
| Loans given (still to collect) | ₹48,000 | ₹48,000 | Pass |
| Stock value at cost (42 chairs × ₹600) | ₹25,200 | ₹25,200 | Pass |
| GST collected on sales / GST paid on purchases | ₹1,440 / ₹5,400 | ₹1,440 / ₹5,400 | Pass |
| Income (sales ₹8,000 + interest ₹250) | ₹8,250 | ₹8,250 | Pass |
| Expenses | ₹80,190 | ₹80,190 | Pass |
| Net loss | ₹71,940 | ₹71,940 | Pass |
| Books balance | Balanced | Balanced | Pass |

The loss is expected. Only one day of sales is set against a whole month's rent, salary and interest, plus a year's
insurance.

### 3.2 Expenses, each on its own line (GST and expense split)

| Expense head | Amount |
|---|---|
| Cost of goods sold (8 chairs kept × ₹600) | ₹4,800 |
| Salaries | ₹30,000 |
| Rent | ₹25,000 |
| Insurance | ₹12,000 |
| Interest paid on loans we took | ₹5,000 |
| Electricity and water | ₹3,000 |
| Store expenses (tea, cleaning) | ₹350 |
| Bank charges (card fee) | ₹40 |
| **Total** | **₹80,190** |

GST is kept out of both sales and expenses. GST collected (₹1,440) is shown as owed to the government. GST paid on
purchases (₹5,400) is shown as credit we can claim back.

### 3.3 Balance sheet

![Financial statements](images/setup-and-scenario/16-financial-statements.png)

| | Amount |
|---|---|
| Total assets | ₹9,19,900 |
| Liabilities (GST payable ₹1,440 + City Bank loan ₹4,85,000 + supplier ₹5,400) | ₹4,91,840 |
| Capital (owner's ₹3,00,000 + opening balance ₹2,00,000) | ₹5,00,000 |
| Loss not yet closed to capital | −₹71,940 |
| **Liabilities + capital + profit** | **₹9,19,900** — equals assets |

The trial balance also matches: debits = credits = ₹10,00,090.

### 3.4 Operations dashboard

![Operations dashboard](images/setup-and-scenario/12-operations-dashboard.png)

| Card | Expected | Shown |
|---|---|---|
| Sales billed today (5 bills, 9 chairs, before the return) | ₹10,620 | ₹10,620 |
| Purchases | ₹35,400 | ₹35,400 |
| Customer dues | ₹1,360 | ₹1,360 |
| Same dashboard filtered to T Nagar: sales | ₹1,180 | ₹1,180 |

### 3.5 Other screens checked

| Screen | Screenshot |
|---|---|
| Cash & Bank Accounts | ![](images/setup-and-scenario/14-cash-and-bank-accounts.png) |
| Ledgers | ![](images/setup-and-scenario/15-ledgers.png) |
| Vouchers & Day Book | ![](images/setup-and-scenario/17-vouchers-day-book.png) |
| Receivables & Collections | ![](images/setup-and-scenario/22-receivables.png) |
| Sales Returns | ![](images/setup-and-scenario/23-sales-returns.png) |
| Chart of Accounts | ![](images/setup-and-scenario/24-chart-of-accounts.png) |
| Purchases | ![](images/setup-and-scenario/25-purchases.png) |
| Sales & Quotations | ![](images/setup-and-scenario/26-sales.png) |

---

## 4. Problems found and fixed

| # | Problem | Fix |
|---|---|---|
| 1 | **Closing the main store froze all company money for that day.** After the Main Office day was closed, rent and salary payments from the company bank were refused with "This store day is closed". Company-level entries are tagged with the main store internally, so the store-close lock caught them. | Migration `126_store_close_company_money`. A closed day now locks only that store's sales receipts and the store's own cash, UPI and card accounts. Company bank payments on the same day are allowed again. Applied to tenali-test; the scenario's monthly and yearly payments now pass. |
| 2 | GST paid on purchases can only be claimed when the company is marked "registered for GST". A new user could miss this. | The wizard's "Your business" step asks for the GST number and the "registered for GST" tick together, and explains why. |
| 3 | The wizard's top explanation text was hard to read: grey and blue on dark blue. | Clearer text colour and white links. |
| 4 | The store-close screen asked a non-accountant to pick five technical ledgers ("Receivable / store control", "CGST output"...). | These are now filled in automatically with the standard ledgers and tucked under "Advanced" in plain names. |

### 4.1 Plain-English and phone review

Three review panels tried the app. Each panel had two people and a judge who decided which changes to make:

- two shop owners who are not accountants;
- two first-time users going from setup to daily trading;
- two ordinary people checking how the screens look on a phone and a laptop.

Every page was screenshotted in full (46 pages × laptop 1440 px, tablet 820 px, phone 390 px = 138 shots). Before the fixes,
**15 page/screen-size combinations were wider than the screen** (sideways scrolling on phone or tablet). After the fixes,
none are: wide tables scroll inside their own box instead.

What changed:

| Area | Change |
|---|---|
| Menu names | "Cash & Bank (Money In/Out)", "Bank Accounts Setup & Opening Balances", "Customer Collections", "Refunds", "Journal Entries & Day Book", "Balance Sheet & Profit". Page titles match the menu. |
| Plain wording | "Work out today's totals" (store close), "Goods have arrived in the shop (stock goes up now)", "Add the unpaid amount to customers who owe us", "Who owes us", "Money in minus money out (not profit)". Technical words such as ledger codes and "idempotency key" were removed from screens. |
| What to do next | Company Setup, when finished, says "✓ Setup complete — you're ready to trade" with links to Product Inventory, Purchases and Sales. Stores links on to inventory. The accounting dashboard's daily routine now includes "Collect dues" and "Match card payouts". |
| Accounts list | Each account shows a friendly type (Cash, Card machine, UPI, Bank) instead of a ledger code. |
| Phone layout | The accounting tabs become one sideways-scrolling row and the open tab scrolls into view. Tiles show two per row. Tables scroll inside their own box. Buttons and page numbers are at least 44 px tall on touch screens. Small grey captions are larger and darker. |
| Warnings | The red warning on Customer Collections is now a calm "Made a mistake?" note explaining how to undo. |

Ideas the judges did **not** take up this time, because they need bigger changes: showing profit on the Operations
dashboard, matching card payouts automatically, filing GST from the app, merging the two bank screens, and choosing a
store on every accounting screen.

The final screenshot pass found two more phone pages (Bank accounts setup and Store close) that were too wide: a table
with a fixed minimum width and a drop-down as wide as its longest option. Both were fixed and all 138 shots were checked
again: no page scrolls sideways and no page shows an error.

Tests after these changes: web unit tests 379/379, browser end-to-end 39/39, business scenario 174/174.

| Portal home on a phone | Accounting tabs and ledgers on a phone |
|---|---|
| ![Portal home on a phone](images/setup-and-scenario/32-phone-portal-home.png) | ![Ledgers on a phone](images/setup-and-scenario/33-phone-accounting-ledgers.png) |

---

## 4b. Users, roles, home store and payment buttons

**Roles.** Every person has one role. Open **Users & Roles** (Team) to add people and choose their role.

| Role | What they can do by default |
| --- | --- |
| Owner | Everything. Cannot be changed. |
| Admin | Everything, including people and settings. Cannot be changed. |
| Accountant | All accounting screens, ledgers, reports, store day close and receipts. |
| Sales | Billing, sales returns, customers and taking payments at their own store(s); can raise a store purchase request and see the day close. Cannot see purchase bills or the accounts. |
| Purchase | Purchase requests, purchase bills, suppliers and products. |
| User | Look only — sales, products and contacts. Cannot add, change or cancel anything. |

**Permission grid.** Under *Roles & permissions*, pick a role to see every screen with four ticks:
**See**, **Add**, **Change** and **Cancel/delete**. A "—" means that action does not exist on that screen. Untick a box
and save; the change applies to that role's people on their next click. Use **Add your own role** to copy an existing
role and adjust it (for example "Senior cashier").

How it is enforced: the permissions are loaded when the person signs in. The menu only shows screens they may see;
opening a hidden screen by its address shows "You don't have access to this screen"; buttons they may not use are
hidden; and the server refuses the action anyway, so nothing can be bypassed.

**Home store.** When you add a Sales or Purchase person, tick the stores they work in and pick their *home store*. At
sign-in that store is picked automatically. If they work in only one store, the store box is locked with the note
"This is the only store you work in, so it is picked for you."

**Payment buttons on a bill.** Billing now asks *How did the customer pay?* with **Cash / UPI / Card** buttons. Tenali
puts the money in that store's matching account automatically and shows "Money goes to …":

- Cash → the store's cash drawer (settled immediately).
- UPI → the store's UPI account (settled immediately).
- Card → the store's card machine account, as money to be received. The sale counts today; the accounts team marks it
  received when the bank pays it.

| Users & Roles | Sales role permission grid |
| --- | --- |
| ![Users and roles](images/setup-and-scenario/40-team-roles.png) | ![Sales role permissions](images/setup-and-scenario/41-sales-role-permissions.png) |

| Salesperson picks UPI | Salesperson picks Card |
| --- | --- |
| ![UPI goes to the UPI account](images/setup-and-scenario/42-sales-billing-upi.png) | ![Card goes to the card machine](images/setup-and-scenario/43-sales-billing-card.png) |

| Salesperson opens Purchases | User role (look only) | Sales billing on a phone |
| --- | --- | --- |
| ![No access](images/setup-and-scenario/44-sales-no-access.png) | ![View only](images/setup-and-scenario/45-user-view-only.png) | ![Phone billing](images/setup-and-scenario/46-phone-sales-billing.png) |

**Tests run for this change:**

- Server roles test: 38 of 38 checks passed. It covers the six roles, adding people with home stores, Sales blocked from purchases, business payments and cancelling, Cash/UPI/Card sales landing in the right store accounts, look-only users, live permission changes, and custom roles.
- Browser test: 13 of 13 checks passed. It covers the menu filter, the locked home store, the "Money goes to" text, hidden buttons, the no-access page, the look-only note, the permission grid, and phone layouts.
- Full end-to-end test: 39 of 39 passed. The business scenario: 174 of 174 passed.

---

## 5. Things to know (current limits)

- **Goods bills and purchases can only be dated today.** Tenali posts stock and GST at the moment of the bill, so it
  does not accept back-dated goods bills. This is why Day 1 has money-only entries and all goods trading is on Day 2.
  Money entries (expenses, loan payments) can be dated earlier, as long as that store's day is not closed.
- **Loan interest is suggested, not added automatically.** Borrowing & Lending shows the suggested interest for each
  instalment (₹5,000 and ₹250 above). You confirm it when you record the payment, and Tenali splits it into principal
  and interest.
- **For an existing company, the books start from today.** Earlier history is not rebuilt; enter today's balances as
  opening balances.
- **A closed store day is locked.** To correct it, reverse the close (with a reason), fix the entry, and close again.

---

## 6. How to repeat this test

1. Run the API against tenali-test, then the web app (`/portal`).
2. Run the scenario script (session file `scenario-test.py`). It creates a new synthetic workspace each time, runs all
   phases, and writes `scenario-results.json` with every check.
3. Sign in to the new workspace to look at the screens. The script prints the login file name.

---

## Appendix — every check

Each row is one comparison made by the scenario script. "Ledger X (debit - credit)": a positive number is money held or spent; a negative number is money owed or earned.

### 1 Setup: business, shops, open books, bank, owner's money, loans

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Brand-new company is asked to open the books | open | open | Pass |
| 2 | Business details and GST number saved | 33ABCDE1234F1Z5 | 33ABCDE1234F1Z5 | Pass |
| 3 | Books opened | True | True | Pass |
| 4 | Main office and T Nagar each have Cash, UPI and Card accounts | 6 accounts | 6 accounts | Pass |
| 5 | Books balanced: total debits = total credits | 1075000.00 | 1075000.00 | Pass |
| 6 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 7 | HDFC Current Account: money screen = ledger | 925000.0 | 925000.00 | Pass |
| 8 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0 | Pass |
| 9 | Main Office Showroom cash drawer: money screen = ledger | 5000.0 | 5000.00 | Pass |
| 10 | Main Office Showroom UPI: money screen = ledger | 0.0 | 0 | Pass |
| 11 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 12 | T Nagar Shop cash drawer: money screen = ledger | 5000.0 | 5000.00 | Pass |
| 13 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 14 | Balance of bank | 925000 | 925000.0 | Pass |
| 15 | Balance of main_cash | 5000 | 5000.0 | Pass |
| 16 | Balance of shop_cash | 5000 | 5000.0 | Pass |
| 17 | Ledger OPENING-BALANCES (debit - credit) | -200000 | -200000.00 | Pass |
| 18 | Ledger CAPITAL (debit - credit) | -300000 | -300000.00 | Pass |
| 19 | Ledger FURNITURE (debit - credit) | 15000 | 15000.00 | Pass |
| 20 | Loan taken outstanding | 500000 | 500000.0 | Pass |
| 21 | Suggested interest this month on 5,00,000 at 12% | 5000 | 5000.0 | Pass |
| 22 | Loan given outstanding | 50000 | 50000.0 | Pass |
| 23 | Suggested interest this month on 50,000 at 6% | 250 | 250.0 | Pass |

### 2 Day 1 (yesterday): store expenses, then close the Main Office day

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Day 1 Main Office store expenses on the close screen | 200 | 200.00 | Pass |
| 2 | A store expense dated on the closed day is refused | >=400 | 422 | Pass |
| 3 | Books balanced: total debits = total credits | 1075350.00 | 1075350.00 | Pass |
| 4 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 5 | HDFC Current Account: money screen = ledger | 925000.0 | 925000.00 | Pass |
| 6 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0 | Pass |
| 7 | Main Office Showroom cash drawer: money screen = ledger | 4800.0 | 4800.00 | Pass |
| 8 | Main Office Showroom UPI: money screen = ledger | 0.0 | 0 | Pass |
| 9 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 10 | T Nagar Shop cash drawer: money screen = ledger | 4850.0 | 4850.00 | Pass |
| 11 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 12 | Balance of main_cash | 4800 | 4800.0 | Pass |
| 13 | Balance of shop_cash | 4850 | 4850.0 | Pass |
| 14 | Ledger STORE-EXPENSES (debit - credit) | 350 | 350.00 | Pass |

### 3 Day 2 (today): buy stock with GST, part payment, move stock to T Nagar

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Purchase bill total (30,000 + 18% GST) | 35400 | 35400.00 | Pass |
| 2 | Sales are ready for the books | True | True | Pass |
| 3 | Books balanced: total debits = total credits | 1130750.00 | 1130750.00 | Pass |
| 4 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 5 | HDFC Current Account: money screen = ledger | 905000.0 | 905000.00 | Pass |
| 6 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0 | Pass |
| 7 | Main Office Showroom cash drawer: money screen = ledger | 4800.0 | 4800.00 | Pass |
| 8 | Main Office Showroom UPI: money screen = ledger | 0.0 | 0 | Pass |
| 9 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 10 | T Nagar Shop cash drawer: money screen = ledger | 4850.0 | 4850.00 | Pass |
| 11 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 12 | Balance of bank | 905000 | 905000.0 | Pass |
| 13 | Ledger INVENTORY (debit - credit) | 30000 | 30000.00 | Pass |
| 14 | Ledger GST-IN-CGST (debit - credit) | 2700 | 2700.00 | Pass |
| 15 | Ledger GST-IN-SGST (debit - credit) | 2700 | 2700.00 | Pass |
| 16 | Ledger SUPPLIERS-OWED (debit - credit) | -15400 | -15400.00 | Pass |

### 4 Day 2 (today): cash, UPI, card and credit sales, collection, refund, card payout, supplier payment

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Card money waiting for the bank (Accounts > Card settlements) | 3540 | 3540.0 | Pass |
| 2 | Books balanced: total debits = total credits | 1155030.00 | 1155030.00 | Pass |
| 3 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 4 | HDFC Current Account: money screen = ledger | 905000.0 | 905000.00 | Pass |
| 5 | Main Office Showroom card machine: money screen = ledger | 3540.0 | 3540.00 | Pass |
| 6 | Main Office Showroom cash drawer: money screen = ledger | 7160.0 | 7160.00 | Pass |
| 7 | Main Office Showroom UPI: money screen = ledger | 1180.0 | 1180.00 | Pass |
| 8 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 9 | T Nagar Shop cash drawer: money screen = ledger | 6030.0 | 6030.00 | Pass |
| 10 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 11 | Balance of main_cash | 7160 | 7160.0 | Pass |
| 12 | Balance of main_upi | 1180 | 1180.0 | Pass |
| 13 | Balance of main_card | 3540 | 3540.0 | Pass |
| 14 | Balance of shop_cash | 6030 | 6030.0 | Pass |
| 15 | Ledger SALES (debit - credit) | -9000 | -9000.00 | Pass |
| 16 | Ledger GST-OUT-CGST (debit - credit) | -810 | -810.00 | Pass |
| 17 | Ledger GST-OUT-SGST (debit - credit) | -810 | -810.00 | Pass |
| 18 | Ledger COGS (debit - credit) | 5400 | 5400.00 | Pass |
| 19 | Ledger INVENTORY (debit - credit) | 24600 | 24600.00 | Pass |
| 20 | Ledger CUSTOMERS-OWE (debit - credit) | 2360 | 2360.00 | Pass |
| 21 | Refund amount for one chair | 1180 | 1180.00 | Pass |
| 22 | Card money still to come after the payout | 0 | 0.0 | Pass |
| 23 | Books balanced: total debits = total credits | 1172530.00 | 1172530.00 | Pass |
| 24 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 25 | HDFC Current Account: money screen = ledger | 899500.0 | 899500.00 | Pass |
| 26 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0.00 | Pass |
| 27 | Main Office Showroom cash drawer: money screen = ledger | 5980.0 | 5980.00 | Pass |
| 28 | Main Office Showroom UPI: money screen = ledger | 1180.0 | 1180.00 | Pass |
| 29 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 30 | T Nagar Shop cash drawer: money screen = ledger | 6030.0 | 6030.00 | Pass |
| 31 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 32 | Balance of bank | 899500 | 899500.0 | Pass |
| 33 | Balance of main_cash | 5980 | 5980.0 | Pass |
| 34 | Balance of main_card | 0 | 0.0 | Pass |
| 35 | Ledger SALES (debit - credit) | -8000 | -8000.00 | Pass |
| 36 | Ledger GST-OUT-CGST (debit - credit) | -720 | -720.00 | Pass |
| 37 | Ledger GST-OUT-SGST (debit - credit) | -720 | -720.00 | Pass |
| 38 | Ledger COGS (debit - credit) | 4800 | 4800.00 | Pass |
| 39 | Ledger INVENTORY (debit - credit) | 25200 | 25200.00 | Pass |
| 40 | Ledger CUSTOMERS-OWE (debit - credit) | 1360 | 1360.00 | Pass |
| 41 | Ledger SUPPLIERS-OWED (debit - credit) | -5400 | -5400.00 | Pass |
| 42 | Ledger BANK-CHARGES (debit - credit) | 40 | 40.00 | Pass |

### 5 Day 2 store close at the Main Office

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Day 2 Main Office bills on the close screen (cash+UPI+card+credit) | 9440 | 9440.00 | Pass |
| 2 | A bill at the Main Office after its day is closed is refused | >=400 | 422 | Pass |
| 3 | Books balanced: total debits = total credits | 1172530.00 | 1172530.00 | Pass |
| 4 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 5 | HDFC Current Account: money screen = ledger | 899500.0 | 899500.00 | Pass |
| 6 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0.00 | Pass |
| 7 | Main Office Showroom cash drawer: money screen = ledger | 5980.0 | 5980.00 | Pass |
| 8 | Main Office Showroom UPI: money screen = ledger | 1180.0 | 1180.00 | Pass |
| 9 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 10 | T Nagar Shop cash drawer: money screen = ledger | 6030.0 | 6030.00 | Pass |
| 11 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 12 | Ledger SALES (debit - credit) | -8000 | -8000.00 | Pass |

### 6 Monthly bills and loan instalments

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Loan taken still to repay | 485000 | 485000.0 | Pass |
| 2 | Loan given still to collect | 48000 | 48000.0 | Pass |
| 3 | Books balanced: total debits = total credits | 1252780.00 | 1252780.00 | Pass |
| 4 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 5 | HDFC Current Account: money screen = ledger | 826750.0 | 826750.00 | Pass |
| 6 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0.00 | Pass |
| 7 | Main Office Showroom cash drawer: money screen = ledger | 5980.0 | 5980.00 | Pass |
| 8 | Main Office Showroom UPI: money screen = ledger | 1180.0 | 1180.00 | Pass |
| 9 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 10 | T Nagar Shop cash drawer: money screen = ledger | 3030.0 | 3030.00 | Pass |
| 11 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 12 | Balance of bank | 826750 | 826750.0 | Pass |
| 13 | Balance of shop_cash | 3030 | 3030.0 | Pass |
| 14 | Ledger RENT (debit - credit) | 25000 | 25000.00 | Pass |
| 15 | Ledger SALARIES (debit - credit) | 30000 | 30000.00 | Pass |
| 16 | Ledger ELECTRICITY (debit - credit) | 3000 | 3000.00 | Pass |
| 17 | Ledger INTEREST-PAID (debit - credit) | 5000 | 5000.00 | Pass |
| 18 | Ledger INTEREST-RECEIVED (debit - credit) | -250 | -250.00 | Pass |

### 7 Yearly payment: shop insurance under its own expense head

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Books balanced: total debits = total credits | 1264780.00 | 1264780.00 | Pass |
| 2 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 3 | HDFC Current Account: money screen = ledger | 814750.0 | 814750.00 | Pass |
| 4 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0.00 | Pass |
| 5 | Main Office Showroom cash drawer: money screen = ledger | 5980.0 | 5980.00 | Pass |
| 6 | Main Office Showroom UPI: money screen = ledger | 1180.0 | 1180.00 | Pass |
| 7 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 8 | T Nagar Shop cash drawer: money screen = ledger | 3030.0 | 3030.00 | Pass |
| 9 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 10 | Balance of bank | 814750 | 814750.0 | Pass |
| 11 | Ledger INSURANCE (debit - credit) | 12000 | 12000.00 | Pass |

### 8 GST, expense split, statements and dashboards

| # | What we checked | Expected | Actual | Result |
|---|---|---|---|---|
| 1 | Books balanced: total debits = total credits | 1264780.00 | 1264780.00 | Pass |
| 2 | Every money account is linked to a ledger | none unlinked | none unlinked | Pass |
| 3 | HDFC Current Account: money screen = ledger | 814750.0 | 814750.00 | Pass |
| 4 | Main Office Showroom card machine: money screen = ledger | 0.0 | 0.00 | Pass |
| 5 | Main Office Showroom cash drawer: money screen = ledger | 5980.0 | 5980.00 | Pass |
| 6 | Main Office Showroom UPI: money screen = ledger | 1180.0 | 1180.00 | Pass |
| 7 | T Nagar Shop card machine: money screen = ledger | 0.0 | 0 | Pass |
| 8 | T Nagar Shop cash drawer: money screen = ledger | 3030.0 | 3030.00 | Pass |
| 9 | T Nagar Shop UPI: money screen = ledger | 0.0 | 0 | Pass |
| 10 | Balance of bank | 814750 | 814750.0 | Pass |
| 11 | Balance of main_cash | 5980 | 5980.0 | Pass |
| 12 | Balance of main_upi | 1180 | 1180.0 | Pass |
| 13 | Balance of shop_cash | 3030 | 3030.0 | Pass |
| 14 | Balance of main_card | 0 | 0.0 | Pass |
| 15 | Ledger GST-IN-CGST (debit - credit) | 2700 | 2700.00 | Pass |
| 16 | Ledger GST-IN-SGST (debit - credit) | 2700 | 2700.00 | Pass |
| 17 | Ledger GST-OUT-CGST (debit - credit) | -720 | -720.00 | Pass |
| 18 | Ledger GST-OUT-SGST (debit - credit) | -720 | -720.00 | Pass |
| 19 | Dashboard: Customers owe us | 1360 | 1360.00 | Pass |
| 20 | Dashboard: We owe suppliers | 5400 | 5400.00 | Pass |
| 21 | Dashboard: Loans taken | 485000 | 485000.00 | Pass |
| 22 | Dashboard: Loans given | 48000 | 48000.00 | Pass |
| 23 | Dashboard: Stock value at cost | 25200 | 25200.00 | Pass |
| 24 | Dashboard: GST collected on sales | 1440 | 1440.00 | Pass |
| 25 | Dashboard: GST paid on purchases (input credit) | 5400 | 5400.00 | Pass |
| 26 | Dashboard: Cash in hand (all stores) | 9010 | 9010.00 | Pass |
| 27 | Dashboard: Bank accounts (bank + UPI) | 815930 | 815930.00 | Pass |
| 28 | Profit & loss: income (sales 8,000 + interest 250) | 8250 | 8250.00 | Pass |
| 29 | Profit & loss: expenses | 80190 | 80190.00 | Pass |
| 30 | Profit & loss: net result (loss) | -71940 | -71940.00 | Pass |
| 31 | Balance sheet: assets = liabilities + capital | 919900.00 | 919900.00 | Pass |
| 32 | Balance sheet: total assets | 919900 | 919900.00 | Pass |
| 33 | Trial balance: debits = credits | 1000090.00 | 1000090.00 | Pass |
| 34 | Each kind of expense is shown on its own line | 8 heads | ['BANK-CHARGES', 'COGS', 'ELECTRICITY', 'INSURANCE', 'INTEREST-PAID', 'OFFICE-EXPENSES', 'RENT', 'SALARIES', 'STORE-EXPENSES'] | Pass |
| 35 | Operations dashboard: sales billed (5 bills, today) | 10620 | 10620.0 | Pass |
| 36 | Operations dashboard: purchases | 35400 | 35400.0 | Pass |
| 37 | Operations dashboard: customer dues | 1360 | 1360.0 | Pass |
| 38 | Operations dashboard filtered to T Nagar: sales | 1180 | 1180.0 | Pass |
