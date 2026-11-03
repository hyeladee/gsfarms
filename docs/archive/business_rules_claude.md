# Business Rules — V1 (Organized by App)

## 0. Purpose & Approach

This is the same V1 business logic from the original spreadsheet-derived rules doc, reorganized around the actual app boundaries the codebase will use:

```
web      — all UI (templates/views), no business logic of its own
users    — all auth (Django's User model, identity, permissions)
farm     — batches + inventory (bird movements), mortality, quarantine
sales    — customers stay in crm; sales/sale items/payments live here
crm      — customers
finance  — financial accounts, financial transactions, expenses, transfers
audit    — audit logging
```

Native Django throughout — no DRF. Every app that mutates data exposes a `services/` layer. Views (in `web`, or a future `api` app) are thin routers that call services and render/return. No app writes to another app's models directly except through that app's service functions.

```
View (web or future api)
   ↓
Service (owning app)
   ↓
Models / Query Layer (owning app)
   ↓
Database
```

The system models real business **events**, not spreadsheet columns. The spreadsheet is a reference for requirements, not a schema.

---

## 1. Cross-Cutting Architectural Principles

These apply to every app, not just one.

### 1.1 One source of truth
PostgreSQL-backed Django models are the only authority for business data. The UI (`web`) must never be trusted to determine: prices, totals, customer balances, inventory quantities, payment status, financial balances, or permissions. The server computes all of these.

### 1.2 Events, not counters
State changes are represented as records created by services — not by mutating summary fields in place.

- A sale → sale record(s) + inventory movement(s)
- A mortality → mortality record + stock-reducing movement
- A quarantine → quarantine record + reduced sellable stock (not reduced live stock)
- A payment → payment record + financial transaction
- An expense → expense record + financial transaction

### 1.3 Derive, don't store
Do **not** independently persist:
- customer total purchases / total paid / outstanding balance
- sale subtotal / total paid / outstanding balance / payment status
- batch live / quarantined / available quantity
- mortality rate

These are computed from underlying records unless a specific, later performance need justifies caching. If caching is added, it's denormalization of a derived value — not a new source of truth.

### 1.4 Never destructively delete posted records
Posted records get cancelled, voided, or reversed — never hard-deleted. Applies to: `Sale`, `Payment`, `FinancialTransaction`, `InventoryMovement`, `MortalityRecord`, `QuarantineRecord`, `Expense`. Corrections are compensating entries (e.g. `+100` mistake corrected with `-100` then `+95`), never silent edits to history.

### 1.5 Atomicity
Every multi-step business operation runs inside `transaction.atomic()`. If any required step fails, everything rolls back. Applies to sale creation, mortality recording, payment recording, transfers, expense recording — anything that touches more than one model.

### 1.6 Attribution
Every business-changing action is attributable to the authenticated user (`created_by` / `received_by` fields). User records are `PROTECT`ed against deletion while historical records reference them.

### 1.7 Concurrency safety
Inventory availability checks + consumption must happen inside one transaction with row-level locking (`select_for_update()` or equivalent), so two simultaneous sales can't both succeed against stock that only covers one of them.

---

## 2. `users` app — Identity & Auth

Owns Django's built-in `User` model (or a thin extension of it) and nothing else. Every other app has a `created_by` / `received_by` FK into this app, using `on_delete=PROTECT` (or equivalent) so historical records can't be orphaned by a user deletion.

**Responsibilities:**
- Authentication (login/logout/session or token as needed)
- Permission checks (used by services in other apps, not by views directly)

**Does not own:** customers (that's `crm` — a User is staff/internal, a Customer is external, and V1 does not merge these two concepts, though a future `User ← Customer` link is anticipated, see §7.3).

---

## 3. `crm` app — Customers

**Model:** `Customer`

**Fields:** name, phone, email, address, notes, created/updated timestamps.

**Relationship:** `Customer 1 ─── N Sale` (the `Sale` model itself lives in `sales`, but the FK points here).

**Derived, not stored, on Customer:**
- Total purchases = `SUM(customer's sale totals)`
- Total paid = `SUM(customer's payments)`
- Outstanding balance = total purchases − total paid

A customer's balance is never manually entered — always computed at read time from `sales`/`finance` records via the CRM service layer (which queries across apps through those apps' public service/query functions, not raw ORM joins from `crm`).

**Forward compatibility:** A customer can exist with no online-store login. When online accounts arrive, they must link to an *existing* customer wherever identity can be established, rather than creating a duplicate.

---

## 4. `farm` app — Product, Batch, and Inventory (Bird Movements)

This is the largest app. It owns the physical/production side of the business: what's being sold, which population it came from, and every event that changes how many birds are available.

> **Inventory, defined:** Inventory here is not a static count. It's a *ledger of bird movements* — every addition (new stock) or removal (sale, mortality, adjustment) is its own event. "How many are available right now" is a derived read, never a field you write to directly.

### 4.1 `Product`
Represents something the business sells (e.g. Broiler Chicken, Eggs, Spent Layers).

- `Product 1 ─── N Batch`
- Not deletable while historical records depend on it — use an `active` flag instead.
- `sku` is unique.
- Final sale price is always determined server-side, by `farm` (or `sales`) service logic — never trusted from the browser.

### 4.2 `Batch`
Represents one physical production population.

- `Batch ─── 1 Product`
- Fields: unique `code`, product, start date, initial quantity, status, notes.
- Suggested statuses: `PLANNED`, `ACTIVE`, `COMPLETED`, `CANCELLED`.
- `code` is unique; historical batches are never deleted.

### 4.3 `InventoryMovement` — the bird-movement ledger
Every change to a batch's bird count is a signed movement record, not a mutation of a running total.

- Belongs to exactly one `Batch`.
- **Movement types (V1):** `INITIAL`, `SALE`, `MORTALITY`, `ADJUSTMENT`.
- Fields: batch, quantity (signed: `+1000`, `-20`, `-7`, `+5`), movement type, reference, notes, `created_by`, `created_at`.
- Positive = stock increase (e.g. new birds arriving). Negative = stock decrease (sale, death, correction).
- Immutable after posting — corrections happen via a compensating reversal movement, never an edit to the original quantity.
- Every movement is attributable to a user.
- No application code creates `InventoryMovement` rows directly (see §4.7) — only through `farm` service functions like `record_initial_stock()`, `record_sale_stock()`, `record_mortality()`, `record_adjustment()`.

**Live quantity (derived):**
```
live_quantity = SUM(all InventoryMovement.quantity for the batch)
```
Example: `+1000` initial, `-7` mortality, `-20` sale, `-3` adjustment → live = `970`.

### 4.4 `MortalityRecord`
Represents actual physical loss of birds — a *cause* that the `farm` service layer turns into a movement.

- Fields: batch, quantity, date, optional cause, notes, `created_by`, `created_at`.
- Recording mortality (single atomic service operation, `farm.services.mortality.record_mortality()`):
  1. Validate quantity ≤ current live stock.
  2. Create the `MortalityRecord`.
  3. Create a matching negative `InventoryMovement` (type `MORTALITY`).
  4. Create an `AuditLog` entry (via `audit` service — see §6).
- Invariants: mortality quantity must be `> 0`; mortality can never exceed current live stock (e.g. live = 50 → recording 51 is rejected).

### 4.5 `QuarantineRecord`
Represents birds that are alive but temporarily unavailable for sale. **Quarantine never touches live stock — it only reduces sellable/available stock.**

- Fields: batch, quantity, start date, end date, reason, status, notes, `created_by`, `created_at`.
- Statuses (V1): `ACTIVE`, `RELEASED`.
- **Creating quarantine:**
  - Requested quantity must not exceed *current available* stock (live − already-quarantined).
    - Example: live = 1000, already quarantined = 50 → available = 950. Requesting 951 is rejected.
  - Does **not** create a mortality movement.
  - Does **not** reduce live quantity.
  - **Does** reduce available/sellable quantity.
- **Releasing quarantine:**
  - Release quantity must not exceed the currently *active* quarantined quantity (e.g. active = 30 → releasing 10 is fine, leaving 20 active; releasing 31 is rejected).
  - Increases available-for-sale quantity.
  - Does **not** create new live stock — those birds were already counted as live; quarantine only ever adjusted the *available* figure.

### 4.6 Batch Stock Calculations (all derived)
```
live_quantity      = SUM(InventoryMovement.quantity) for the batch
quarantined_qty    = SUM(active QuarantineRecord.quantity) for the batch
available_quantity = live_quantity - quarantined_qty
```
`available_quantity` must never go negative — every consuming operation (sale, quarantine creation) validates against it first.

Worked example (from the original spec, preserved for the "V1 completion test," see §9):
```
Batch of 1,000 birds created → InventoryMovement +1000 (INITIAL)
Quarantine 20                 → available = 980 (live still 1000)
Mortality of 5                → live = 995, available = 975
Sale of 100                   → live = 895, available = 875
```

### 4.7 Direct Mutation Rule
Application code must never call `InventoryMovement.objects.create(...)` (or equivalent direct writes to `MortalityRecord`/`QuarantineRecord`) from outside `farm.services`. All stock-changing actions go through named service entry points:
```
farm/services/
    batches.py        # batch lifecycle
    mortality.py       # record_mortality()
    quarantine.py       # create_quarantine(), release_quarantine()
    stock.py             # record_initial_stock(), record_adjustment()
    availability.py       # live/quarantined/available read helpers
```
This is what makes `farm` the sole authority over bird movements — `sales` doesn't touch `InventoryMovement` directly either; it calls into `farm.services` (see §5.4).

### 4.8 Explicitly excluded from V1
Health tracking (symptoms, treatments, diagnoses, medication) is out of scope for V1. Only mortality and quarantine are tracked. Health can be added later as a new concern layered on top of the same batch/inventory architecture, without redesigning it.

---

## 5. `sales` app — Sale, SaleItem, Payment

Everything about a transaction with a customer, from draft to paid.

### 5.1 `Sale`
- Belongs to exactly one `Customer` (FK into `crm`): `Customer 1 ─── N Sale`.
- Fields: sale number, customer, date, channel, status, discount, notes, `created_by`, timestamps.
- Channels (V1, extensible): `DIRECT`, `PHONE`, `WHATSAPP`, `ONLINE` (the `ONLINE` value exists now so the future online store doesn't require a schema change — see §8.1).
- **Sale status** (lifecycle) is separate from **payment status** (derived from money). Sale status values: `DRAFT`, `CONFIRMED`, `CANCELLED`. Do **not** use `PAID`/`PARTIAL`/`UNPAID` as the sale's core status — those describe payment state, computed separately (§5.6).

### 5.2 `SaleItem`
- Fields: sale, product, batch, quantity, unit price, line total.
- `line_total = quantity × unit_price`, calculated and validated server-side (the frontend may *display* a proposed total, but Django computes the authoritative one).
- `quantity > 0`; `unit_price >= 0`.
- **Product/Batch consistency rule:** the batch referenced must belong to the same product as the sale item (e.g. Product = Eggs with Batch = Broiler Batch is invalid and must be rejected).

### 5.3 Sale Confirmation (`sales.services.confirm_sale()`)
A sale cannot be confirmed if: it has no items; any item has an invalid quantity; an item's product/batch pairing is invalid; there's insufficient available inventory; required customer info is missing; or any other business constraint is violated.

Confirmation sequence (atomic):
1. Validate all items.
2. Validate available inventory (via `farm.services.availability`).
3. Create/confirm the sale.
4. Create the required inventory movements (via `farm.services.stock.record_sale_stock()` — `sales` never writes `InventoryMovement` rows itself).
5. Create an audit record (via `audit`).

### 5.4 Sale ↔ Inventory Rule
A confirmed sale reduces **available** stock by consuming live stock — it must never draw from quarantined stock. If requested quantity > available quantity, reject.
```
Example: live=100, quarantine=10, available=90
Sell 20 → live=80, quarantine=10, available=70
```

### 5.5 `Payment`
- Belongs to a `Sale`.
- Fields: sale, amount, payment method, reference, paid timestamp, notes, `received_by`, `created_at`.
- `amount > 0`; amount must not exceed the sale's *current* outstanding balance (V1 rejects overpayment — no customer credit/wallet concept yet).
- Recording a payment (`sales.services.record_payment()`, atomic): creates the `Payment` **and** a corresponding `FinancialTransaction(IN)` in `finance`, **and** an audit entry — all three or none.

### 5.6 Derived Financial Calculations (Sale)
```
subtotal            = SUM(SaleItem.line_total)
total               = subtotal - discount
amount_paid         = SUM(Payment.amount) for the sale
outstanding_balance = total - amount_paid

payment_status:
  amount_paid == 0                          → UNPAID
  0 < amount_paid < total                   → PARTIAL
  amount_paid >= total                      → PAID   (== total, since V1 rejects overpayment)
```
All monetary values use `Decimal`, never floats.

### 5.7 Revenue vs. cash received (conceptual, enforced in reporting, not schema)
Revenue is recognized at the sale total, regardless of how much cash has actually come in. Example: sale = ₦100,000, paid today = ₦40,000 → revenue = ₦100,000, cash received = ₦40,000, outstanding = ₦60,000. Reporting keeps these as separate figures — see `finance` (§6.5) and `sales` reports don't conflate them either.

---

## 6. `finance` app — Accounts, Transactions, Expenses, Transfers

Deliberately **not** a full accounting/general-ledger system in V1 — it exists to make real money movement visible and auditable from day one.

### 6.1 `FinancialAccount`
Represents a place where business money is held (Cash, Bank, POS).
- Fields: name, account type, opening balance, active status, timestamps.
- Account types (V1): `CASH`, `BANK`, `POS`.
- Never deleted once referenced by historical transactions — deactivate instead.
- **Balance is derived, not stored:**
  ```
  current_balance = opening_balance + SUM(IN transactions) - SUM(OUT transactions)
  ```

### 6.2 `FinancialTransaction`
Records actual money movement (customer payment, expense payment, deposit, withdrawal, transfer leg).
- Fields: account, transaction type, amount, date, reference, description, source/reference info, `created_by`, `created_at`.
- `amount > 0`; direction is explicit — `IN` or `OUT`.

### 6.3 Linkage rules (all atomic, all via `finance.services`)
- **Payment → Finance:** recording a customer payment creates `Payment` (in `sales`) + `FinancialTransaction(IN)` (in `finance`) + `AuditLog` together. Example: sale = ₦100,000, customer pays ₦40,000 by bank transfer → `Payment` ₦40,000, `FinancialTransaction` BANK `+₦40,000`.
- **Expense → Finance:** an `Expense` (date, description, category, amount, optional batch, account, notes, `created_by`, timestamps) creates `Expense` + `FinancialTransaction(OUT)` + `AuditLog` together. Example: feed expense ₦50,000 → `Expense` ₦50,000, `FinancialTransaction` BANK `-₦50,000`.
- **Expense categories** use a controlled model/choices, not free text (e.g. Feed, Transportation, Health, Utilities, Consumables, Rent, Wages, Other) — expandable later.

### 6.4 Transfers
Moving money between two of the business's own accounts (e.g. Bank → Cash, ₦50,000) is **not** revenue or an expense — this distinction is critical.
- Produces two linked movements under one transfer reference: source account `-amount`, destination account `+amount`.
- Both legs + the transfer record are created atomically.

### 6.5 Revenue/Cash/Profit — kept conceptually distinct in reporting
- **Revenue** ≠ **cash received** (§5.7).
- **Profit** ≠ `cash received − cash spent`; profit derives from business revenue and costs, not raw cash flow. V1 reporting keeps these separate: sales revenue, expenses, profit, cash received, cash spent, net cash movement. A proper accrual/general-ledger system is a later concern, not a V1 redesign trigger.

---

## 7. `audit` app — AuditLog

### 7.1 What triggers an audit entry
Every important state-changing operation across every app: `CREATE`, `UPDATE`, `DELETE`, `CONFIRM`, `CANCEL`, `VOID`, `REVERSE`. Concretely: customer create/update, product create/update, batch create/update, mortality, quarantine (create & release), inventory adjustment, sale create/confirm/cancel, payment, expense, financial transaction, transfer.

### 7.2 `AuditLog` fields
user, action, entity type, entity ID, timestamp, changed values (where applicable). Example diff payload for an update:
```json
{
  "phone": {
    "from": "08000000000",
    "to": "08100000000"
  }
}
```

### 7.3 Rules
Append-only. Never casually edited or deleted. Every other app's services call into `audit.services` at the end of their atomic block — `audit` itself has no dependency on any other app's models beyond generic entity type/ID references, so it can be called from anywhere without circular imports.

---

## 8. Cross-App Concerns

### 8.1 Deletion policy (applies across `sales`, `farm`, `finance`)
Never hard-delete once part of business history: `Sale`, `Payment`, `FinancialTransaction`, `InventoryMovement`, `MortalityRecord`, `QuarantineRecord`, `Expense`. Use `CANCELLED` / `VOIDED` / `REVERSED` status values instead.

### 8.2 Correction policy
Incorrect historical data is corrected with a compensating entry, not an invisible edit. Example: a mistaken `+100` inventory movement is corrected with a `-100` reversal, then the correct `+95` — never by editing the original row. This applies uniformly to `farm` movements and `finance` transactions.

### 8.3 Service layer & routing (ties back to §0)
```
farm/services/     batches.py, mortality.py, quarantine.py, stock.py, availability.py
sales/services/    create_sale.py, confirm_sale.py, cancel_sale.py, record_payment.py
finance/services/  record_expense.py, record_transfer.py, record_financial_transaction.py
crm/services/      customer read/derive helpers (totals, balance)
audit/services/     log_action() — the single entry point every other app's service calls
```
Views live in `web` (and, later, a parallel `api` app) and are pure routing: parse request → call the relevant app's service → render/return. No business logic in views. This is what makes both a template-based UI and a future API/online-store surface possible without duplicating rules — they're two thin callers of the same service functions.

### 8.4 Direct model mutation rule (restated generally)
No app creates another app's "important" business records directly from arbitrary code paths. `sales` doesn't call `InventoryMovement.objects.create()`; it calls `farm.services.stock.record_sale_stock()`. `sales` doesn't call `FinancialTransaction.objects.create()`; it calls `finance.services.record_financial_transaction()`. Services are the only controlled entry points.

### 8.5 Concurrency
Any check-then-consume operation against `available_quantity` (sale confirmation, quarantine creation) must happen inside one transaction with row-level locking, so two simultaneous requests against the same limited stock can't both succeed and oversell.

### 8.6 Data integrity — must always hold
- Positive-quantity business fields are `> 0`
- Money amounts `> 0`, always `Decimal`
- `batch.code` unique; `product.sku` unique
- A sale must reference a valid customer; a confirmed sale has ≥ 1 item; sale item quantity `> 0`
- A sale item's batch must belong to that sale item's product
- `mortality <= live_stock`; `quarantine <= available_stock`; `quarantine_release <= active_quarantine`; `sale_quantity <= available_stock`
- `payment <= outstanding_balance` (V1: no overpayment)
- `financial_transaction.amount > 0`
- Account balances are always derived from transactions, never stored directly
- Transfers are never counted as revenue or expense
- Payments are not themselves financial accounts
- Posted history is never destructively deleted
- Important mutations are always attributable to a user
- Multi-record business operations are always atomic

---

## 9. V1 Completion Test (acceptance scenario)

The system is conceptually correct when this sequence works end-to-end, across `crm` → `farm` → `sales` → `finance` → `audit`:

```
Create customer (crm)
  → Create product (farm)
    → Create batch, 1,000 birds (farm)
      → Initial inventory movement +1,000 (farm)
        → Quarantine 20 (farm)                  → available = 980
          → Mortality of 5 (farm)               → live = 995, available = 975
            → Sale of 100 birds (sales)          → live = 895, available = 875, sale total = ₦450,000
              → Customer pays ₦200,000 (sales → finance)
                → Payment = ₦200,000, outstanding = ₦250,000
                  → FinancialAccount +₦200,000 (finance)
                    → Every step logged (audit)
```
At that point the system enforces real business invariants end-to-end — not just CRUD forms wired to a database.

---

## 10. Recommended Build Order

1. `users` — accounts/authentication
2. `audit` — logging foundation (needed by everything after it)
3. `crm` — Customer
4. `farm` — Product
5. `farm` — Batch
6. `farm` — InventoryMovement
7. `farm` — Mortality
8. `farm` — Quarantine
9. `sales` — Sale
10. `sales` — SaleItem
11. `sales` — Payment
12. `finance` — FinancialAccount
13. `finance` — FinancialTransaction
14. `finance` — Expense
15. `finance` — Transfers
16. Cross-app services (the glue calling across `farm`/`sales`/`finance`/`audit`)
17. Derived calculations (availability, balances, statuses)
18. Business-rule tests
19. `web` — templates/UI wired to services
20. Spreadsheet data migration + reconciliation

Core milestone chain: **Customer → Sale → Inventory → Payment → Finance → Audit**, with Batch/Mortality/Quarantine underneath Inventory.

---

## 11. Explicit Non-Goals for V1

Not building yet (architecture must not preclude them later): health records/treatments, full accounting/general ledger, taxes, payroll, online store, delivery management, customer wallets, overpayments, multi-company tenancy, microservices, Elasticsearch, complex event streaming, AI analytics.

### 11.1 Forward compatibility already designed in
- **Online store:** `Sale.channel` includes `ONLINE` from day one. The future store creates the *same* underlying records (`Customer`, `Sale`, `SaleItem`, `Payment`, `InventoryMovement`, `FinancialTransaction`) through the *same* `sales`/`farm`/`finance` services — it does not get a parallel database.
- **Inventory reservation (future):** cart → checkout → reservation → payment → confirmed sale → consumption; abandoned orders release their reservation; quarantined stock stays invisible to online customers. This is a new state in the `farm`/`sales` service flow, not a new inventory model.
- **Customer accounts (future):** `Customer` gains an optional link to a `User` (in `users`) rather than a customer being redefined as a user — preserves existing offline purchase history when a customer later signs up online.

---

## 12. V1 Reporting (all derived from transactional data — no separate reporting tables)

| Domain | Reports |
|---|---|
| `sales` | Total sales, paid sales, outstanding sales, sales by customer/product/batch |
| `crm` | Total purchases, total paid, outstanding balance, purchase history |
| `farm` | Live stock, quarantined stock, available stock, stock movements, mortality |
| `finance` | Account balance, money received, money spent, transfers, expenses |
| `farm` (batch-level) | Initial stock, current live stock, mortality, quarantine, sales |
