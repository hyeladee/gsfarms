from datetime import timedelta

from common.dates import today
from farm import selectors, services
from farm.shapes import BatchInfo, ProductInfo
from farm.tests.testing import FarmTestCase


class FactSelectorTests(FarmTestCase):
    def test_get_product(self):
        product = services.create_product("Broiler", self.manager, sku="BR-01")
        self.assertEqual(
            selectors.get_product(product.pk),
            ProductInfo(id=product.pk, name="Broiler", is_active=True),
        )
        services.update_product(product.pk, {"is_active": False}, self.manager)
        self.assertFalse(selectors.get_product(product.pk).is_active)
        self.assertIsNone(selectors.get_product(product.pk + 1000))

    def test_get_batch(self):
        product = services.create_product("Broiler", self.manager)
        start = today() - timedelta(days=2)
        batch = services.create_batch(product.pk, "B-1", 100, start, self.manager)
        self.assertEqual(
            selectors.get_batch(batch.pk),
            BatchInfo(id=batch.pk, product_id=product.pk, status="ACTIVE", start_date=start),
        )
        services.change_batch_status(batch.pk, "CANCELLED", self.manager)
        self.assertEqual(selectors.get_batch(batch.pk).status, "CANCELLED")
        self.assertIsNone(selectors.get_batch(batch.pk + 1000))

    def test_the_facts_cannot_be_changed(self):
        product = services.create_product("Broiler", self.manager)
        with self.assertRaises(Exception):
            selectors.get_product(product.pk).is_active = False
