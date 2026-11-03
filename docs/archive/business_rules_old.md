Business Rules — Farm Sales, Inventory, Customers & Finance V1

1. Purpose

This document defines the business rules and invariants for Version 1 of the farm business management system.

V1 is a Django application with:

- Customers / CRM
- Product catalog
- Farm batches
- Inventory
- Mortality tracking
- Quarantine tracking
- Sales
- Payments
- Finance / money movement
- Audit logging

The system must model real business events rather than reproduce the spreadsheet structure directly.

The spreadsheet is treated as a prototype/reference for business requirements, not as the database design.

---

2. Core Architectural Principles

2.1 One source of truth

PostgreSQL-backed Django domain models are the authoritative source of business data.

The UI must never be authoritative for:

- prices
- totals
- customer balances
- inventory quantities
- payment status
- financial balances
- permissions

The server determines these values.

---

2.2 Business events instead of manual counters

Important changes should be represented by records/events rather than manually mutating summary fields.

Examples:

- A sale creates sale records and inventory movement.
- A mortality creates a mortality record and stock reduction.
- A quarantine creates a quarantine record and reduces sellable stock.
- A payment creates a payment record and corresponding financial movement.
- An expense creates an expense record and corresponding financial movement.

---

2.3 Derived values should be derived

Do not independently store values such as:

- customer total purchases
- customer total paid
- customer outstanding balance
- sale subtotal
- sale total paid
- sale outstanding balance
- sale payment status
- batch live quantity
- batch quarantined quantity
- batch available quantity
- mortality rate

unless a later performance optimization explicitly requires cached/denormalized values.

Derived values must come from authoritative records.

---

2.4 Financial and inventory records are auditable

Important posted records should not be silently deleted.

Prefer:

- cancellation
- void
- reversal
- adjustment

over destructive deletion.

---

2.5 Business operations are atomic

Multi-step operations must use database transactions.

Examples:

- create sale + create items + reduce inventory + audit
- record mortality + create inventory movement + audit
- record payment + create financial transaction + audit
- transfer money + create both sides of the transfer + audit

If one required operation fails, all related changes should roll back.

---

3. Core Domain Entities

V1 contains:

User
Customer

Product
Batch

InventoryMovement
MortalityRecord
QuarantineRecord

Sale
SaleItem
Payment

FinancialAccount
FinancialTransaction
Expense

AuditLog

---

4. User Rules

Django's User model is the source of identity.

Every business-changing action should be attributable to the authenticated user.

Examples:

- who created a sale
- who recorded a payment
- who recorded mortality
- who quarantined stock
- who created an expense
- who adjusted inventory
- who cancelled a transaction

User deletion should normally be prohibited while historical records depend on that user.

Use "PROTECT" or equivalent behavior for historical relationships.

---

5. Customer Rules

A customer may have many sales.

Customer 1 ──── N Sale

Customer information includes:

- name
- phone
- email
- address
- notes
- created timestamp
- updated timestamp

Customer financial totals are derived.

Total purchases

SUM(customer's sale totals)

Total paid

SUM(customer's payments)

Outstanding balance

total purchases - total paid

A customer's balance must not be manually entered.

A customer can exist in the CRM without having an online-store account.

A future online account should link to an existing customer instead of creating a duplicate customer whenever identity can be established.

---

6. Product Rules

A product represents something the business sells.

A product may have many batches.

Product 1 ──── N Batch

Examples:

- Broiler Chicken
- Eggs
- Spent Layers

A product may not be deleted if historical records depend on it.

Prefer an "active" flag for products that are no longer sold.

A product's price must be determined by server-side business logic.

The browser must never be trusted to determine the final price.

---

7. Batch Rules

A batch represents a physical production population.

A batch belongs to exactly one product.

Batch ──── 1 Product

A batch has:

- unique code
- product
- start date
- initial quantity
- status
- notes

Suggested statuses:

PLANNED
ACTIVE
COMPLETED
CANCELLED

Batch codes must be unique.

A historical batch should not be deleted.

---

8. Inventory Principles

Inventory is ledger-driven.

Do not scatter direct quantity mutations throughout the codebase.

Stock-changing actions must go through inventory/domain services.

Examples:

record_initial_stock()
record_sale_stock()
record_mortality()
record_adjustment()

Inventory movement quantity is signed:

+1000
-20
-7
+5

Positive quantities increase stock.

Negative quantities decrease stock.

---

9. Inventory Movement Rules

An inventory movement belongs to a batch.

Movement types initially include:

INITIAL
SALE
MORTALITY
ADJUSTMENT

Each movement should record:

- batch
- quantity
- movement type
- reference
- notes
- created_by
- created_at

Every inventory movement must be attributable to a user.

Inventory movement history should be immutable after posting.

Corrections should be made with a compensating/reversal movement rather than editing historical movement quantities.

---

10. Batch Stock Calculations

Live quantity

SUM(all inventory movements for the batch)

Example:

Initial       +1000
Mortality        -7
Sale            -20
Adjustment       -3
--------------------
Live            970

---

11. Quarantine Rules

Quarantine represents birds that are physically alive but temporarily unavailable for sale.

Quarantine must NOT reduce total live stock.

Example:

Live birds:       1000
Quarantined:        20
Available for sale: 980

A quarantine record contains:

- batch
- quantity
- start date
- end date
- reason
- status
- notes
- created_by
- created_at

Statuses:

ACTIVE
RELEASED

A future implementation may add more states, but V1 does not need them.

---

11.1 Creating quarantine

The requested quantity must not exceed current available stock.

Example:

Live = 1000
Quarantined = 50
Available = 950

Attempt to quarantine 951
→ reject

Creating quarantine does not create a mortality movement.

Creating quarantine does not reduce live quantity.

Creating quarantine reduces sellable quantity.

---

11.2 Releasing quarantine

A release must not exceed the quantity currently under active quarantine.

Example:

Active quarantine = 30

Release 10
→ allowed

Active quarantine = 20

Releasing quarantine increases available-for-sale quantity.

It does not create new live stock because the birds were already part of the live population.

---

12. Mortality Rules

Mortality represents actual physical loss of birds.

A mortality record contains:

- batch
- quantity
- date
- optional cause
- notes
- created_by
- created_at

Recording mortality must:

1. Validate available live stock.
2. Create the mortality record.
3. Create a negative inventory movement.
4. Create an audit record.

All four operations must occur atomically.

---

12.1 Mortality cannot exceed live stock

Example:

Live stock = 50

Record mortality = 51
→ reject

Mortality of zero is invalid.

Negative mortality is invalid.

---

13. Health

Health tracking is intentionally excluded from V1.

V1 includes:

- mortality
- quarantine

but does not include:

- health records
- symptoms
- treatments
- diagnoses
- medication tracking

Those can be introduced in a later version without changing the core inventory architecture.

---

14. Available Stock

For V1:

Live quantity
-
Active quarantined quantity
=
Available quantity

Therefore:

available_quantity = live_quantity - quarantined_quantity

Available quantity may never be negative.

---

15. Sales Rules

A sale represents a business sale to a customer.

A sale belongs to exactly one customer.

Customer 1 ──── N Sale

A sale contains one or more sale items once confirmed.

A sale includes:

- sale number
- customer
- date
- channel
- status
- discount
- notes
- created_by
- timestamps

Suggested channels:

DIRECT
PHONE
WHATSAPP
ONLINE

Future channels may be added.

---

16. Sale Status

Sale status and payment status are different concepts.

Sale statuses initially:

DRAFT
CONFIRMED
CANCELLED

Payment status is derived from payments.

Do not use:

PAID
PARTIAL
UNPAID

as the sale's core lifecycle status.

---

17. Sale Items

A sale contains one or more sale items.

A sale item contains:

- sale
- product
- batch
- quantity
- unit price
- line total

The rule is:

line total = quantity × unit price

Quantity must be greater than zero.

Unit price must not be negative.

Line total must be calculated server-side.

The frontend may display a proposed total but Django must calculate and validate the authoritative total.

---

18. Sale Item Product/Batch Rule

A sale item references both:

Product
Batch

The selected batch must belong to the same product.

Invalid:

Product = Eggs
Batch = Broiler Batch

This must be rejected.

---

19. Sale Confirmation Rules

A sale cannot be confirmed if:

- it has no items
- an item has invalid quantity
- the item references an invalid product/batch combination
- insufficient available inventory exists
- required customer information is missing
- the sale violates another business constraint

When a sale is confirmed:

1. Validate all items.
2. Validate available inventory.
3. Create/confirm sale.
4. Create the required inventory movements.
5. Create audit record.

All operations must be atomic.

---

20. Sale Inventory Rule

A confirmed sale decreases available stock.

Example:

Live = 100
Quarantine = 10
Available = 90

Sell 20

Live = 80
Quarantine = 10
Available = 70

The sale must never consume quarantined stock.

The system must reject:

Requested quantity > available quantity

---

21. Payment Rules

Payment and financial transaction are different models.

Payment answers:

«How much did the customer pay toward the sale?»

FinancialTransaction answers:

«What money actually moved through the business's financial accounts?»

Therefore:

Sale
 └── Payment
       └── FinancialTransaction
             └── FinancialAccount

This relationship is used in V1.

---

22. Payment Model Rules

A payment belongs to a sale.

Payment contains:

- sale
- amount
- payment method
- reference
- paid timestamp
- notes
- received_by
- created_at

Payment amount must be greater than zero.

Payment amount must not exceed the sale's current outstanding balance in V1.

Overpayment, customer credit balances, and wallet balances are deferred to a later version.

---

23. Payment Status

Payment status is derived.

Paid = SUM(all payments for the sale)

Then:

Paid = 0
→ UNPAID

Paid > 0 and Paid < Sale Total
→ PARTIAL

Paid >= Sale Total
→ PAID

In V1, because overpayment is rejected:

Paid = Sale Total

is the maximum normal state.

---

24. Sale Financial Calculations

Subtotal

SUM(all sale item line totals)

Total

subtotal - discount

Amount paid

SUM(all payments)

Outstanding balance

total - amount paid

All monetary values must use "Decimal", not floating point.

---

25. Finance V1

Finance is included in V1 to capture actual money movement from the beginning.

V1 finance is intentionally not a full accounting/general-ledger system.

It provides:

- financial accounts
- incoming money
- outgoing money
- transfers between accounts
- linkage to payments
- linkage to expenses

---

26. Financial Account Rules

A financial account represents a place where business money is held.

Examples:

Cash
Bank
POS

A FinancialAccount contains:

- name
- account type
- opening balance
- active status
- timestamps

Suggested account types:

CASH
BANK
POS

Accounts used by historical transactions must not be deleted.

Prefer deactivation.

---

27. Financial Transaction Rules

A financial transaction records actual money movement.

Examples:

Customer payment
Expense payment
Cash deposit
Bank withdrawal
Transfer

It contains:

- account
- transaction type
- amount
- date
- reference
- description
- source/reference information
- created_by
- created_at

Amount must be greater than zero.

Direction must be explicit.

Suggested transaction directions:

IN
OUT

---

28. Payment → Finance Rule

When a customer payment is recorded:

Payment
+
FinancialTransaction(IN)
+
AuditLog

must be created together.

Example:

Sale = ₦100,000
Customer pays ₦40,000 by bank transfer

Payment:
₦40,000

FinancialTransaction:
BANK +₦40,000

This makes the money movement visible immediately.

---

29. Expense → Finance Rule

Expenses should be part of Finance V1.

An expense represents a business cost.

An expense contains:

- date
- description
- category
- amount
- optional batch
- account
- notes
- created_by
- timestamps

An expense creates:

Expense
+
FinancialTransaction(OUT)
+
AuditLog

atomically.

Example:

Feed expense = ₦50,000

Expense:
₦50,000

FinancialTransaction:
BANK -₦50,000

---

30. Expense Categories

Use a controlled category model or controlled choices instead of arbitrary free text.

Examples:

Feed
Transportation
Health
Utilities
Consumables
Rent
Wages
Other

Categories can be expanded later.

---

31. Finance Balance

For a financial account:

Current balance =
opening balance
+ incoming transactions
- outgoing transactions

Do not manually maintain the balance in V1.

Derive it from the transaction history.

---

32. Transfers

A transfer is money moved from one financial account to another.

Example:

Bank → Cash
₦50,000

The resulting movements are:

Bank
-₦50,000

Cash
+₦50,000

The two movements must belong to one transfer operation/reference.

The operation must be atomic.

A transfer must not count as business revenue or expense.

This is critically important.

---

33. Revenue vs Cash Flow

Do not confuse:

Revenue

with:

Cash received

Example:

Sale = ₦100,000
Paid today = ₦40,000

Revenue:

₦100,000

Cash received:

₦40,000

Outstanding:

₦60,000

The system must preserve those as separate concepts.

---

34. Profit vs Cash Flow

Profit is not:

cash received - cash spent

Profit is based on business revenue and costs.

V1 reporting should keep these concepts separate:

Sales revenue
Expenses
Profit
Cash received
Cash spent
Net cash movement

A proper accrual accounting/general-ledger implementation can be added later.

---

35. Audit Rules

All important state-changing operations must create an AuditLog.

Examples:

CREATE
UPDATE
DELETE
CONFIRM
CANCEL
VOID
REVERSE

Important events should include:

- customer creation/update
- product creation/update
- batch creation/update
- mortality
- quarantine
- quarantine release
- inventory adjustment
- sale creation
- sale confirmation
- sale cancellation
- payment
- expense
- financial transaction
- transfer

---

36. Audit Information

AuditLog should capture:

- user
- action
- entity type
- entity ID
- timestamp
- changed values where applicable

For updates:

{
  "phone": {
    "from": "08000000000",
    "to": "08100000000"
  }
}

Audit records should be append-only.

Historical audit records should not be casually edited or deleted.

---

37. Deletion Rules

Avoid destructive deletion for posted business records.

Do not physically delete:

Sale
Payment
FinancialTransaction
InventoryMovement
MortalityRecord
QuarantineRecord
Expense

once they form part of the business history.

Instead use:

CANCELLED
VOIDED
REVERSED

where appropriate.

---

38. Correction Rules

Incorrect historical data should generally be corrected by recording a compensating transaction/event.

Example:

Incorrect inventory movement:

+100

Correction:

-100

Then:

+95

rather than editing the original history invisibly.

This preserves the audit trail.

---

39. Service Layer Rules

Views should not contain complex business logic.

Preferred flow:

View
 ↓
Service
 ↓
Models / Query Layer
 ↓
Database

Examples:

farm/services/
    batches.py
    mortality.py
    quarantine.py

inventory/services/
    stock.py
    availability.py

sales/services/
    create_sale.py
    confirm_sale.py
    cancel_sale.py
    record_payment.py

finance/services/
    record_expense.py
    record_transfer.py
    record_financial_transaction.py

Services enforce the business invariants.

---

40. Direct Model Mutation Rule

Do not allow arbitrary application code to directly create important business records when doing so could bypass rules.

Bad:

InventoryMovement.objects.create(...)

from random application code.

Preferred:

record_mortality(...)
record_sale(...)
reserve_or_consume_stock(...)
record_payment(...)
record_expense(...)
record_transfer(...)

Services become the controlled entry points.

---

41. Transaction Boundaries

Use "transaction.atomic()" around multi-record business operations.

Examples:

Mortality

MortalityRecord
+
InventoryMovement
+
AuditLog

Quarantine

QuarantineRecord
+
AuditLog

Sale

Sale
+
SaleItems
+
InventoryMovements
+
AuditLog

Payment

Payment
+
FinancialTransaction
+
AuditLog

Expense

Expense
+
FinancialTransaction
+
AuditLog

Transfer

Transfer operation
+
Account OUT movement
+
Account IN movement
+
AuditLog

---

42. Concurrency Rules

Inventory operations must be protected against simultaneous updates.

Example:

Available stock = 10

Customer A tries to buy 8
Customer B tries to buy 5

Both requests must not succeed.

The inventory allocation/check operation must occur inside a proper database transaction with appropriate row-level locking.

This prevents overselling.

---

43. Online Store Future Compatibility

Although the online store is not part of V1, V1 must not block it.

Sales should have a "channel" field.

At minimum:

DIRECT
PHONE
WHATSAPP
ONLINE

The future online store will create the same underlying business records:

Customer
Sale
SaleItem
Payment
Inventory movement
Financial transaction

rather than creating a parallel business database.

---

44. Future Online Inventory Reservation

When the online store is added, cart contents should not permanently reduce stock.

Future flow:

Cart
 ↓
Checkout
 ↓
Inventory Reservation
 ↓
Payment
 ↓
Confirmed Sale
 ↓
Inventory Consumption

Abandoned/failed orders release reservations.

Quarantined stock must remain unavailable to online customers.

---

45. Future Customer Account

A customer may exist in CRM without a login.

Later:

Customer
   │
   └── User Account

This allows existing offline customers to create online accounts without duplicating their customer histories.

---

46. V1 Reporting Rules

V1 reporting should derive from transactional data.

Important reports:

Sales

Total sales
Paid sales
Outstanding sales
Sales by customer
Sales by product
Sales by batch

Customers

Total purchases
Total paid
Outstanding balance
Purchase history

Inventory

Live stock
Quarantined stock
Available stock
Stock movements
Mortality

Finance

Account balance
Money received
Money spent
Transfers
Expenses

Batch

Initial stock
Current live stock
Mortality
Quarantine
Sales

---

47. Data Integrity Rules Summary

The following must always hold:

quantity > 0 for positive business quantities

money amounts > 0

money uses Decimal

batch.code is unique

product.sku is unique

sale must have valid customer

confirmed sale must contain at least one item

sale item quantity > 0

sale item batch must belong to sale item product

mortality <= live stock

quarantine <= available stock

quarantine release <= active quarantine

sale quantity <= available stock

payment <= outstanding balance in V1

financial transaction amount > 0

account balances are derived from transactions

transfers do not count as revenue or expenses

payments are not themselves financial accounts

posted history is not destructively deleted

important mutations are attributable to a user

multi-record business operations are atomic

48. V1 Entity Relationship Summary
User
 ├── AuditLog
 ├── Sales created
 ├── Payments received
 ├── Mortality records
 ├── Quarantine records
 ├── Expenses
 └── Financial transactions

Customer
 └── Sale
      ├── SaleItem
      │    ├── Product
      │    └── Batch
      │
      └── Payment
            └── FinancialTransaction
                  └── FinancialAccount

Product
 └── Batch
      ├── InventoryMovement
      ├── MortalityRecord
      └── QuarantineRecord

Expense
 └── FinancialTransaction
      └── FinancialAccount

FinancialAccount
 └── FinancialTransaction

Transfer
 ├── OUT FinancialTransaction
 └── IN FinancialTransaction

Every important business record
 └── AuditLog


49. V1 Non-Goals
Do not build yet:
health records
treatments
full accounting/general ledger
taxes
payroll
online store
delivery management
customer wallets
overpayments
multi-company tenancy
microservices
Elasticsearch
complex event streaming
AI analytics
The architecture should allow them later without requiring the V1 model to be thrown away.
50. Recommended V1 Implementation Order
1. Accounts / authentication
2. Audit foundation
3. Customer
4. Product
5. Batch
6. Inventory movement
7. Mortality
8. Quarantine
9. Sale
10. SaleItem
11. Payment
12. FinancialAccount
13. FinancialTransaction
14. Expense
15. Transfers
16. Cross-domain services
17. Derived calculations
18. Business-rule tests
19. Django templates / UI
20. Spreadsheet data migration + reconciliation
The core milestone is:
Customer
   ↓
Sale
   ↓
Inventory
   ↓
Payment
   ↓
Finance
   ↓
Audit
with Batch/Mortality/Quarantine underneath Inventory.
51. V1 Completion Test
The first version is conceptually successful when the following scenario works correctly:
Create customer
        ↓
Create product
        ↓
Create batch with 1,000 birds
        ↓
Initial inventory = +1,000
        ↓
Quarantine 20
        ↓
Available = 980
        ↓
Record mortality of 5
        ↓
Live = 995
        ↓
Available = 975
        ↓
Create sale of 100 birds
        ↓
Inventory = 895 live
        ↓
Available = 875
        ↓
Sale total = ₦450,000
        ↓
Customer pays ₦200,000
        ↓
Payment = ₦200,000
        ↓
Outstanding = ₦250,000
        ↓
Financial account +₦200,000
        ↓
Audit trail records every operation
At that point you have a real, internally coherent business system—not merely CRUD screens.



