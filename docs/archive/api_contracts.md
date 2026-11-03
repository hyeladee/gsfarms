# API Documentation — V1 (Data Models & Service Behavior)

This document specifies **what exists and how it's called** — not how it's implemented. No code. It covers, per app: data models (fields, types, constraints, relationships), service functions (name, purpose, inputs, outputs, side effects, atomicity), derived-value functions (formula, inputs, where they're called from), and the calling convention that ties them together.

## 0. Calling Convention (applies everywhere)

- A **view** (in `web`, or a future `api` app) never talks to models directly for a mutation. It calls exactly one service function per user action and renders/returns whatever that function returns.
- A **service function** is the unit of atomicity: if it performs more than one write, its entire body — including the audit call — runs inside one `transaction.atomic()` block.
- **Every auditable mutating service function ends its atomic block with a call to `audit.services.log_action()`.** The audit write is not a follow-up step after the transaction — it is *inside* it. If the business write fails, no audit row is created; if the audit write fails, the business write rolls back too. There is no code path where a mutation is persisted without its audit entry, or vice versa.
- A **derived-value function** never writes anything. It only reads and computes. It can be called from a service (to validate before writing) or from a view/template (to display).
- Cross-app calls always go through the target app's `services` (or a read-only `selectors`/query module for derived values) — never through direct ORM access to another app's models.

---

## 1. `users` app

### 1.1 Data Model

**User** *(Django's built-in model, used as-is or lightly extended)*

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| username | string | unique |
| email | string | — |
| is_active | boolean | default true |
| date_joined | datetime | auto |

Every other app's `created_by` / `received_by` FK points here with `on_delete=PROTECT` — a User cannot be deleted while any historical record references it.

### 1.2 Services

`users/services/`

**`deactivate_user(user_id, performed_by)`**
- Purpose: disable login without deleting the account (preserves referential integrity of historical records).
- Input: `user_id` (int), `performed_by` (User).
- Output: the updated User.
- Side effects: sets `is_active=False`.
- Atomic + audited: yes — wraps the update and `audit.services.log_action()` in one `transaction.atomic()`.

There is no `delete_user()` service in V1 — deletion is prohibited while historical relationships exist; deactivation is the only supported lifecycle end-state.

### 1.3 Derived values
None — `users` has no computed business figures.

---

## 2. `crm` app

### 2.1 Data Model

**Customer**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| name | string | required |
| phone | string | — |
| email | string | — |
| address | text | — |
| notes | text | optional |
| created_at | datetime | auto |
| updated_at | datetime | auto |
| user | FK → users.User | nullable, unique (future online-account link, §2.4) |

Relationship: `Customer 1 ─── N Sale` (FK lives on `sales.Sale`).

### 2.2 Services

`crm/services/`

**`create_customer(name, phone=None, email=None, address=None, notes=None, performed_by)`**
- Purpose: register a new customer.
- Output: the created Customer.
- Atomic + audited: yes.

**`update_customer(customer_id, changes: dict, performed_by)`**
- Purpose: update customer fields.
- Input: `changes` is a dict of `{field: new_value}` — used to build the audit diff (see §7.2's `{"phone": {"from": ..., "to": ...}}` shape).
- Output: the updated Customer.
- Atomic + audited: yes — the diff is computed before/after inside the same transaction as the write.

**`link_customer_to_user(customer_id, user_id, performed_by)`**
- Purpose: attach a future online account to an existing customer record (§2.4) rather than creating a duplicate customer.
- Preconditions: the customer has no existing `user` link; the user has no other customer link.
- Output: the updated Customer.
- Atomic + audited: yes.

Customer deletion is not a supported service — customers with sales history are never removed (§8.1 of the business rules doc); a future "archived" flag can be added without changing this contract.

### 2.3 Derived-value functions

`crm/selectors.py` (read-only, no writes, callable from views, templates, or other apps' services)

**`get_customer_total_purchases(customer_id) → Decimal`**
- Formula: `SUM(sale.total for sale in customer's CONFIRMED sales)`
- Calls into: `sales.selectors` for each sale's total (§3.4), or a single cross-app query — either way, `crm` never reads `sales` tables directly; it calls `sales`'s read layer.

**`get_customer_total_paid(customer_id) → Decimal`**
- Formula: `SUM(payment.amount for payment in payments across all of the customer's sales)`
- Calls into: `sales.selectors.get_payments_for_customer()`.

**`get_customer_outstanding_balance(customer_id) → Decimal`**
- Formula: `get_customer_total_purchases(customer_id) - get_customer_total_paid(customer_id)`
- Called from: customer detail views, CRM reports.

### 2.4 Forward-compat note
`link_customer_to_user` exists now so the future online-store signup flow has a stable service to call — it does not change any other contract in this document.

---

## 3. `sales` app

### 3.1 Data Models

**Sale**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| sale_number | string | unique |
| customer | FK → crm.Customer | required, `on_delete=PROTECT` |
| date | date | required |
| channel | string (choice) | `DIRECT`, `PHONE`, `WHATSAPP`, `ONLINE` |
| status | string (choice) | `DRAFT`, `CONFIRMED`, `CANCELLED`; default `DRAFT` |
| discount | decimal | default 0, `>= 0` |
| notes | text | optional |
| created_by | FK → users.User | required, `PROTECT` |
| created_at / updated_at | datetime | auto |

**SaleItem**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| sale | FK → Sale | required |
| product | FK → farm.Product | required |
| batch | FK → farm.Batch | required; must belong to `product` (validated, not DB-enforced) |
| quantity | integer | `> 0` |
| unit_price | decimal | `>= 0` |
| line_total | decimal | server-computed, not client-supplied |

**Payment**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| sale | FK → Sale | required |
| amount | decimal | `> 0`, `Decimal` type |
| payment_method | string (choice) | e.g. `CASH`, `BANK`, `POS` (mirrors `finance` account types) |
| reference | string | optional |
| paid_at | datetime | required |
| notes | text | optional |
| received_by | FK → users.User | required, `PROTECT` |
| created_at | datetime | auto |

### 3.2 Services

`sales/services/`

**`create_sale(customer_id, date, channel, discount=0, notes=None, performed_by) → Sale`**
- Purpose: create a `DRAFT` sale shell with no items yet.
- Output: the created Sale (status `DRAFT`).
- Atomic + audited: yes.

**`add_sale_item(sale_id, product_id, batch_id, quantity, unit_price, performed_by) → SaleItem`**
- Preconditions: sale is `DRAFT`; `batch.product_id == product_id`; `quantity > 0`; `unit_price >= 0`.
- Computes `line_total = quantity * unit_price` server-side.
- Output: the created SaleItem.
- Atomic + audited: yes.

**`confirm_sale(sale_id, performed_by) → Sale`**
- Purpose: transition a `DRAFT` sale to `CONFIRMED`, consuming inventory.
- Preconditions checked in order (any failure aborts, nothing is written):
  1. Sale has ≥ 1 item.
  2. Every item has valid quantity and a product/batch pairing.
  3. For every item, `farm.selectors.get_available_quantity(batch_id) >= item.quantity` (checked under row-level lock — see §8.5 of the business rules doc).
  4. Customer record is complete enough to sell to (per business rule, not schema-enforced).
- Side effects (all inside one `transaction.atomic()`):
  1. Set `sale.status = CONFIRMED`.
  2. For each item, call `farm.services.stock.record_sale_stock(batch_id, quantity, reference=sale.sale_number, performed_by)` — `sales` never writes `InventoryMovement` itself.
  3. Call `audit.services.log_action()`.
- Output: the updated Sale.
- Atomic + audited: yes (this is the canonical example of a multi-app atomic operation — the whole chain, including the nested `farm` call and the `audit` call, is one transaction).

**`cancel_sale(sale_id, reason, performed_by) → Sale`**
- Preconditions: sale is not already `CANCELLED`.
- Side effects: sets `status = CANCELLED`. If the sale was previously `CONFIRMED` (inventory already consumed), also calls `farm.services.stock.record_adjustment()` with a compensating positive movement to reverse the consumed stock (per the correction rule, §8.2 of the business rules doc) — never edits the original movement.
- Atomic + audited: yes.

**`record_payment(sale_id, amount, payment_method, reference=None, notes=None, performed_by) → Payment`**
- Preconditions: sale is `CONFIRMED`; `amount > 0`; `amount <= sales.selectors.get_outstanding_balance(sale_id)`.
- Side effects (one atomic block):
  1. Create `Payment`.
  2. Call `finance.services.record_financial_transaction(account_id, direction='IN', amount=amount, source=payment, performed_by)`.
  3. Call `audit.services.log_action()`.
- Output: the created Payment.
- Atomic + audited: yes.

### 3.3 Direct-mutation boundary
`sales` services never call `farm.models.InventoryMovement.objects.create()` or `finance.models.FinancialTransaction.objects.create()` directly — only the corresponding service functions in those apps. This is what lets `confirm_sale()` and `record_payment()` each be a single atomic block spanning three apps without any app reaching into another's tables.

### 3.4 Derived-value functions

`sales/selectors.py`

**`get_sale_subtotal(sale_id) → Decimal`**
- Formula: `SUM(item.line_total for item in sale.items)`

**`get_sale_total(sale_id) → Decimal`**
- Formula: `get_sale_subtotal(sale_id) - sale.discount`

**`get_amount_paid(sale_id) → Decimal`**
- Formula: `SUM(payment.amount for payment in sale.payments)`

**`get_outstanding_balance(sale_id) → Decimal`**
- Formula: `get_sale_total(sale_id) - get_amount_paid(sale_id)`
- Called from: `record_payment()` (precondition check), sale detail views, customer balance rollups (`crm.selectors`).

**`get_payment_status(sale_id) → str`**
- Formula:
  ```
  paid = get_amount_paid(sale_id)
  total = get_sale_total(sale_id)
  if paid == 0: return "UNPAID"
  if paid < total: return "PARTIAL"
  return "PAID"   # paid == total; V1 rejects paid > total at record_payment()
  ```
- Called from: sale list/detail views. Never stored on the Sale model.

**`get_payments_for_customer(customer_id) → QuerySet[Payment]`**
- Used by `crm.selectors.get_customer_total_paid()` (§2.3) so `crm` doesn't query `sales`/`Payment` tables directly.

---

## 4. `farm` app

### 4.1 Data Models

**Product**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| name | string | required |
| sku | string | unique |
| active | boolean | default true |
| created_at / updated_at | datetime | auto |

**Batch**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| code | string | unique |
| product | FK → Product | required, `PROTECT` |
| start_date | date | required |
| initial_quantity | integer | `> 0` |
| status | string (choice) | `PLANNED`, `ACTIVE`, `COMPLETED`, `CANCELLED` |
| notes | text | optional |

**InventoryMovement** *(the bird-movement ledger — append-only)*

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| batch | FK → Batch | required |
| quantity | integer | signed; nonzero |
| movement_type | string (choice) | `INITIAL`, `SALE`, `MORTALITY`, `ADJUSTMENT` |
| reference | string | optional (e.g. sale number) |
| notes | text | optional |
| created_by | FK → users.User | required, `PROTECT` |
| created_at | datetime | auto |

No `updated_at` — rows are never edited after creation (§4.7/§8.2 of the business rules doc).

**MortalityRecord**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| batch | FK → Batch | required |
| quantity | integer | `> 0` |
| date | date | required |
| cause | string | optional |
| notes | text | optional |
| created_by | FK → users.User | required, `PROTECT` |
| created_at | datetime | auto |

**QuarantineRecord**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| batch | FK → Batch | required |
| quantity | integer | `> 0` |
| start_date | date | required |
| end_date | date | nullable (set on release) |
| reason | string | optional |
| status | string (choice) | `ACTIVE`, `RELEASED` |
| notes | text | optional |
| created_by | FK → users.User | required, `PROTECT` |
| created_at | datetime | auto |

### 4.2 Services

`farm/services/batches.py`

**`create_batch(product_id, code, start_date, initial_quantity, notes=None, performed_by) → Batch`**
- Preconditions: `code` unique; `initial_quantity > 0`.
- Side effects (one atomic block): create `Batch` (status `PLANNED` or `ACTIVE` per caller), then call `stock.record_initial_stock(batch_id, initial_quantity, performed_by)`, then `audit.services.log_action()`.
- Atomic + audited: yes.

**`update_batch_status(batch_id, new_status, performed_by) → Batch`**
- Preconditions: valid status transition (e.g. cannot move from `CANCELLED` back to `ACTIVE` — exact transition table is a business decision, not fixed here).
- Atomic + audited: yes.

`farm/services/stock.py`

**`record_initial_stock(batch_id, quantity, performed_by) → InventoryMovement`**
- Preconditions: `quantity > 0`.
- Creates one `InventoryMovement(type=INITIAL, quantity=+quantity)`.
- Atomic + audited: yes.

**`record_sale_stock(batch_id, quantity, reference, performed_by) → InventoryMovement`**
- Preconditions: `quantity > 0`; `availability.get_available_quantity(batch_id) >= quantity`, checked under row-level lock.
- Creates one `InventoryMovement(type=SALE, quantity=-quantity, reference=reference)`.
- Called from: `sales.services.confirm_sale()` — never called directly from a view.
- Atomic + audited: yes.

**`record_adjustment(batch_id, quantity, reason, performed_by) → InventoryMovement`**
- Purpose: manual correction or a compensating reversal (§8.2 of the business rules doc). `quantity` may be positive or negative but never zero.
- Atomic + audited: yes.

`farm/services/mortality.py`

**`record_mortality(batch_id, quantity, date, cause=None, notes=None, performed_by) → MortalityRecord`**
- Preconditions: `quantity > 0`; `quantity <= availability.get_live_quantity(batch_id)`.
- Side effects (one atomic block):
  1. Create `MortalityRecord`.
  2. Call `stock.record_adjustment`-equivalent internal write: create `InventoryMovement(type=MORTALITY, quantity=-quantity)` — this is the one movement type not routed through the generic `record_adjustment()`, since it must be paired with the `MortalityRecord` in the same call.
  3. Call `audit.services.log_action()`.
- Output: the created MortalityRecord.
- Atomic + audited: yes.

`farm/services/quarantine.py`

**`create_quarantine(batch_id, quantity, start_date, reason=None, notes=None, performed_by) → QuarantineRecord`**
- Preconditions: `quantity > 0`; `quantity <= availability.get_available_quantity(batch_id)`, checked under row-level lock (prevents racing with a simultaneous sale — §8.5 of the business rules doc).
- Side effects: create `QuarantineRecord(status=ACTIVE)`. Does **not** touch `InventoryMovement` — quarantine only affects the derived available figure, never live stock (§4.5 of the business rules doc).
- Atomic + audited: yes.

**`release_quarantine(quarantine_record_id, release_quantity, performed_by) → QuarantineRecord`**
- Preconditions: `release_quantity <= quarantine_record.quantity` while `status == ACTIVE`.
- Side effects: if `release_quantity == quarantine_record.quantity`, set `status = RELEASED` and `end_date = today`; partial release reduces the effective active quantity (implementation detail: either split into a second record or track a `released_quantity` field — either approach must preserve that the sum of active quarantine across records for the batch reflects the correct figure). Does not create an `InventoryMovement`.
- Atomic + audited: yes.

### 4.3 Direct-mutation boundary
No app outside `farm` — including `sales` — ever calls `InventoryMovement.objects.create()`, `MortalityRecord.objects.create()`, or `QuarantineRecord.objects.create()` directly. All access is through the functions listed above.

### 4.4 Derived-value functions

`farm/selectors.py` (referred to as `availability` in other apps' service descriptions above)

**`get_live_quantity(batch_id) → int`**
- Formula: `SUM(InventoryMovement.quantity for movement in batch.movements)`
- Called from: `record_mortality()` precondition, batch detail views, reports.

**`get_active_quarantined_quantity(batch_id) → int`**
- Formula: `SUM(QuarantineRecord.quantity for record in batch.quarantine_records if record.status == ACTIVE)` (adjusted for any partial releases per §4.2's `release_quarantine` note).
- Called from: `get_available_quantity()`, `release_quarantine()` precondition.

**`get_available_quantity(batch_id) → int`**
- Formula: `get_live_quantity(batch_id) - get_active_quarantined_quantity(batch_id)`
- Invariant: never negative — every caller that consumes this figure (`record_sale_stock`, `create_quarantine`) validates against it before writing, under a row-level lock.
- Called from: `sales.services.confirm_sale()`, `farm.services.quarantine.create_quarantine()`, batch/product detail views, reports.

**`get_mortality_rate(batch_id) → Decimal`**
- Formula: `SUM(MortalityRecord.quantity for batch) / batch.initial_quantity`
- Called from: batch reports only — not used in any validation path.

---

## 5. `finance` app

### 5.1 Data Models

**FinancialAccount**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| name | string | required |
| account_type | string (choice) | `CASH`, `BANK`, `POS` |
| opening_balance | decimal | default 0 |
| active | boolean | default true |
| created_at / updated_at | datetime | auto |

**FinancialTransaction** *(append-only ledger)*

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| account | FK → FinancialAccount | required, `PROTECT` |
| transaction_type | string | e.g. `PAYMENT`, `EXPENSE`, `TRANSFER`, `DEPOSIT`, `WITHDRAWAL` |
| direction | string (choice) | `IN`, `OUT` |
| amount | decimal | `> 0` |
| date | date | required |
| reference | string | optional |
| description | text | optional |
| source_type / source_id | generic reference | optional — points back to the `Payment`, `Expense`, or `Transfer` that caused this row |
| created_by | FK → users.User | required, `PROTECT` |
| created_at | datetime | auto |

**Expense**

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| date | date | required |
| description | text | required |
| category | string (choice) | Feed, Transportation, Health, Utilities, Consumables, Rent, Wages, Other |
| amount | decimal | `> 0` |
| batch | FK → farm.Batch | nullable |
| account | FK → FinancialAccount | required |
| notes | text | optional |
| created_by | FK → users.User | required, `PROTECT` |
| created_at | datetime | auto |

**Transfer** *(a coordinating record — its two `FinancialTransaction` legs carry the actual movement)*

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| from_account | FK → FinancialAccount | required |
| to_account | FK → FinancialAccount | required, `!= from_account` |
| amount | decimal | `> 0` |
| date | date | required |
| reference | string | optional |
| notes | text | optional |
| created_by | FK → users.User | required, `PROTECT` |
| created_at | datetime | auto |

### 5.2 Services

`finance/services/record_financial_transaction.py`

**`record_financial_transaction(account_id, direction, amount, transaction_type, source=None, reference=None, description=None, performed_by) → FinancialTransaction`**
- Preconditions: `amount > 0`; `direction in {IN, OUT}`.
- This is the single low-level entry point every other financial event funnels through — `record_payment` (in `sales`) and `record_expense` (below) both call this rather than creating `FinancialTransaction` rows themselves.
- Atomic + audited: yes.

`finance/services/record_expense.py`

**`record_expense(date, description, category, amount, account_id, batch_id=None, notes=None, performed_by) → Expense`**
- Preconditions: `amount > 0`.
- Side effects (one atomic block):
  1. Create `Expense`.
  2. Call `record_financial_transaction(account_id, direction='OUT', amount=amount, transaction_type='EXPENSE', source=expense, performed_by)`.
  3. Call `audit.services.log_action()`.
- Output: the created Expense.
- Atomic + audited: yes.

`finance/services/record_transfer.py`

**`record_transfer(from_account_id, to_account_id, amount, date, reference=None, notes=None, performed_by) → Transfer`**
- Preconditions: `amount > 0`; `from_account_id != to_account_id`.
- Side effects (one atomic block):
  1. Create `Transfer`.
  2. Call `record_financial_transaction(from_account_id, direction='OUT', amount=amount, transaction_type='TRANSFER', source=transfer, performed_by)`.
  3. Call `record_financial_transaction(to_account_id, direction='IN', amount=amount, transaction_type='TRANSFER', source=transfer, performed_by)`.
  4. Call `audit.services.log_action()`.
- Output: the created Transfer.
- Atomic + audited: yes — all four writes (Transfer, two FinancialTransactions, AuditLog) are one block; a failure on either leg rolls back the whole transfer.
- Note: `record_transfer` never sets `transaction_type` to anything counted as revenue/expense in reporting (§5.4) — this is what keeps transfers out of the P&L view.

### 5.3 Direct-mutation boundary
`sales.record_payment()` and `finance.record_expense()`/`record_transfer()` are the only callers of `record_financial_transaction()`. No app creates a `FinancialTransaction` row by any other path.

### 5.4 Derived-value functions

`finance/selectors.py`

**`get_account_balance(account_id) → Decimal`**
- Formula: `account.opening_balance + SUM(txn.amount for txn in account.transactions if txn.direction == IN) - SUM(txn.amount for txn in account.transactions if txn.direction == OUT)`
- Called from: account detail views, finance reports. Never stored on `FinancialAccount`.

**`get_total_money_received(date_range=None) → Decimal`**
- Formula: `SUM(FinancialTransaction.amount where direction == IN and transaction_type != TRANSFER)`, optionally filtered by date.

**`get_total_money_spent(date_range=None) → Decimal`**
- Formula: `SUM(FinancialTransaction.amount where direction == OUT and transaction_type != TRANSFER)`, optionally filtered by date.
- Both of the above explicitly exclude `TRANSFER`-typed rows so internal account-to-account movement never inflates revenue/expense reporting (§5.2's note).

**`get_total_revenue(date_range=None) → Decimal`**
- Formula: `SUM(sales.selectors.get_sale_total(sale) for sale in CONFIRMED sales in range)` — calls into `sales.selectors`, distinct from `get_total_money_received` (revenue vs. cash received, §5.7 of the business rules doc).

**`get_profit(date_range=None) → Decimal`**
- Formula: `get_total_revenue(date_range) - SUM(Expense.amount in date_range)` — cost/revenue based, not cash-flow based.

---

## 6. `audit` app

### 6.1 Data Model

**AuditLog** *(append-only)*

| Field | Type | Constraints |
|---|---|---|
| id | integer (PK) | auto |
| user | FK → users.User | required, `PROTECT` |
| action | string (choice) | `CREATE`, `UPDATE`, `DELETE`, `CONFIRM`, `CANCEL`, `VOID`, `REVERSE` |
| entity_type | string | generic — e.g. `"Sale"`, `"MortalityRecord"` |
| entity_id | integer | generic reference (or a Django `GenericForeignKey`) |
| changes | JSON | populated for `UPDATE` actions, shape: `{"field": {"from": ..., "to": ...}}` |
| timestamp | datetime | auto |

No `updated_at` — rows are never modified after creation.

### 6.2 Services

`audit/services/log_action.py`

**`log_action(user, action, entity_type, entity_id, changes=None) → AuditLog`**
- Purpose: the single entry point every other app's service calls, at the end of its own atomic block, for every auditable mutation.
- This function does **not** open its own transaction — it participates in whatever `transaction.atomic()` block its caller is already inside. That's what makes "the write and its audit entry succeed or fail together" true by construction rather than by convention: since Django's `transaction.atomic()` blocks nest and roll back together, calling `log_action()` from inside another service's atomic block means a failure anywhere in that block (including inside `log_action()` itself) undoes the whole thing, and there is no `commit` between the business write and the audit write for anything to slip through.
- Output: the created AuditLog row.
- Never called directly from a view — only from other apps' services.

### 6.3 Derived-value functions
None — `AuditLog` is written and read as-is; no computed figures.

### 6.4 The atomic-audit rule, stated once for all apps
**Every service function listed in §§1–5 above that mutates data also calls `audit.services.log_action()`, and that call is inside the same `transaction.atomic()` block as the mutation — never after it, never in a separate transaction, never conditionally skipped.** This is not a per-service note added inconsistently; it is a structural rule: a service is only "auditable and mutating" or "not mutating" — there is no third category of "mutates but audits separately."

---

## 7. Summary — Call Graph for a Representative Flow

To make the cross-app wiring concrete, here is the full call chain for "customer pays for a confirmed sale," referencing every layer defined above:

```
View (web)
  → sales.services.record_payment(sale_id, amount, payment_method, performed_by)
      [transaction.atomic() opens]
      → sales.selectors.get_outstanding_balance(sale_id)      (derived read, precondition check)
      → create Payment row
      → finance.services.record_financial_transaction(account_id, 'IN', amount, 'PAYMENT', source=payment, performed_by)
      → audit.services.log_action(user, 'CREATE', 'Payment', payment.id)
      [transaction.atomic() commits — or the whole chain rolls back]
  ← Payment object returned to view
```

Every arrow in that chain is a service-to-service call, never a direct model write across an app boundary, and the audit call is the last statement inside the same atomic block that started with the precondition check.
