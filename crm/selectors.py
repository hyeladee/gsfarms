"""
Reading customer data (architecture doc §1.3.2).

Read-only: no transaction, no audit entry, no permission check. This is the
door other apps use to look at customers, so they never import crm.models.
Customer list and search selectors come later.
"""

from crm.models import Customer


def customer_exists(customer_id: int) -> bool:
    return Customer.objects.filter(pk=customer_id).exists()
