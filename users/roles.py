"""
Roles and the permissions each one holds (architecture doc §3.4.4, §3.4.5).

A role is a Django Group. This file is the only place that says what a role can
do. Services check permissions, never role names.

Only permissions of models that exist are listed. Each build step adds its own
lines here; `manage.py setup_roles` fails on a name that does not exist.
"""

ADMIN = "Admin"
FARM_MANAGER = "Farm Manager"
FARM_STAFF = "Farm Staff"
SALES_MANAGER = "Sales Manager"
SALES_STAFF = "Sales Staff"
ACCOUNTANT = "Accountant"
VIEWER = "Viewer"

_EDIT_CUSTOMERS = frozenset(
    {"crm.add_customer", "crm.change_customer", "crm.view_customer"}
)

_VIEW_PRODUCTS = frozenset({"farm.view_product"})
_EDIT_PRODUCTS = frozenset({"farm.add_product", "farm.change_product"}) | _VIEW_PRODUCTS

_VIEW_BATCHES = frozenset({"farm.view_batch"})
_EDIT_BATCHES = frozenset({"farm.add_batch", "farm.change_batch"}) | _VIEW_BATCHES
_VIEW_MOVEMENTS = frozenset({"farm.view_birdmovement"})
_VIEW_MORTALITY = frozenset({"farm.view_mortalityrecord"})
_RECORD_MORTALITY = frozenset({"farm.record_mortality"}) | _VIEW_MORTALITY
_MANAGE_MORTALITY = frozenset({"farm.void_mortality"}) | _RECORD_MORTALITY
_ADJUST_STOCK = frozenset({"farm.adjust_stock"})
_PLACE_BIRDS = frozenset({"farm.place_birds", "farm.void_placement"}) | _VIEW_MOVEMENTS
_VIEW_QUARANTINE = frozenset({"farm.view_quarantineevent"})
_START_QUARANTINE = frozenset({"farm.quarantine_stock"}) | _VIEW_QUARANTINE
_MANAGE_QUARANTINE = frozenset({"farm.release_quarantine"}) | _START_QUARANTINE

_VIEW_SALES = frozenset(
    {
        "sales.view_sale",
        "sales.view_saleitem",
        "sales.view_salereturn",
        "sales.view_salereturnitem",
        "sales.view_saleadjustment",
        "sales.view_customeropeningbalance",
    }
)
_EDIT_SALES = frozenset({"sales.add_sale", "sales.change_sale"}) | _VIEW_SALES
_CONFIRM_SALES = frozenset({"sales.confirm_sale", "sales.cancel_sale"}) | _EDIT_SALES
_MANAGE_RETURNS = frozenset({"sales.record_return", "sales.void_return"})
_MANAGE_ADJUSTMENTS = frozenset({"sales.record_adjustment", "sales.void_adjustment"})
_MANAGE_OPENING_BALANCES = frozenset(
    {"sales.record_opening_balance", "sales.void_opening_balance"}
)

_VIEW_LOCK = frozenset({"finance.view_periodlock"})
_SET_LOCK = frozenset({"finance.set_lock_date"}) | _VIEW_LOCK

_VIEW_ACCOUNTS = frozenset({"finance.view_financialaccount"})
_EDIT_ACCOUNTS = (
    frozenset({"finance.add_financialaccount", "finance.change_financialaccount"})
    | _VIEW_ACCOUNTS
)

_VIEW_PAYMENTS = frozenset({"finance.view_payment"})
_RECORD_PAYMENTS = frozenset({"finance.add_payment"}) | _VIEW_PAYMENTS
_VIEW_TRANSACTIONS = frozenset({"finance.view_financialtransaction"})
_VIEW_EXPENSES = frozenset({"finance.view_expense"})
_RECORD_EXPENSES = frozenset({"finance.add_expense"}) | _VIEW_EXPENSES
_VOID_EXPENSES = frozenset({"finance.void_expense"}) | _VIEW_EXPENSES
_VIEW_TRANSFERS = frozenset({"finance.view_transfer"})
_RECORD_TRANSFERS = frozenset({"finance.execute_transfer"}) | _VIEW_TRANSFERS
_VOID_TRANSFERS = frozenset({"finance.void_transfer"}) | _VIEW_TRANSFERS
_RECORD_REFUNDS = frozenset({"finance.record_refund"}) | _VIEW_PAYMENTS
_VOID_PAYMENTS = frozenset({"finance.void_payment"}) | _VIEW_PAYMENTS

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    ADMIN: frozenset({"users.manage_users", "users.view_user", "audit.view_auditlog"})
    | _EDIT_CUSTOMERS
    | _EDIT_PRODUCTS
    | _EDIT_BATCHES
    | _VIEW_MOVEMENTS
    | _MANAGE_MORTALITY
    | _ADJUST_STOCK
    | _PLACE_BIRDS
    | _MANAGE_QUARANTINE
    | _CONFIRM_SALES
    | _MANAGE_RETURNS
    | _MANAGE_ADJUSTMENTS
    | _MANAGE_OPENING_BALANCES
    | _SET_LOCK
    | _EDIT_ACCOUNTS
    | _RECORD_PAYMENTS
    | _RECORD_REFUNDS
    | _VOID_PAYMENTS
    | _RECORD_EXPENSES
    | _VOID_EXPENSES
    | _RECORD_TRANSFERS
    | _VOID_TRANSFERS
    | _VIEW_TRANSACTIONS,
    FARM_MANAGER: _EDIT_PRODUCTS
    | _EDIT_BATCHES
    | _VIEW_MOVEMENTS
    | _MANAGE_MORTALITY
    | _ADJUST_STOCK
    | _PLACE_BIRDS
    | _MANAGE_QUARANTINE,
    FARM_STAFF: _VIEW_PRODUCTS
    | _VIEW_BATCHES
    | _VIEW_MOVEMENTS
    | _RECORD_MORTALITY
    | _START_QUARANTINE,
    SALES_MANAGER: _EDIT_CUSTOMERS
    | _CONFIRM_SALES
    | _MANAGE_RETURNS
    | _MANAGE_ADJUSTMENTS
    | _MANAGE_OPENING_BALANCES
    | _VIEW_PRODUCTS
    | _VIEW_BATCHES
    | _RECORD_PAYMENTS
    | _RECORD_REFUNDS
    | _VIEW_ACCOUNTS,
    SALES_STAFF: _EDIT_CUSTOMERS
    | _EDIT_SALES
    | _VIEW_PRODUCTS
    | _VIEW_BATCHES
    | _RECORD_PAYMENTS
    | _VIEW_ACCOUNTS,
    ACCOUNTANT: frozenset({"crm.view_customer"})
    | _VIEW_SALES
    | _VIEW_PRODUCTS
    | _VIEW_BATCHES
    | _SET_LOCK
    | _EDIT_ACCOUNTS
    | _RECORD_REFUNDS
    | _VOID_PAYMENTS
    | _RECORD_EXPENSES
    | _VOID_EXPENSES
    | _RECORD_TRANSFERS
    | _VOID_TRANSFERS
    | _VIEW_TRANSACTIONS,
    VIEWER: frozenset({"users.view_user", "audit.view_auditlog", "crm.view_customer"})
    | _VIEW_PRODUCTS
    | _VIEW_BATCHES
    | _VIEW_MOVEMENTS
    | _VIEW_MORTALITY
    | _VIEW_QUARANTINE
    | _VIEW_SALES
    | _VIEW_LOCK
    | _VIEW_ACCOUNTS
    | _VIEW_PAYMENTS
    | _VIEW_EXPENSES
    | _VIEW_TRANSFERS
    | _VIEW_TRANSACTIONS,
}
