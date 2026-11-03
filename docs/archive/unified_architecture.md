# Farm Management System — V1 Unified Architecture

This is the single reference document for the system: business rules, data models, service-layer contracts, and app boundaries, all in one place. It supersedes the three documents it was assembled from (business rules doc, API documentation doc, architecture draft) — those should be treated as historical drafts once this is in place.

No code in this document — contracts, fields, formulas, and call sequences only, described precisely enough to implement from.

---

## 1. Overview & App Boundaries

```
web      — UI presentation, routing, templates. No business logic.
users    — Identity, authentication, permissions.
crm      — Customer relationships (leads, contact data, aggregated financial view).
farm     — Product catalog, batches, biological events (mortality, quarantine),
           and the core bird-movement ledger.
sales    — Orders (sales), line items, channels, revenue generation.
finance  — Financial accounts, payments, expenses, transfers, cash flow.
audit    — System-wide append-only compliance logging.
```

Native Django throughout — **no DRF in V1**. Every app that mutates data exposes a `services.py` (or `services/` package) module. Views are thin routers: parse the request, call exactly one service function, map the result or exception into a template context. No app writes to another app's models directly except through that app's own service functions.

```
       [HTTP Request]
              ↓
          web.views
              ↓
    [Form/input validation]
              ↓
  Service function (owning app)
              ↓
Models / Query layer (owning app)
              ↓
           Database
```

The system models real business **events** (a sale, a mortality, a payment), not spreadsheet columns or UI fields. Any originating spreadsheet or draft is a source of requirements, never a schema.

### 1.1 View Pattern (canonical shape, no code)

A view: validates HTTP-level input (types, required fields), calls one service function with plain primitives (IDs, strings, decimals, dates — never ORM objects passed across the boundary carelessly), and either redirects/renders success or catches the service's validation error and re-renders with that message. The view does **not** re-implement any check the service already performs (e.g. a view must not pre-check "is there enough stock" before calling `confirm_sale` — that check belongs to the service, and duplicating it invites drift between the two). This is deliberate: the service is the single place a rule is enforced, so the view can never be an alternate path that skips it.

---

## 2. Cross-Cutting Principles (apply to every app)

1. **One source of truth.** The database, through Django models and service functions, is the sole authority for prices, totals, balances, quantities, and payment status. The UI never computes or is trusted for any of these.
2. **Events, not counters.** State changes are new records (a movement, a payment, a transaction), never in-place mutation of a running total.
3. **Derive, don't store.** Customer balances, sale totals/status, batch stock levels, and account balances are computed at read time from underlying records, not persisted redundantly (unless a later, specific performance need justifies a cache — which would then be documented as denormalization of a derived value, not a new source of truth).
4. **No destructive deletes on posted records.** `Sale`, `Payment`, `FinancialTransaction`, `BirdMovement`, `MortalityRecord`, `QuarantineRecord`, `Expense`, `Transfer` are cancelled/voided/reversed, never hard-deleted once posted.
5. **Atomicity.** Every multi-step business operation runs inside one `transaction.atomic()` block, start to finish, including any cross-app service calls it makes and its audit call (see §2.7).
6. **Attribution.** Every mutating action carries the acting user (`created_by` / `received_by`). All such FKs use `on_delete=PROTECT` so history can never be orphaned by a user deletion.
7. **Concurrency safety.** Any check-then-consume operation against a derived stock figure (confirming a sale, creating a quarantine record) acquires a row-level lock on the batch first, inside the same transaction as the check and the write, so two simultaneous operations can't both succeed against stock that only covers one of them. This is a named, reusable service (`farm.services.acquire_batch_lock`, §5.3), not an ad hoc lock taken independently by each caller.
8. **Correction, not silent edit.** An incorrect historical entry is fixed with a compensating entry (e.g. `+5` reversing a mistaken `-5`), never by editing the original row.

### 2.7 The Atomic-Audit Rule

**Every service function that mutates data also calls `audit.services.log_event()`, and that call is inside the same `transaction.atomic()` block as the mutation — never after it, never in a separate transaction, never conditionally skipped.**

`log_event()` does not open its own transaction; it participates in whichever atomic block its caller is already inside. Because Django's `transaction.atomic()` blocks nest and roll back together, this means: if the business write fails, no audit row is created; if the audit write fails, the business write rolls back too. There is no code path where a mutation persists without its audit entry, or vice versa. This is a structural property of every mutating service in this document, not a per-function reminder — §7 (`audit`) states it once and it governs every service listed in §§3–6.

---

## 3. `users` App

*Identity, authentication, permissions, and system access profiles.*

### 3.1 Data Model

**`User`** — a custom-overridden subclass or proxy of Django's base identity model.
- Enforces an immutable relation constraint (`on_delete=PROTECT`) on every downstream transactional model that references it (Sales, Payments, MortalityRecords, etc.), so operational history can never be orphaned.

### 3.2 Services (`users/services.py`)

**`assign_user_permissions(user_id, group_id)`**
- Configures security-group membership for a user.
- Atomic + audited.

**`deactivate_user(user_id, performed_by)`**
- Disables login without deleting the account, preserving referential integrity of every historical record that points at it.
- There is no `delete_user()` service in V1 — deletion is prohibited while historical relationships exist.
- Atomic + audited.

**`audit_user_session(user_id, action_type)`**
- Tracks user interactions with non-transactional system boundaries (logins, view access) — a lighter-weight companion to full business-mutation auditing, still routed through `audit`.

### 3.3 Derived values
None — `users` computes no business figures.

---

## 4. `crm` App

*Client data, lead lifecycle, and aggregated client financial interactions.*

### 4.1 Data Model

**`Customer`**

| Field | Type | Notes |
|---|---|---|
| name | CharField | required |
| phone | CharField | — |
| email | EmailField | — |
| address | TextField | — |
| notes | TextField | — |
| user_account | ForeignKey → `users.User` | nullable, unique — links an offline customer profile to a future storefront account without duplicating data |
| created_at / updated_at | DateTimeField | auto |

Relationship: `Customer 1 ─── N Sale` (FK lives on `sales.Sale`).

### 4.2 Derived Properties (not stored)

- **`total_purchases`** = `SUM(sale.total for sale in customer's sales where status == CONFIRMED)`
- **`total_paid`** = `SUM(payment.amount for payment across the customer's sales' payments)`
- **`outstanding_balance`** = `total_purchases − total_paid`

`crm` never queries `sales`/`finance` tables directly to compute these — it calls into `sales.selectors` (§6.4), which is what keeps the "no cross-app direct model access" rule intact for reads as well as writes.

### 4.3 Services (`crm/services.py`)

**`create_customer(data, creator_user)`**
- Atomically initializes a `Customer` row from the given field data and dispatches an audit log entry in the same transaction.
- Atomic + audited.

**`update_customer(customer_id, changes, performed_by)`**
- Updates the given fields; `changes` is used to build the audit diff (`{"field": {"from": x, "to": y}}`) computed inside the same transaction as the write.
- Atomic + audited.

**`link_user_account(customer_id, user_id)`**
- Maps an existing, unauthenticated customer profile to a newly registered user account — used by the future storefront signup flow so a returning customer's offline purchase history isn't lost or duplicated.
- Preconditions: the customer has no existing `user_account` link; the user isn't already linked to a different customer.
- Atomic + audited.

There is no customer-deletion service — customers with sales history are never removed; an `active`/archived flag can be added later without changing this contract.

---

## 5. `farm` App

*Product catalog, batches, biological events (mortality, quarantine), and the core bird-movement ledger.*

This is the largest app — it owns the physical/production side of the business and is the **sole authority** over anything that changes how many birds exist or are available.

> **Inventory, defined:** not a stored count. It's a ledger of signed bird-movement events. "How many are available right now" is always a derived read, computed from the ledger plus active quarantine — never a field written to directly by anything outside `farm`'s own service layer.

### 5.1 Data Models

**`Product`**

| Field | Type | Notes |
|---|---|---|
| name | CharField | required |
| sku | CharField | unique |
| is_active | BooleanField | default true |

Hard deletion is blocked if referenced by any historical record (`on_delete=PROTECT`) — deactivate via `is_active` instead.

**`Batch`**

| Field | Type | Notes |
|---|---|---|
| code | CharField | unique |
| product | ForeignKey → `Product` | required, `PROTECT` |
| start_date | DateField | required |
| initial_quantity | PositiveIntegerField | `> 0` |
| status | Choices | `PLANNED`, `ACTIVE`, `COMPLETED`, `CANCELLED` |
| notes | TextField | — |

**`BirdMovement`** *(the ledger — this is the canonical name; earlier drafts called it `InventoryMovement`, same concept)*

| Field | Type | Notes |
|---|---|---|
| batch | ForeignKey → `Batch` | `related_name="movements"` |
| quantity | IntegerField | signed, nonzero. `+1000` initial, `-20` sale, `-5` mortality |
| type | Choices | `INITIAL`, `SALE`, `MORTALITY`, `ADJUSTMENT` |
| reference_id | PositiveIntegerField | generic/polymorphic link to the causing entity (e.g. a `SaleItem` or `MortalityRecord`) |
| notes | TextField | — |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |

No `updated_at` — rows are immutable after posting. Corrections are compensating entries (e.g. `+5` reversing a mistaken `-5`), never edits to the original row.

**`QuarantineRecord`**

| Field | Type | Notes |
|---|---|---|
| batch | ForeignKey → `Batch` | required |
| quantity | PositiveIntegerField | `> 0` |
| start_date | DateField | required |
| end_date | DateField | nullable, set on release |
| reason | TextField | — |
| status | Choices | `ACTIVE`, `RELEASED` |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |

**`MortalityRecord`**

| Field | Type | Notes |
|---|---|---|
| batch | ForeignKey → `Batch` | required |
| quantity | PositiveIntegerField | `> 0` |
| date | DateField | required |
| cause | TextField | nullable |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |

### 5.2 Derived Properties (not stored)

- **`live_quantity`** = `SUM(movement.quantity for movement in batch.movements)`
- **`quarantined_quantity`** = `SUM(record.quantity for record in batch.quarantine_records where status == ACTIVE)`
- **`available_quantity`** = `live_quantity − quarantined_quantity`
  - **Invariant: must never fall below zero.** Every caller that consumes this figure (`confirm_sale` in `sales`, `quarantine_stock` here) validates against it, under a row lock, before writing.
- **`mortality_rate`** = `SUM(mortality_record.quantity for batch) / batch.initial_quantity` — reporting only, never used in a validation path.

### 5.3 Services (`farm/services.py`)

**`post_bird_movement(batch_id, signed_qty, move_type, reference_id, user)`**
- The **sole secure gateway** for mutating flock size. No app — including `sales` — ever calls `BirdMovement.objects.create()` directly; this function is the only permitted write path, and that restriction is enforced by code convention/review, not just documentation.
- Atomic + audited.

**`acquire_batch_lock(batch_id)`**
- Executes a `select_for_update()` query on the target batch inside the caller's transaction.
- Purpose: prevents racing double-allocations or overselling under concurrent requests. Called by any service that is about to check-then-consume `available_quantity` (`confirm_sale` in `sales`, `quarantine_stock` here) — the lock, the check, and the write all happen inside one transaction so no second request can slip in between the check and the write.

**`create_batch(product_id, initial_qty, code, start_date, notes=None, performed_by)`**
- **(Atomic)** Creates the `Batch` row → calls `post_bird_movement(type=INITIAL, quantity=+initial_qty)` → logs to `audit`.

**`quarantine_stock(batch_id, qty, reason, user)`**
- **(Atomic & Locked)** Acquires the batch lock → evaluates current `available_quantity` → validates `qty <= available_quantity` → writes `QuarantineRecord(status=ACTIVE)` → logs to `audit`.
- Does **not** create a `BirdMovement` — the birds are still physically alive, just temporarily unavailable for sale. This is what keeps `live_quantity` and `available_quantity` as two genuinely distinct figures.

**`release_quarantine(quarantine_id, qty, user)`**
- **(Atomic)** Validates `qty <= active_quarantine_qty` for that record → deducts the quantity from the record or transitions it to `status=RELEASED` (and sets `end_date`) if fully released → logs to `audit`.
- Does not create a `BirdMovement` — those birds were already counted as live; release only changes the derived `available_quantity`.

**`record_mortality(batch_id, qty, date, cause=None, user)`**
- **(Atomic & Locked)** Acquires the batch lock → validates `qty > 0` and `qty <= live_quantity` → creates `MortalityRecord` → calls `post_bird_movement(type=MORTALITY, quantity=-qty, reference_id=mortality_record.id)` → logs to `audit`.

### 5.4 Explicitly excluded from V1
Health tracking (symptoms, treatments, diagnoses, medication) is out of scope. Only mortality and quarantine are tracked. This can be layered onto the same batch/movement architecture later without a redesign.

---

## 6. `sales` App

*Commercial order workflows, line-item valuation, and channels.*

### 6.1 Data Models

**`Sale`**

| Field | Type | Notes |
|---|---|---|
| sale_number | CharField | unique |
| customer | ForeignKey → `crm.Customer` | required, `PROTECT` |
| date | DateField | required |
| channel | Choices | `DIRECT`, `PHONE`, `WHATSAPP`, `ONLINE` |
| status | Choices | `DRAFT`, `CONFIRMED`, `CANCELLED` |
| discount | DecimalField | default `0.00`, `>= 0` |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |

`status` (lifecycle: draft/confirmed/cancelled) is deliberately kept separate from **payment status** (derived from money — §6.2). They are never the same field.

**`SaleItem`**

| Field | Type | Notes |
|---|---|---|
| sale | ForeignKey → `Sale` | `related_name="items"` |
| product | ForeignKey → `farm.Product` | required |
| batch | ForeignKey → `farm.Batch` | required; must belong to `product` (validated in the service, not DB-enforced) |
| quantity | PositiveIntegerField | `> 0` |
| unit_price | DecimalField | `>= 0` |

`line_total` (`quantity × unit_price`) is a derived property of the row, computed server-side — never trusted from client input even if the UI displays a proposed total.

### 6.2 Derived Properties (not stored)

- **`subtotal`** = `SUM(item.quantity × item.unit_price for item in sale.items)`
- **`total`** = `subtotal − discount`
- **`amount_paid`** = `SUM(payment.amount for payment in sale.payments)`
- **`outstanding_balance`** = `total − amount_paid`
- **`payment_status`**: `UNPAID` if `amount_paid == 0`; `PARTIAL` if `0 < amount_paid < total`; `PAID` if `amount_paid >= total` (V1 rejects overpayment at `record_customer_payment`, so `>=` and `==` coincide in practice).

Revenue is recognized at `total` regardless of cash actually received — `total` (revenue) and `amount_paid` (cash received) are always reported as two distinct figures, never conflated (see `finance` §7.4).

### 6.3 Services (`sales/services.py`)

**`create_draft_sale(customer_id, channel, user)`**
- Initiates a `Sale` shell in `DRAFT` status, no items yet.
- Atomic + audited.

**`add_sale_item(sale_id, product_id, batch_id, qty, unit_price)`**
- Preconditions: sale is `DRAFT`; `batch.product_id == product_id`; `qty > 0`; `unit_price >= 0`.
- Computes and stores `line_total` server-side.
- Atomic + audited.

**`confirm_sale(sale_id, user)`**
- **(Atomic Transaction & Locked)**
  1. Calls `farm.services.acquire_batch_lock()` for every batch referenced by the sale's items.
  2. Verifies each item's `quantity <= batch.available_quantity`.
  3. Sets `status = CONFIRMED`.
  4. Calls `farm.services.post_bird_movement()` for each line item (`type=SALE`, `quantity=-item.quantity`, `reference_id` tied to that `SaleItem`) — `sales` never writes a `BirdMovement` row itself.
  5. Logs to `audit`.
- This is the canonical example of a multi-app atomic operation: the lock, the validation, the status change, every per-item movement call, and the audit entry are all one transaction — a failure anywhere rolls back the whole confirmation, including any movements already posted for earlier items in the loop.

**`cancel_sale(sale_id, user)`**
- **(Atomic)**
  1. Sets `status = CANCELLED`.
  2. If the sale had already been `CONFIRMED` (stock was already consumed), posts offsetting compensating movements through `farm.services.post_bird_movement()` (`type=ADJUSTMENT`, positive quantity per item) — never edits the original `SALE` movements.
  3. Triggers payment reversal(s) via `finance.services` for any payments already recorded against the sale (see `finance` §7.3 — this is a decision point flagged for confirmation, §9.1).
  4. Logs to `audit`.

---

## 7. `finance` App

*Accounts, cash flows, expense categorization, and ledger tracking.*

### 7.1 Data Models

**`FinancialAccount`**

| Field | Type | Notes |
|---|---|---|
| name | CharField | required |
| type | Choices | `CASH`, `BANK`, `POS` |
| opening_balance | DecimalField | default `0` |
| is_active | BooleanField | default true |

**`FinancialTransaction`** *(the append-only cash-movement ledger — every account-affecting event, regardless of cause, is one row here)*

| Field | Type | Notes |
|---|---|---|
| account | ForeignKey → `FinancialAccount` | required, `PROTECT` |
| direction | Choices | `IN`, `OUT` |
| amount | DecimalField | `> 0` |
| date | DateField | required |
| type | Choices | `CUSTOMER_PAYMENT`, `EXPENSE`, `TRANSFER` |
| reference | CharField | — |
| description | TextField | — |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |

**`Payment`**

| Field | Type | Notes |
|---|---|---|
| sale | ForeignKey → `sales.Sale` | `related_name="payments"` |
| financial_transaction | OneToOneField → `FinancialTransaction` | required — the one `IN` transaction this payment represents |
| amount | DecimalField | `> 0` |
| method | Choices | `CASH`, `BANK`, `POS` |
| notes | TextField | — |
| received_by | ForeignKey → `users.User` | required, `PROTECT` |

**`Expense`**

| Field | Type | Notes |
|---|---|---|
| financial_transaction | OneToOneField → `FinancialTransaction` | required — the one `OUT` transaction this expense represents |
| category | Choices | `FEED`, `TRANSPORTATION`, `HEALTH`, `UTILITIES`, `CONSUMABLES`, `RENT`, `WAGES`, `OTHER` |
| batch | ForeignKey → `farm.Batch` | nullable |
| notes | TextField | — |

**`Transfer`** *(a coordinating record binding the two `FinancialTransaction` legs of one internal movement)*

| Field | Type | Notes |
|---|---|---|
| source_transaction | OneToOneField → `FinancialTransaction` | `related_name="out_transfer"` |
| destination_transaction | OneToOneField → `FinancialTransaction` | `related_name="in_transfer"` |
| notes | TextField | — |

Transfers move money between the business's own accounts — they are never revenue or expense, and are explicitly excluded from revenue/expense reporting aggregations (§7.4).

### 7.2 Derived Properties (not stored)

- **`account_current_balance`** = `opening_balance + SUM(amount for transaction in account.transactions where direction == IN) − SUM(amount for transaction in account.transactions where direction == OUT)`

### 7.3 Services (`finance/services.py`)

**`record_customer_payment(sale_id, amount, account_id, method, user)`**
- **(Atomic)**
  1. Locks the `Sale` record.
  2. Validates `amount <= sale.outstanding_balance` (V1 rejects overpayment — no customer credit/wallet concept yet).
  3. Creates a `FinancialTransaction` (`direction=IN`, `type=CUSTOMER_PAYMENT`).
  4. Creates the child `Payment` row tied to that transaction.
  5. Logs to `audit`.

**`record_expense(amount, account_id, category, batch_id=None, user=None)`**
- **(Atomic)** Creates a `FinancialTransaction` (`direction=OUT`, `type=EXPENSE`) → creates the linked `Expense` detail row → logs to `audit`.

**`execute_transfer(source_account_id, dest_account_id, amount, user)`**
- **(Atomic)** Creates an `OUT` transaction on the source account → creates an `IN` transaction on the destination account → binds both to a single `Transfer` row → logs to `audit`.
- Both legs and the `Transfer` record are created together; a failure on either leg rolls back the whole transfer.

No app outside `finance` creates a `FinancialTransaction` directly — `sales.record_customer_payment` is itself implemented *inside* `finance` (per the model above, `Payment.financial_transaction` is a direct FK, so the payment-recording flow lives in `finance.services` and is called from `sales.confirm_sale`'s payment step / from a `sales`-facing view, not the other way around). This is a deliberate ownership choice: `finance` owns every row that touches a `FinancialAccount`'s balance, `sales` only triggers it.

### 7.4 Revenue, Cash, and Profit — kept distinct in reporting
- **Revenue** ≠ **cash received**: revenue is recognized at `Sale.total` regardless of how much has actually been paid.
- **Profit** ≠ `cash received − cash spent`: profit derives from revenue and costs (expenses), not raw cash flow.
- **`total_money_received`** / **`total_money_spent`** (reporting derived values) explicitly exclude `TRANSFER`-typed transactions, so internal account-to-account movement never inflates either figure.
- **`total_revenue`** = `SUM(sale.total for sale in CONFIRMED sales in range)` — calls into `sales`'s derived values, distinct from `total_money_received`.
- **`profit`** = `total_revenue − SUM(expense.amount in range)`.

A full accrual/general-ledger system is explicitly out of scope for V1 (§9.2) — these are the minimum distinctions needed to avoid materially misleading reporting, not a complete accounting system.

---

## 8. `audit` App

*System-wide, append-only compliance logging.*

### 8.1 Data Model

**`AuditLog`** *(append-only — immutability enforced at the query-layer routing level; updates and deletions are blocked)*

| Field | Type | Notes |
|---|---|---|
| user | ForeignKey → `users.User` | required, `PROTECT` |
| action | Choices | `CREATE`, `UPDATE`, `DELETE`, `CONFIRM`, `CANCEL`, `VOID`, `REVERSE` |
| entity_type | CharField | e.g. `"SALE"`, `"MORTALITY"`, `"BIRD_MOVEMENT"` |
| entity_id | PositiveIntegerField | — |
| changed_values | JSONField, nullable | delta dict, e.g. `{"field": {"from": x, "to": y}}` |
| timestamp | DateTimeField | `auto_now_add=True` |

### 8.2 Services (`audit/services.py`)

**`log_event(user, action, entity, delta=None)`**
- The single entry point every other app's service calls, at the end of its own atomic block, for every auditable mutation.
- Does **not** open its own transaction — participates in whatever `transaction.atomic()` block its caller is already inside (see §2.7, the Atomic-Audit Rule, which this function makes true by construction).
- Never called directly from a view — only from other apps' services.

### 8.3 Derived values
None.

---

## 9. Open Decisions & Non-Goals

### 9.1 Flagged for confirmation
- **`cancel_sale`'s payment-reversal step** (§6.3): the architecture draft specifies that cancelling a previously-confirmed sale triggers payment reversal(s) via `finance`. The business-rules and API-contract drafts this document merges did not specify this behavior. Before implementation, confirm: does a reversal create a new compensating `FinancialTransaction` (`OUT`, reversing the original `IN`), or something else (e.g. blocking cancellation of a sale with payments until refunded manually)? This document assumes the former (a compensating `OUT` transaction, consistent with the "correction via compensating entry, never edit" principle in §2.8) but this should be confirmed against actual business intent before coding.
- **Partial quarantine release bookkeeping** (§5.3, `release_quarantine`): whether a partial release deducts from the existing `QuarantineRecord` in place or splits it into a released portion and a remaining active portion is an implementation choice — either is acceptable as long as `quarantined_quantity` (§5.2) always reflects the correct sum of currently-active quarantine.

### 9.2 Explicit non-goals for V1
Not building yet, though the architecture must not preclude them later: health records/treatments beyond mortality and quarantine; full accrual accounting/general ledger; taxes; payroll; delivery management; customer wallets/credit; overpayment handling; multi-company tenancy; microservices; complex event streaming; AI analytics.

**Forward-compatibility already designed in:**
- `Sale.channel` includes `ONLINE` from day one — a future storefront creates the same `Customer`/`Sale`/`SaleItem`/`Payment`/`BirdMovement`/`FinancialTransaction` records through the same services, not a parallel data model.
- `Customer.user_account` is a nullable, unique link to `users.User` — a future storefront signup links to an *existing* customer wherever identity can be established, rather than duplicating them.
- Inventory reservation (cart → checkout → reservation → payment → confirmed sale) is a new state to add to the `farm`/`sales` service flow later, not a new inventory model.

---

## 10. V1 Completion Test (acceptance scenario)

The system is conceptually correct when this sequence works end-to-end, across every app boundary defined above:

```
Create customer (crm.create_customer)
  → Create product (farm)
    → Create batch, 1,000 birds (farm.create_batch)
      → BirdMovement +1,000 (INITIAL), posted via farm.post_bird_movement
        → Quarantine 20 (farm.quarantine_stock)        → available = 980
          → Mortality of 5 (farm.record_mortality)      → live = 995, available = 975
            → Sale of 100 birds (sales.confirm_sale)     → live = 895, available = 875, total = ₦450,000
              → Customer pays ₦200,000 (finance.record_customer_payment)
                → outstanding = ₦250,000
                  → FinancialAccount balance +₦200,000
                    → Every step above logged to AuditLog, inside its own operation's transaction
```

At that point the system enforces real business invariants end-to-end — not just CRUD forms wired to a database.

---

## 11. Recommended Build Order

1. `users` — accounts/authentication
2. `audit` — logging foundation (needed by every service after it)
3. `crm` — `Customer`
4. `farm` — `Product`
5. `farm` — `Batch`
6. `farm` — `BirdMovement` + `post_bird_movement` + `acquire_batch_lock`
7. `farm` — `MortalityRecord` + `record_mortality`
8. `farm` — `QuarantineRecord` + `quarantine_stock` / `release_quarantine`
9. `sales` — `Sale` + `create_draft_sale`
10. `sales` — `SaleItem` + `add_sale_item`
11. `sales` — `confirm_sale` / `cancel_sale`
12. `finance` — `FinancialAccount`
13. `finance` — `FinancialTransaction` + `Payment` + `record_customer_payment`
14. `finance` — `Expense` + `record_expense`
15. `finance` — `Transfer` + `execute_transfer`
16. Cross-app wiring review (confirm every service-to-service call listed above is actually routed through the named service, never a direct model write)
17. Derived-value functions (all of §§3–8's "Derived Properties" sections)
18. Business-rule/invariant tests, keyed to §10's acceptance scenario
19. `web` — views/templates wired to services, per the pattern in §1.1
20. Historical data migration + reconciliation (if migrating from a prior spreadsheet)

Core milestone chain: **Customer → Sale → Inventory → Payment → Finance → Audit**, with Batch/Mortality/Quarantine underneath Inventory.
