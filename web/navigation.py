"""
The menu (architecture doc §1.2). One list, one place.

Each app adds its own entries here as its screens are built. An entry shows
only when the signed-in user holds its permission AND its page exists (its URL
name can be reversed), so a menu item never leads to a missing page.
"""

from dataclasses import dataclass

from django.urls import NoReverseMatch, reverse


@dataclass(frozen=True)
class NavItem:
    label: str
    url_name: str
    permission: str


NAV: list[NavItem] = [
    NavItem("Customers", "crm:customer_list", "crm.view_customer"),
    NavItem("Sales", "sales:sale_list", "sales.view_sale"),
    NavItem("Batches", "farm:batch_list", "farm.view_batch"),
    NavItem("Products", "farm:product_list", "farm.view_product"),
    NavItem("Accounts", "finance:account_list", "finance.view_financialaccount"),
    NavItem("Expenses", "finance:expense_list", "finance.view_expense"),
    NavItem("Users", "users:user_list", "users.view_user"),
    NavItem("Audit log", "audit:log", "audit.view_auditlog"),
]


def menu_for(user, items=None) -> list[dict]:
    """The items this user may open, as {label, url}."""
    menu = []
    for item in NAV if items is None else items:
        if not user.has_perm(item.permission):
            continue
        try:
            url = reverse(item.url_name)
        except NoReverseMatch:
            continue
        menu.append({"label": item.label, "url": url})
    return menu
