# Farm Management System V1 Architecture

This document defines the Django application architecture for the Farm Management System. It structures the business logic into a Service Layer pattern, decoupling core business rules from the view layer.

## Overview
The system is divided into the following native Django apps:

*   **`users`**: Identity, authentication, and permissions.
*   **`crm`**: Customer relationships and lead management.
*   **`farm`**: Product catalog, batch management, biological operations (mortality, quarantine), and the **core bird inventory ledger**.
*   **`sales`**: Orders, line items, and revenue generation.
*   **`finance`**: Financial accounts, payments, expenses, and cash flow tracking.
*   **`audit`**: System-wide compliance logging.
*   **`web`**: UI presentation, routing, and templates (contains no business logic).

---

## 📂 1. `users` App
*Manages identity, authentication, permissions, and system access profiles.*

### 🏗️ Model Boundaries & Fields
*   **`User` (Custom Overridden Subclass / Proxy)**
    *   Links to Django’s base system identity.
    *   **Constraint**: Enforces an immutable relation constraint (`on_delete=models.PROTECT`) on all downstream transactional models (e.g., Sales, Payments) to safeguard operational history.

### ⚙️ Service Layer (`users/services.py`)
*   `assign_user_permissions(user_id, group_id)`: Configures security groups dynamically.
*   `audit_user_session(user_id, action_type)`: Tracks user interactions with non-transactional system boundaries.

---

## 📂 2. `crm` App
*Manages client data, lead lifecycles, and aggregates client financial interactions.*

### 🏗️ Model Boundaries & Fields
*   **`Customer`**
    *   Fields: `name` (CharField), `phone` (CharField), `email` (EmailField), `address` (TextField), `notes` (TextField).
    *   Relationship: `user_account` (ForeignKey to `users.User`, nullable, unique).
        *   *Purpose*: Allows linking an offline customer profile to a future storefront account without data duplication.

### 📐 Derived Properties (Not Stored)
These values are calculated on-the-fly to ensure the "single source of truth" principle:
*   `total_purchases`: `SUM(sales__total)` where status is `CONFIRMED`.
*   `total_paid`: `SUM(sales__payments__amount)`.
*   `outstanding_balance`: `total_purchases` - `total_paid`.

### ⚙️ Service Layer (`crm/services.py`)
*   `create_customer(data, creator_user)`: Atomically initializes a customer profile and dispatches an audit log.
*   `link_user_account(customer_id, user_id)`: Maps an unauthenticated customer profile safely to a newly registered user account.

---

## 📂 3. `farm` App
*Manages products, biological production populations, mortality events, quarantine staging, and the core bird movement ledger.*

### 🏗️ Model Boundaries & Fields
*   **`Product`**
    *   Fields: `name` (CharField), `sku` (CharField, unique), `is_active` (BooleanField).
    *   **Constraint**: Hard deletion is blocked if referenced by historical records (`on_delete=models.PROTECT`).

*   **`Batch`**
    *   Fields: `code` (CharField, unique), `product` (ForeignKey to `Product`), `start_date` (DateField), `initial_quantity` (PositiveIntegerField), `status` (Choices: `PLANNED`, `ACTIVE`, `COMPLETED`, `CANCELLED`), `notes` (TextField).

*   **`BirdMovement` (The Embedded Ledger)**
    *   *Purpose*: Tracks all physical changes to bird quantities.
    *   Fields:
        *   `batch` (ForeignKey to `Batch`, related_name="movements").
        *   `quantity` (IntegerField, signed). E.g., `+1000` (initial), `-20` (sale), `-5` (mortality).
        *   `type` (Choices: `INITIAL`, `SALE`, `MORTALITY`, `ADJUSTMENT`).
        *   `reference_id` (PositiveIntegerField, generic/polymorphic link to the causing entity like `SaleItem` or `MortalityRecord`).
        *   `notes` (TextField), `created_by` (ForeignKey to `users.User`), `created_at` (DateTimeField).
    *   **Constraint**: Rows are **immutable** after posting. Corrections must use compensating entries (e.g., `+5` to reverse a `-5`).

*   **`QuarantineRecord`**
    *   Fields: `batch` (ForeignKey to `Batch`), `quantity` (PositiveIntegerField), `start_date` (DateField), `end_date` (DateField, nullable), `reason` (TextField), `status` (Choices: `ACTIVE`, `RELEASED`), `created_by` (ForeignKey to `users.User`).

*   **`MortalityRecord`**
    *   Fields: `batch` (ForeignKey to `Batch`), `quantity` (PositiveIntegerField), `date` (DateField), `cause` (TextField, nullable), `created_by` (ForeignKey to `users.User`).

### 📐 Derived Properties (Not Stored)
*   `live_quantity`: `SUM(movements__quantity)` for the batch.
*   `quarantined_quantity`: `SUM(quarantine_records__quantity)` where status is `ACTIVE`.
*   `available_quantity`: `live_quantity` - `quarantined_quantity`.
    *   **Invariant**: Must never fall below zero.

### ⚙️ Service Layer (`farm/services.py`)
*   `post_bird_movement(batch_id, signed_qty, move_type, reference_id, user)`:
    *   The **sole secure gateway** for mutating flock sizing.
    *   Direct calls to `BirdMovement.objects.create()` should be restricted elsewhere.
*   `acquire_batch_lock(batch_id)`:
    *   Executes a `select_for_update()` database query on the target batch inside a transaction block.
    *   **Purpose**: Prevents racing double-allocations or overselling during high concurrency.
*   `create_batch(product_id, initial_qty, ...)`:
    *   **(Atomic)** Creates `Batch` record → Calls `post_bird_movement` with type `INITIAL` (+initial_qty) → Logs to `audit`.
*   `quarantine_stock(batch_id, qty, reason, user)`:
    *   **(Atomic & Locked)** Evaluates current `available_quantity`. Validates `qty <= available_quantity`.
    *   Writes `QuarantineRecord` (status: `ACTIVE`) → Logs to `audit`.
    *   *Note*: Does not create a bird movement record as birds are still physically alive, just unavailable.
*   `release_quarantine(quarantine_id, qty, user)`:
    *   **(Atomic)** Validates `qty <= active_quarantine_qty`. Deducts quantity from record or updates status to `RELEASED` → Logs to `audit`.
*   `record_mortality(batch_id, qty, date, user)`:
    *   **(Atomic & Locked)** Validates `qty > 0` and `qty <= live_quantity`.
    *   Creates a `MortalityRecord` → Calls `post_bird_movement` (negative quantity, type `MORTALITY`, referenced to the mortality record) → Logs to `audit`.

---

## 📂 4. `sales` App
*Handles commercial order workflows, line item valuations, and channels.*

### 🏗️ Model Boundaries & Fields
*   **`Sale`**
    *   Fields: `sale_number` (CharField, unique), `customer` (ForeignKey to `crm.Customer`), `date` (DateField), `channel` (Choices: `DIRECT`, `PHONE`, `WHATSAPP`, `ONLINE`), `status` (Choices: `DRAFT`, `CONFIRMED`, `CANCELLED`), `discount` (DecimalField, defaults to 0.00), `created_by` (ForeignKey to `users.User`).

*   **`SaleItem`**
    *   Fields: `sale` (ForeignKey to `Sale`, related_name="items"), `product` (ForeignKey to `farm.Product`), `batch` (ForeignKey to `farm.Batch`), `quantity` (PositiveIntegerField), `unit_price` (DecimalField).

### 📐 Derived Properties (Not Stored)
*   `subtotal`: Sum of (`quantity` * `unit_price`) for all child `SaleItem` rows.
*   `total`: `subtotal` - `discount`.
*   `amount_paid`: `SUM(payments__amount)`.
*   `outstanding_balance`: `total` - `amount_paid`.
*   `payment_status`: Derived as `UNPAID` (paid = 0), `PARTIAL` (paid < total), or `PAID` (paid >= total).

### ⚙️ Service Layer (`sales/services.py`)
*   `create_draft_sale(customer_id, channel, user)`: Initiates a transaction shell in the `DRAFT` state.
*   `add_sale_item(sale_id, product_id, batch_id, qty, unit_price)`:
    *   Validates that `batch.product_id` matches the input `product_id`.
    *   Appends row to `SaleItem`.
*   `confirm_sale(sale_id, user)`:
    *   **(Atomic Transaction & Locked)**
    *   1. Obtains database row locks via `farm.services.acquire_batch_lock()` for every involved batch.
    *   2. Verifies that each item's `quantity <= batch.available_quantity`.
    *   3. Changes status to `CONFIRMED`.
    *   4. Calls `farm.services.post_bird_movement` for each line item (negative quantity, type `SALE`, `reference_id` tied to the `SaleItem`).
    *   5. Dispatches system telemetry to the `audit` app.
*   `cancel_sale(sale_id, user)`:
    *   **(Atomic)** Updates status to `CANCELLED` → Posts offsetting compensating bird movements through `farm.services.post_bird_movement` (positive quantity, type `ADJUSTMENT`) → Triggers payment reversals via the `finance` app → Logs to `audit`.

---

## 📂 5. `finance` App
*Manages accounts, asset cash flows, expense categorisation, and ledger tracking.*

### 🏗️ Model Boundaries & Fields
*   **`FinancialAccount`**
    *   Fields: `name` (CharField), `type` (Choices: `CASH`, `BANK`, `POS`), `opening_balance` (DecimalField), `is_active` (BooleanField).

*   **`FinancialTransaction`**
    *   Fields: `account` (ForeignKey to `FinancialAccount`), `direction` (Choices: `IN`, `OUT`), `amount` (DecimalField), `date` (DateField), `type` (Choices: `CUSTOMER_PAYMENT`, `EXPENSE`, `TRANSFER`), `reference` (CharField), `description` (TextField), `created_by` (ForeignKey to `users.User`).

*   **`Payment`**
    *   Fields: `sale` (ForeignKey to `sales.Sale`, related_name="payments"), `financial_transaction` (OneToOneField to `FinancialTransaction`), `amount` (DecimalField), `method` (Choices: `CASH`, `BANK`, `POS`), `notes` (TextField), `received_by` (ForeignKey to `users.User`).

*   **`Expense`**
    *   Fields: `financial_transaction` (OneToOneField to `FinancialTransaction`), `category` (Choices: `FEED`, `TRANSPORTATION`, `HEALTH`, `UTILITIES`, `CONSUMABLES`, `RENT`, `WAGES`, `OTHER`), `batch` (ForeignKey to `farm.Batch`, nullable), `notes` (TextField).

*   **`Transfer`**
    *   Fields: `source_transaction` (OneToOneField to `FinancialTransaction`, related_name="out_transfer"), `destination_transaction` (OneToOneField to `FinancialTransaction`, related_name="in_transfer"), `notes` (TextField).

### 📐 Derived Properties (Not Stored)
*   `account_current_balance`: `opening_balance` + `SUM(IN transactions)` - `SUM(OUT transactions)`.

### ⚙️ Service Layer (`finance/services.py`)
*   `record_customer_payment(sale_id, amount, account_id, method, user)`:
    *   **(Atomic)**
    *   1. Locks the `Sale` record.
    *   2. Validates that `amount <= sale.outstanding_balance`.
    *   3. Creates a `FinancialTransaction` (direction: `IN`, type: `CUSTOMER_PAYMENT`).
    *   4. Creates the child `Payment` record tied directly to that transaction.
    *   5. Dispatches telemetry to `audit`.
*   `record_expense(amount, account_id, category, batch_id=None, user=None)`:
    *   **(Atomic)** Creates a `FinancialTransaction` (direction: `OUT`, type: `EXPENSE`) → Generates an `Expense` detail object → Logs to `audit`.
*   `execute_transfer(source_account_id, dest_account_id, amount, user)`:
    *   **(Atomic)** Creates an `OUT` transaction on the source account → Creates an `IN` transaction on the destination account → Binds both sides to a single `Transfer` grouping record → Logs to `audit`.
    *   *Note*: Transfers are excluded from business revenue/expense aggregations.

---

## 📂 6. `audit` App
*System-wide append-only compliance engine capturing mutations.*

### 🏗️ Model Boundaries & Fields
*   **`AuditLog`**
    *   Fields:
        *   `user` (ForeignKey to `users.User`, protection enforced).
        *   `action` (Choices: `CREATE`, `UPDATE`, `DELETE`, `CONFIRM`, `CANCEL`, `VOID`, `REVERSE`).
        *   `entity_type` (CharField, e.g., 'SALE', 'MORTALITY', 'BIRD_MOVEMENT').
        *   `entity_id` (PositiveIntegerField).
        *   `changed_values` (JSONField, nullable) → Tracks structural delta dictionaries (e.g., `{"field": {"from": x, "to": y}}`).
        *   `timestamp` (DateTimeField, auto_now_add=True).

### ⚙️ Service Layer (`audit/services.py`)
*   `log_event(user, action, entity, delta=None)`: Writes an entry to the audit log dataset.
    *   *Constraint*: Immutability is strictly enforced; updates and deletions are blocked by query layer routing.

---

## 📂 7. `web` App
*The clean presentation layer housing native Django views, forms, and templates.*

### 🏗️ Architectural Pattern
**Views contain no business rules or state-changing operations.** They function purely as routing components:
1.  Validate HTTP form criteria.
2.  Pass native primitives (e.g., IDs, strings, decimals) to underlying **Service functions**.
3.  Map execution responses/errors into clean template contexts.

```text
[HTTP Request] ──> web.views ──> [Form Validation] ──> Calls farm/sales/finance Service ──> [Context Render]
```

### 🛠️ Example Clean View Implementation Blueprint
```python
# web/views/farm.py
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from farm.services import record_mortality

@login_required
def log_mortality_view(request, batch_id):
    batch = get_object_or_404(Batch, id=batch_id)
    if request.method == "POST":
        qty = int(request.POST.get('quantity', 0))
        date = request.POST.get('date')
        
        try:
            # Views do not run inventory verification checks; the service manages the atomic transaction boundary.
            record_mortality(batch_id=batch.id, qty=qty, date=date, user=request.user)
            return redirect('web:batch_detail', batch_id=batch.id)
        except ValueError as error:
            # Captures validation limits (e.g., mortality exceeding live birds) safely for display
            return render(request, 'web/farm/mortality_form.html', {'batch': batch, 'error': str(error)})
```
