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
[HTTP Request] → web.views → [Form/input validation] → Service function (owning app)
                                                              ↓
                                                     Models / Query layer (owning app)
                                                              ↓
                                                          Database
```

The system models real business **events** (a sale, a mortality, a payment), not spreadsheet columns or UI fields. Any originating spreadsheet or draft is a source of requirements, never a schema.

### 1.1 View Pattern (canonical shape, no code)

A view: validates HTTP-level input (types, required fields), calls one service function with plain primitives (IDs, strings, decimals, dates — never ORM objects passed across the boundary carelessly), and either redirects/renders success or catches the service's validation error and re-renders with that message. The view does **not** re-implement any check the service already performs (e.g. a view must not pre-check "is there enough stock" before calling `confirm_sale` — that check belongs to the service, and duplicating it invites drift between the two). This is deliberate: the service is the single place a rule is enforced, so the view can never be an alternate path that skips it.

The same goes for permissions: the view never decides who is allowed to do an action. The service does, as its very first step (§2.9, §3.4). A view may hide a button the user is not allowed to use, but that is only a convenience; the real protection is in the service. Views handle two kinds of failure differently: a validation error becomes a message on the form, and a `PermissionDenied` becomes a 403 page.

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

### 2.9 The Authorization Rule

**Every user-facing service that mutates data checks permission first, before it opens a transaction, takes a lock, or writes anything.**

- The check is one line: `users.services.authorize(user, "<app>.<permission>")` (§3.4.1).
- The order inside every mutating service is always: **authorize → open `transaction.atomic()` → validate and lock → write → audit → commit.** A denied request fails immediately and touches nothing.
- Services check **permissions**, never **roles**. Roles (Farm Manager, Sales Staff, and so on) are only bundles of permissions, defined in one place (§3.4.4), so changing what a role can do never requires changing service code.
- Only the outermost service checks. Internal functions that other services call (`post_bird_movement`, `acquire_batch_lock`, `reverse_sale_payments`, `audit.log_event`, `audit_user_session`) do not check permission themselves. They are internal and are never called from views.
- Every mutating service takes the acting user as a required argument named `user`.

---

## 3. `users` App

*Identity, authentication, permissions, and system access profiles.*

### 3.1 Data Model

**`User`** — a custom-overridden subclass or proxy of Django's base identity model.
- Enforces an immutable relation constraint (`on_delete=PROTECT`) on every downstream transactional model that references it (Sales, Payments, MortalityRecords, etc.), so operational history can never be orphaned.

### 3.2 Services (`users/services.py`)

**`assign_user_permissions(target_user_id, group_id, user)`**
- **Permission:** `users.manage_users`
- Configures security-group membership for a user.
- Atomic + audited.

**`deactivate_user(target_user_id, user)`**
- **Permission:** `users.manage_users`
- Disables login without deleting the account, preserving referential integrity of every historical record that points at it.
- There is no `delete_user()` service in V1 — deletion is prohibited while historical relationships exist.
- Atomic + audited.

**`audit_user_session(user_id, action_type)`**
- **Permission:** none. Internal, called by the login/logout handlers.
- Tracks user interactions with non-transactional system boundaries (logins, view access) — a lighter-weight companion to full business-mutation auditing, still routed through `audit`.

### 3.3 Derived values
None — `users` computes no business figures.

### 3.4 Permissions & Roles

**In short:** Django gives every model four built-in permissions (`add`, `change`, `delete`, `view`). We add a few custom ones for actions that are not plain create/edit, such as `confirm_sale`. Permissions are bundled into **roles** (Django Groups). A user is given a role and inherits its permissions. Before doing anything, every service asks one question: "does this user hold this permission?"

Roles are created by a one-time setup step (a data migration or management command) so every environment gets identical roles. The Admin role is a normal group that holds every permission below.

#### 3.4.1 `authorize(user, perm, obj=None)` (`users/services.py`)
- **Purpose:** the single permission check that every user-facing mutating service calls as its first line.
- **Behavior:** returns nothing if allowed. Raises Django's `PermissionDenied` if the user is inactive or does not hold `perm`.
- **`perm`** is written `<app>.<codename>`, for example `sales.confirm_sale`.
- **`obj`** is accepted but **ignored in V1**. It is there so record-level rules can be added later (§3.4.7). V1 must call Django's `has_perm` without the object, because Django's default backend answers "no" whenever an object is passed.
- Read-only helper: no transaction, no audit entry.

#### 3.4.2 What happens on denial
- The service raises `PermissionDenied`. The view turns it into a 403 page. Validation errors are a different exception and become form messages.
- Denials are recorded with standard Python logging (user, permission, service name). They are not written to `AuditLog`, which stays a record of successful mutations only.

#### 3.4.3 Custom permissions
Defined with `Meta.permissions` on the named model. Everything not listed here uses Django's standard `add_*` / `change_*` / `view_*` permissions.

| Permission | Defined on | Meaning |
|---|---|---|
| `users.manage_users` | `User` | assign roles, deactivate users |
| `farm.record_mortality` | `MortalityRecord` | record bird deaths |
| `farm.quarantine_stock` | `QuarantineRecord` | start a quarantine |
| `farm.release_quarantine` | `QuarantineRecord` | release birds from quarantine |
| `farm.adjust_stock` | `BirdMovement` | manual stock corrections |
| `sales.confirm_sale` | `Sale` | confirm a draft sale (consumes stock) |
| `sales.cancel_sale` | `Sale` | cancel a sale |
| `finance.execute_transfer` | `Transfer` | move money between accounts |

#### 3.4.4 Roles

| Role | Purpose |
|---|---|
| Admin | Everything, including users and roles |
| Farm Manager | All farm actions: products, batches, adjustments, releasing quarantine |
| Farm Staff | Day-to-day farm recording: mortality and starting quarantine |
| Sales Manager | All sales actions, including confirm and cancel |
| Sales Staff | Customers, draft sales, sale items, recording customer payments. Cannot confirm or cancel |
| Accountant | Expenses, transfers, financial accounts |
| Viewer | Read-only, including the audit log |

#### 3.4.5 Service-to-permission matrix

| Service | Permission | Roles granted |
|---|---|---|
| `assign_user_permissions` | `users.manage_users` | Admin |
| `deactivate_user` | `users.manage_users` | Admin |
| `create_customer` | `crm.add_customer` | Admin, Sales Manager, Sales Staff |
| `update_customer` | `crm.change_customer` | Admin, Sales Manager, Sales Staff |
| `link_user_account` | `crm.change_customer` | Admin, Sales Manager, Sales Staff |
| `create_product` | `farm.add_product` | Admin, Farm Manager |
| `update_product` | `farm.change_product` | Admin, Farm Manager |
| `create_batch` | `farm.add_batch` | Admin, Farm Manager |
| `change_batch_status` | `farm.change_batch` | Admin, Farm Manager |
| `adjust_stock` | `farm.adjust_stock` | Admin, Farm Manager |
| `record_mortality` | `farm.record_mortality` | Admin, Farm Manager, Farm Staff |
| `quarantine_stock` | `farm.quarantine_stock` | Admin, Farm Manager, Farm Staff |
| `release_quarantine` | `farm.release_quarantine` | Admin, Farm Manager |
| `create_draft_sale` | `sales.add_sale` | Admin, Sales Manager, Sales Staff |
| `add_sale_item` | `sales.change_sale` | Admin, Sales Manager, Sales Staff |
| `confirm_sale` | `sales.confirm_sale` | Admin, Sales Manager |
| `cancel_sale` | `sales.cancel_sale` | Admin, Sales Manager |
| `record_customer_payment` | `finance.add_payment` | Admin, Sales Manager, Sales Staff |
| `record_expense` | `finance.add_expense` | Admin, Accountant |
| `execute_transfer` | `finance.execute_transfer` | Admin, Accountant |
| `create_financial_account` | `finance.add_financialaccount` | Admin, Accountant |
| `deactivate_financial_account` | `finance.change_financialaccount` | Admin, Accountant |

**Internal functions with no permission check** (called only by other services, never by views): `post_bird_movement`, `acquire_batch_lock`, `reverse_sale_payments`, `audit.log_event`, `audit_user_session`. The permission sits on the outer action. For example, `confirm_sale` requires `sales.confirm_sale`, and the stock movement it posts internally does not need a second permission. This is what stops Sales Managers needing direct ledger-write rights.

#### 3.4.6 Looking at data (screen-level checks)
Permissions to **look** at things are Django's built-in `view_*` permissions (`view_sale`, `view_batch`, and so on). They are checked by the `web` layer before a screen is shown, using Django's own `permission_required`, not by services.

Why here: services read across apps internally (for example `crm` reads sales totals to compute a customer balance). If those internal reads required `view_sale`, a Sales Staff member opening a customer's balance would be blocked just because of how the code is organized. Users only ever see data through screens, so checking at the screen loses no protection.

| Role | May view |
|---|---|
| Admin | Everything |
| Farm Manager, Farm Staff | Products, batches, stock movements, mortality, quarantine |
| Sales Manager, Sales Staff | Customers, sales, payments, products, batches (to see available stock) |
| Accountant | Finance (accounts, transactions, payments, expenses, transfers), sales, customers, batches |
| Viewer | Everything, including the audit log |

The audit log is viewable by Admin and Viewer only.

#### 3.4.7 Later: record-level scoping (not built in V1)
V1 has no per-branch or per-owner rules, and nothing in V1 blocks adding them. When needed, `authorize` gets a custom permission backend that understands the record, and service call sites pass the record they are acting on as `obj`. Because each service has exactly one `authorize` line at the top, the change stays contained. Fields such as `branch` can be added to models later without redesign.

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

**`create_customer(data, user)`**
- **Permission:** `crm.add_customer`
- Atomically initializes a `Customer` row from the given field data and dispatches an audit log entry in the same transaction.
- Atomic + audited.

**`update_customer(customer_id, changes, user)`**
- **Permission:** `crm.change_customer`
- Updates the given fields; `changes` is used to build the audit diff (`{"field": {"from": x, "to": y}}`) computed inside the same transaction as the write.
- Atomic + audited.

**`link_user_account(customer_id, account_user_id, user)`**
- **Permission:** `crm.change_customer`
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
- **Permission:** none. Internal, callable only from other services (`farm`, `sales`), never from views.
- The **sole secure gateway** for mutating flock size. No app — including `sales` — ever calls `BirdMovement.objects.create()` directly; this function is the only permitted write path, and that restriction is enforced by code convention/review, not just documentation.
- Atomic + audited.

**`acquire_batch_lock(batch_id)`**
- **Permission:** none. Internal, callable only from other services.
- Executes a `select_for_update()` query on the target batch inside the caller's transaction.
- Purpose: prevents racing double-allocations or overselling under concurrent requests. Called by any service that is about to check-then-consume `available_quantity` (`confirm_sale` in `sales`, `quarantine_stock` here) — the lock, the check, and the write all happen inside one transaction so no second request can slip in between the check and the write.

**`create_batch(product_id, code, initial_qty, start_date, user, notes=None)`**
- **Permission:** `farm.add_batch`
- **(Atomic)** Creates the `Batch` row → calls `post_bird_movement(type=INITIAL, quantity=+initial_qty)` → logs to `audit`.

**`quarantine_stock(batch_id, qty, reason, user)`**
- **Permission:** `farm.quarantine_stock`
- **(Atomic & Locked)** Acquires the batch lock → evaluates current `available_quantity` → validates `qty <= available_quantity` → writes `QuarantineRecord(status=ACTIVE)` → logs to `audit`.
- Does **not** create a `BirdMovement` — the birds are still physically alive, just temporarily unavailable for sale. This is what keeps `live_quantity` and `available_quantity` as two genuinely distinct figures.

**`release_quarantine(quarantine_id, qty, user)`**
- **Permission:** `farm.release_quarantine`
- **(Atomic)** Validates `qty <= active_quarantine_qty` for that record → deducts the quantity from the record or transitions it to `status=RELEASED` (and sets `end_date`) if fully released → logs to `audit`.
- Does not create a `BirdMovement` — those birds were already counted as live; release only changes the derived `available_quantity`.

**`record_mortality(batch_id, qty, date, user, cause=None)`**
- **Permission:** `farm.record_mortality`
- **(Atomic & Locked)** Acquires the batch lock → validates `qty > 0` and `qty <= live_quantity` → creates `MortalityRecord` → calls `post_bird_movement(type=MORTALITY, quantity=-qty, reference_id=mortality_record.id)` → logs to `audit`.

**`create_product(name, sku, user)`**
- **Permission:** `farm.add_product`
- Creates a `Product` with `is_active=True`. `sku` must be unique.
- Atomic + audited.

**`update_product(product_id, changes, user)`**
- **Permission:** `farm.change_product`
- Updates product fields, including `is_active` to deactivate. `changes` is used to build the audit diff.
- Atomic + audited.

**`change_batch_status(batch_id, new_status, user)`**
- **Permission:** `farm.change_batch`
- Moves a batch between `PLANNED`, `ACTIVE`, `COMPLETED`, `CANCELLED`. The allowed transitions are a business decision to confirm (for example, `CANCELLED` should probably never return to `ACTIVE`).
- Atomic + audited.

**`adjust_stock(batch_id, signed_qty, reason, user)`**
- **Permission:** `farm.adjust_stock`
- Manual stock correction, such as a recount or a compensating entry.
- **(Atomic & Locked)** Acquires the batch lock → validates `signed_qty` is nonzero and that a negative adjustment would not push `available_quantity` below zero → calls `post_bird_movement(type=ADJUSTMENT)` with `reason` in the notes → logs to `audit`.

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
- **Permission:** `sales.add_sale`
- Initiates a `Sale` shell in `DRAFT` status, no items yet.
- Atomic + audited.

**`add_sale_item(sale_id, product_id, batch_id, qty, unit_price, user)`**
- **Permission:** `sales.change_sale`
- Preconditions: sale is `DRAFT`; `batch.product_id == product_id`; `qty > 0`; `unit_price >= 0`.
- Computes and stores `line_total` server-side.
- Atomic + audited.

**`confirm_sale(sale_id, user)`**
- **Permission:** `sales.confirm_sale`
- **(Atomic Transaction & Locked)**
  1. Calls `farm.services.acquire_batch_lock()` for every batch referenced by the sale's items.
  2. Verifies each item's `quantity <= batch.available_quantity`.
  3. Sets `status = CONFIRMED`.
  4. Calls `farm.services.post_bird_movement()` for each line item (`type=SALE`, `quantity=-item.quantity`, `reference_id` tied to that `SaleItem`) — `sales` never writes a `BirdMovement` row itself.
  5. Logs to `audit`.
- This is the canonical example of a multi-app atomic operation: the lock, the validation, the status change, every per-item movement call, and the audit entry are all one transaction — a failure anywhere rolls back the whole confirmation, including any movements already posted for earlier items in the loop.

**`cancel_sale(sale_id, user)`**
- **Permission:** `sales.cancel_sale`. The stock and payment reversals it triggers are internal and need no further permission.
- **(Atomic)**
  1. Sets `status = CANCELLED`.
  2. If the sale had already been `CONFIRMED` (stock was already consumed), posts offsetting compensating movements through `farm.services.post_bird_movement()` (`type=ADJUSTMENT`, positive quantity per item) — never edits the original `SALE` movements.
  3. Calls `finance.services.reverse_sale_payments()` for any payments already recorded against the sale (see `finance` §7.3 — this is a decision point flagged for confirmation, §9.1).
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
- **Permission:** `finance.add_payment`
- **(Atomic)**
  1. Locks the `Sale` record.
  2. Validates `amount <= sale.outstanding_balance` (V1 rejects overpayment — no customer credit/wallet concept yet).
  3. Creates a `FinancialTransaction` (`direction=IN`, `type=CUSTOMER_PAYMENT`).
  4. Creates the child `Payment` row tied to that transaction.
  5. Logs to `audit`.

**`record_expense(amount, account_id, category, user, batch_id=None)`**
- **Permission:** `finance.add_expense`
- **(Atomic)** Creates a `FinancialTransaction` (`direction=OUT`, `type=EXPENSE`) → creates the linked `Expense` detail row → logs to `audit`.

**`execute_transfer(source_account_id, dest_account_id, amount, user)`**
- **Permission:** `finance.execute_transfer`
- **(Atomic)** Creates an `OUT` transaction on the source account → creates an `IN` transaction on the destination account → binds both to a single `Transfer` row → logs to `audit`.
- Both legs and the `Transfer` record are created together; a failure on either leg rolls back the whole transfer.

**`create_financial_account(name, type, opening_balance, user)`**
- **Permission:** `finance.add_financialaccount`
- Creates a `FinancialAccount` (`is_active=True`).
- Atomic + audited.

**`deactivate_financial_account(account_id, user)`**
- **Permission:** `finance.change_financialaccount`
- Sets `is_active=False`. Accounts referenced by any transaction are never deleted.
- Atomic + audited.

**`reverse_sale_payments(sale_id, user)`**
- **Permission:** none. Internal, called only by `sales.cancel_sale`.
- Reverses the payments recorded against a cancelled sale. The exact mechanism is the open decision in §9.1.
- Runs inside the caller's atomic block; audited.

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
- **Permission:** none. Internal, called only by other services, never from views.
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

- **Sales Staff and confirming sales** (§3.4.5): V1 makes `confirm_sale` and `cancel_sale` manager-only. If that becomes friction on a small farm, the fix is one change to the role: grant `sales.confirm_sale` to Sales Staff. No service code changes.
- **Services added to make the roles usable**: `create_product`, `update_product`, `change_batch_status`, `adjust_stock` (farm) and `create_financial_account`, `deactivate_financial_account`, `reverse_sale_payments` (finance). The roles refer to these actions but earlier drafts did not define them. Remove or adjust any you would rather scope out of V1.
- **Storefront self-service linking** (`link_user_account`): in V1 only staff holding `crm.change_customer` can link an account. When customers sign up themselves, that flow needs its own rule, to be decided with the storefront.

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

1. `users` — accounts/authentication, `authorize()`, custom permissions, and the role groups (§3.4)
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
16. Cross-app wiring review (confirm every service-to-service call listed above is actually routed through the named service, never a direct model write, and that every user-facing mutating service starts with `authorize()`)
17. Derived-value functions (all of §§3–8's "Derived Properties" sections)
18. Business-rule/invariant tests, keyed to §10's acceptance scenario, plus a permission test per role against the §3.4.5 matrix
19. `web` — views/templates wired to services, per the pattern in §1.1
20. Historical data migration + reconciliation (if migrating from a prior spreadsheet)

Core milestone chain: **Customer → Sale → Inventory → Payment → Finance → Audit**, with Batch/Mortality/Quarantine underneath Inventory.
