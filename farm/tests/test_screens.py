"""The product and batch screens (architecture doc §1.2.2, step 26c1)."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from audit.models import AuditLog
from common.dates import today
from farm import selectors, services
from farm.models import Batch, BirdMovement, Product
from farm.tests.testing import FarmTestCase, make_user
from users import roles
from web.templatetags.screen_tags import percent


class ScreenCase(FarmTestCase):
    def setUp(self):
        super().setUp()
        self.admin = make_user("admin", roles.ADMIN)
        self.staff = make_user("farmstaff", roles.FARM_STAFF)
        self.sales = make_user("salesstaff", roles.SALES_STAFF)
        self.viewer = make_user("viewer", roles.VIEWER)
        self.accountant = make_user("accountant", roles.ACCOUNTANT)
        self.product = services.create_product("Broiler", self.manager, "BR-1")
        self.batch = services.create_batch(
            self.product.pk, "B-001", 500, today() - timedelta(days=10), self.manager
        )

    def login(self, user):
        self.client.force_login(user)


class WhoMayOpenWhatTests(ScreenCase):
    def urls(self):
        b, p = self.batch.pk, self.product.pk
        return {
            "product_list": reverse("farm:product_list"),
            "product_new": reverse("farm:product_new"),
            "product_edit": reverse("farm:product_edit", args=[p]),
            "batch_list": reverse("farm:batch_list"),
            "batch_new": reverse("farm:batch_new"),
            "batch_detail": reverse("farm:batch_detail", args=[b]),
            "batch_status": reverse("farm:batch_status", args=[b]),
            "batch_adjust": reverse("farm:batch_adjust", args=[b]),
        }

    def test_a_visitor_is_sent_to_sign_in_on_every_page(self):
        for name, url in self.urls().items():
            with self.subTest(page=name):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/users/login", response["Location"])

    def test_who_gets_which_page(self):
        looks = dict.fromkeys(["product_list", "batch_list", "batch_detail"], 200)
        none = dict.fromkeys(["product_new", "product_edit", "batch_new", "batch_status", "batch_adjust"], 403)
        everything = dict.fromkeys(self.urls(), 200)
        expected = {
            self.manager: everything,
            self.admin: everything,
            self.staff: {**looks, **none},
            self.sales: {**looks, **none},
            self.viewer: {**looks, **none},
            self.accountant: {**looks, **none},
        }
        for user, pages in expected.items():
            self.login(user)
            for name, url in self.urls().items():
                with self.subTest(user=user.username, page=name):
                    self.assertEqual(self.client.get(url).status_code, pages[name])

    def test_a_post_without_the_permission_changes_nothing(self):
        self.login(self.viewer)
        urls = self.urls()
        self.client.post(urls["product_new"], {"name": "Layer"})
        self.client.post(urls["batch_status"], {"new_status": "CANCELLED"})
        self.client.post(urls["batch_adjust"], {"signed_qty": "-5", "reason": "x"})
        self.assertEqual(Product.objects.count(), 1)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, "ACTIVE")
        self.assertEqual(selectors.live_quantity(self.batch.pk), 500)

    def test_a_missing_record_is_the_404_page(self):
        self.login(self.manager)
        for name in ("batch_detail", "batch_status", "batch_adjust"):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(f"farm:{name}", args=[9999])).status_code, 404)
        self.assertEqual(self.client.get(reverse("farm:product_edit", args=[9999])).status_code, 404)

    def test_the_menu_shows_the_farm_pages_only_to_those_who_may_open_them(self):
        self.login(self.manager)
        self.assertContains(self.client.get("/"), 'href="/farm/batches/"')
        self.login(self.make_nobody())
        self.assertNotContains(self.client.get("/"), 'href="/farm/batches/"')

    def make_nobody(self):
        return make_user("nobody")

    def test_the_buttons_show_only_to_those_who_may_use_them(self):
        self.login(self.viewer)
        for url, text in (
            (self.urls()["product_list"], "New product"),
            (self.urls()["batch_list"], "New batch"),
            (self.urls()["batch_detail"], "Change status"),
            (self.urls()["batch_detail"], "Correct stock"),
        ):
            self.assertNotContains(self.client.get(url), text)
        self.login(self.manager)
        for url, text in (
            (self.urls()["product_list"], "New product"),
            (self.urls()["batch_list"], "New batch"),
            (self.urls()["batch_detail"], "Change status"),
            (self.urls()["batch_detail"], "Correct stock"),
        ):
            self.assertContains(self.client.get(url), text)


class ProductScreenTests(ScreenCase):
    def test_create_edit_and_the_audit_trail(self):
        self.login(self.manager)
        response = self.client.post(reverse("farm:product_new"), {"name": "Layer", "sku": "LY-1"})
        self.assertRedirects(response, reverse("farm:product_list"))
        layer = Product.objects.get(name="Layer")
        self.assertEqual(layer.sku, "LY-1")
        self.assertTrue(AuditLog.objects.filter(action="CREATE", entity_id=layer.pk, entity_type__icontains="product").exists())
        response = self.client.post(
            reverse("farm:product_edit", args=[layer.pk]), {"name": "Layer hen", "sku": "", "is_active": ""}
        )
        self.assertRedirects(response, reverse("farm:product_list"))
        layer.refresh_from_db()
        self.assertEqual((layer.name, layer.sku, layer.is_active), ("Layer hen", None, False))

    def test_the_edit_form_starts_with_what_is_saved(self):
        self.login(self.manager)
        response = self.client.get(reverse("farm:product_edit", args=[self.product.pk]))
        self.assertContains(response, 'value="Broiler"')
        self.assertContains(response, 'value="BR-1"')
        self.assertContains(response, "checked")

    def test_a_refusal_is_shown_under_the_field(self):
        self.login(self.manager)
        response = self.client.post(reverse("farm:product_new"), {"name": "Layer", "sku": "bad sku"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Product.objects.count(), 1)
        self.assertContains(response, "errorlist")
        self.assertContains(response, "letters, digits, hyphen")

    def test_saving_with_nothing_changed_is_refused_in_words(self):
        self.login(self.manager)
        response = self.client.post(
            reverse("farm:product_edit", args=[self.product.pk]),
            {"name": "Broiler", "sku": "BR-1", "is_active": "on"},
        )
        self.assertContains(response, "Nothing was changed")

    def test_the_list_shows_products_in_use_and_filters(self):
        services.update_product(
            services.create_product("Old stock", self.manager).pk, {"is_active": False}, self.manager
        )
        self.login(self.viewer)
        url = reverse("farm:product_list")
        shown = self.client.get(url)
        self.assertContains(shown, "Broiler")
        self.assertNotContains(shown, "Old stock")
        self.assertContains(self.client.get(url, {"show": "inactive"}), "Old stock")
        both = self.client.get(url, {"show": "all"})
        self.assertContains(both, "Broiler")
        self.assertContains(both, "Old stock")
        self.assertNotContains(self.client.get(url, {"q": "zzz"}), "Broiler")
        self.assertContains(self.client.get(url, {"q": "br-1"}), "Broiler")
        self.assertEqual(self.client.get(url, {"show": "nonsense"}).status_code, 200)


class BatchScreenTests(ScreenCase):
    def post_new(self, **changes):
        data = {
            "product": self.product.pk,
            "code": "B-002",
            "initial_qty": "300",
            "start_date": today().isoformat(),
            "status": "ACTIVE",
            "notes": "",
        }
        data.update(changes)
        return self.client.post(reverse("farm:batch_new"), data)

    def test_create_goes_to_the_new_batch_page(self):
        self.login(self.manager)
        response = self.post_new(notes="from the north farm")
        batch = Batch.objects.get(code="B-002")
        self.assertRedirects(response, reverse("farm:batch_detail", args=[batch.pk]))
        self.assertEqual(selectors.live_quantity(batch.pk), 300)
        self.assertEqual(batch.notes, "from the north farm")

    def test_the_form_offers_only_active_products_and_today(self):
        services.update_product(
            services.create_product("Retired", self.manager).pk, {"is_active": False}, self.manager
        )
        self.login(self.manager)
        response = self.client.get(reverse("farm:batch_new"))
        self.assertContains(response, "Broiler")
        self.assertNotContains(response, "Retired")
        self.assertContains(response, f'value="{today().isoformat()}"')

    def test_a_planned_batch_may_start_later_and_an_active_one_may_not(self):
        self.login(self.manager)
        later = (today() + timedelta(days=10)).isoformat()
        self.assertEqual(self.post_new(code="B-LATE", start_date=later, status="ACTIVE").status_code, 200)
        self.assertFalse(Batch.objects.filter(code="B-LATE").exists())
        # Birds cannot be placed before the batch starts, so none are sent.
        self.assertEqual(self.post_new(code="B-LATE", start_date=later, status="PLANNED").status_code, 200)
        self.assertEqual(
            self.post_new(code="B-LATE", start_date=later, status="PLANNED", initial_qty="").status_code, 302
        )
        self.assertEqual(Batch.objects.get(code="B-LATE").status, "PLANNED")

    def test_wrong_shapes_are_stopped_by_the_form(self):
        self.login(self.manager)
        for field, value in (("initial_qty", "0"), ("initial_qty", "1000001"), ("start_date", ""), ("start_date", "x"), ("product", "")):
            with self.subTest(field=field, value=value):
                self.assertEqual(self.post_new(code="B-BAD", **{field: value}).status_code, 200)
        self.assertFalse(Batch.objects.filter(code="B-BAD").exists())

    def test_a_repeated_code_is_refused_under_the_code(self):
        self.login(self.manager)
        response = self.post_new(code="B-001")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already used")
        self.assertEqual(Batch.objects.filter(code="B-001").count(), 1)

    def test_change_status_and_a_refused_change_is_shown(self):
        self.login(self.manager)
        url = reverse("farm:batch_status", args=[self.batch.pk])
        self.assertNotContains(self.client.get(url), 'value="ACTIVE"')
        refused = self.client.post(url, {"new_status": "COMPLETED"})
        self.assertEqual(refused.status_code, 200)
        self.assertContains(refused, "no birds are left")
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, "ACTIVE")
        done = self.client.post(url, {"new_status": "CANCELLED"})
        self.assertRedirects(done, reverse("farm:batch_detail", args=[self.batch.pk]))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, "CANCELLED")

    def test_a_stock_correction_posts_once_even_if_sent_twice(self):
        self.login(self.manager)
        url = reverse("farm:batch_adjust", args=[self.batch.pk])
        page = self.client.get(url)
        self.assertContains(page, 'name="request_key"')
        key = page.context["form"]["request_key"].value()
        data = {"signed_qty": "-20", "reason": "recount", "date": "", "request_key": str(key)}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.client.post(url, data)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 480)
        self.assertEqual(BirdMovement.objects.filter(batch=self.batch, type="ADJUSTMENT").count(), 1)

    def test_a_correction_of_zero_or_without_a_reason_is_refused(self):
        self.login(self.manager)
        url = reverse("farm:batch_adjust", args=[self.batch.pk])
        for data in ({"signed_qty": "0", "reason": "x"}, {"signed_qty": "5", "reason": ""}):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 500)

    def test_removing_more_birds_than_there_are_is_refused_in_words(self):
        self.login(self.manager)
        response = self.client.post(
            reverse("farm:batch_adjust", args=[self.batch.pk]), {"signed_qty": "-501", "reason": "typo"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(selectors.live_quantity(self.batch.pk), 500)

    def test_the_list_shows_figures_filters_and_orders_newest_first(self):
        older = services.create_batch(
            self.product.pk, "B-OLD", 100, today() - timedelta(days=30), self.manager
        )
        services.change_batch_status(older.pk, "CANCELLED", self.manager)
        self.login(self.viewer)
        url = reverse("farm:batch_list")
        body = self.client.get(url).content.decode()
        self.assertLess(body.index("B-001"), body.index("B-OLD"))
        self.assertContains(self.client.get(url), "500 to sell")
        only = self.client.get(url, {"status": "CANCELLED"})
        self.assertContains(only, "B-OLD")
        self.assertNotContains(only, "B-001")
        self.assertContains(self.client.get(url, {"q": "broil"}), "B-001")
        self.assertEqual(self.client.get(url, {"status": "NONSENSE"}).status_code, 200)
        self.assertContains(self.client.get(url, {"q": "zzz"}), "No batch found")

    def test_the_batch_page_shows_the_figures_and_the_three_lists(self):
        services.record_mortality(self.batch.pk, 10, None, self.manager, cause="heat stress", cause_category="HEAT")
        incident = services.quarantine_stock(self.batch.pk, 20, "coughing", self.manager)
        services.release_quarantine(incident.pk, 5, self.manager)
        self.login(self.viewer)
        response = self.client.get(reverse("farm:batch_detail", args=[self.batch.pk]))
        self.assertContains(response, "Batch B-001")
        self.assertContains(response, "490")  # alive
        self.assertContains(response, "475")  # ready to sell: 490 alive - 15 in quarantine
        self.assertContains(response, "2.00%")
        self.assertContains(response, "heat stress")
        self.assertContains(response, "coughing")
        self.assertContains(response, "15 still in quarantine · 5 released · 0 died")

    def test_each_part_of_the_page_needs_its_own_permission(self):
        services.record_mortality(self.batch.pk, 4, None, self.manager, cause="secretcause")
        url = reverse("farm:batch_detail", args=[self.batch.pk])
        self.login(self.sales)  # may see batches, nothing underneath
        body = self.client.get(url)
        for part in ("Bird movements", "Quarantine", "Deaths", "secretcause"):
            self.assertNotContains(body, part)
        self.login(self.viewer)
        body = self.client.get(url)
        for part in ("Bird movements", "Quarantine", "Deaths"):
            self.assertContains(body, part)

    def test_typed_markup_is_shown_as_text(self):
        services.record_mortality(self.batch.pk, 1, None, self.manager, cause="<b>bold</b>")
        self.login(self.manager)
        response = self.client.get(reverse("farm:batch_detail", args=[self.batch.pk]))
        self.assertContains(response, "&lt;b&gt;bold&lt;/b&gt;")
        self.assertNotContains(response, "<b>bold</b>")

    def test_a_voided_death_is_shown_struck_out_with_its_reason(self):
        record = services.record_mortality(self.batch.pk, 3, None, self.manager)
        services.void_mortality(record.pk, "typed twice", self.manager)
        self.login(self.manager)
        response = self.client.get(reverse("farm:batch_detail", args=[self.batch.pk]))
        self.assertContains(response, "voided: typed twice")
        self.assertContains(response, "line-through")

    def test_a_long_ledger_is_paged_by_its_own_link(self):
        for _ in range(55):
            services.adjust_stock(self.batch.pk, 1, "top up", self.manager)
        self.login(self.manager)
        url = reverse("farm:batch_detail", args=[self.batch.pk])
        self.assertContains(self.client.get(url), "?movements=2")
        second = self.client.get(url, {"movements": "2"})
        self.assertContains(second, "?movements=1")
        self.assertContains(second, "Birds placed")

    def test_the_page_uses_a_fixed_number_of_queries(self):
        self.login(self.manager)
        url = reverse("farm:batch_detail", args=[self.batch.pk])
        services.record_mortality(self.batch.pk, 1, None, self.manager)
        services.quarantine_stock(self.batch.pk, 1, "sick one", self.manager)
        self.client.get(url)
        with CaptureQueriesContext(connection) as few:
            self.client.get(url)
        for _ in range(8):
            services.record_mortality(self.batch.pk, 1, None, self.manager)
            services.quarantine_stock(self.batch.pk, 1, "sick one", self.manager)
        with CaptureQueriesContext(connection) as many:
            self.client.get(url)
        self.assertEqual(len(many), len(few))


class SelectorTests(ScreenCase):
    def test_product_detail_and_batch_detail_raise_not_found(self):
        from common.errors import NotFound

        with self.assertRaises(NotFound):
            selectors.product_detail(9999)
        with self.assertRaises(NotFound):
            selectors.batch_detail(9999)
        with self.assertRaises(NotFound):
            selectors.get_quarantine_incident(9999)

    def test_a_quarantine_event_that_is_not_a_start_is_not_an_incident(self):
        from farm.models import QuarantineEvent

        incident = services.quarantine_stock(self.batch.pk, 10, "sick one", self.manager)
        release = services.release_quarantine(incident.pk, 4, self.manager)
        self.assertEqual(selectors.get_quarantine_incident(incident.pk).remaining, 6)
        self.assertEqual(QuarantineEvent.objects.get(pk=release.pk).type, "RELEASE")
        from common.errors import NotFound

        with self.assertRaises(NotFound):
            selectors.get_quarantine_incident(release.pk)

    def test_incidents_agree_with_the_remaining_figure(self):
        a = services.quarantine_stock(self.batch.pk, 30, "sick lot", self.manager)
        services.release_quarantine(a.pk, 10, self.manager)
        services.record_mortality(self.batch.pk, 5, None, self.manager, from_quarantine_id=a.pk)
        rows = selectors.quarantine_incidents(self.batch.pk).items
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row.quantity, row.released, row.died, row.voided), (30, 10, 5, 0))
        self.assertEqual(row.remaining, selectors.quarantine_remaining(a.pk))
        self.assertEqual(selectors.get_quarantine_incident(a.pk), row)

    def test_movements_and_mortality_are_newest_first_and_limited_to_the_batch(self):
        other = services.create_batch(self.product.pk, "B-OTHER", 50, today(), self.manager)
        services.adjust_stock(self.batch.pk, 5, "first", self.manager, date=today() - timedelta(days=2))
        services.adjust_stock(self.batch.pk, 7, "second", self.manager)
        services.adjust_stock(other.pk, 9, "not mine", self.manager)
        notes = [m.notes for m in selectors.batch_movements(self.batch.pk).items]
        self.assertEqual(notes[:2], ["second", "first"])
        self.assertNotIn("not mine", notes)
        services.record_mortality(other.pk, 2, None, self.manager)
        self.assertEqual(selectors.batch_mortality(self.batch.pk).total, 0)

    def test_batch_list_filters(self):
        other_product = services.create_product("Layer", self.manager)
        services.create_batch(other_product.pk, "L-1", 10, today(), self.manager)
        names = lambda page: {r.code for r in page.items}  # noqa: E731
        self.assertEqual(names(selectors.batch_list(product_id=self.product.pk)), {"B-001"})
        self.assertEqual(names(selectors.batch_list("layer")), {"L-1"})
        self.assertEqual(names(selectors.batch_list(status="PLANNED")), set())
        self.assertEqual(names(selectors.batch_list()), {"B-001", "L-1"})

    def test_product_list_and_choices(self):
        services.update_product(
            services.create_product("alpha", self.manager).pk, {"is_active": False}, self.manager
        )
        everything = [r.name for r in selectors.product_list().items]
        self.assertEqual(everything, ["alpha", "Broiler"])  # by name, ignoring capitals
        self.assertEqual([r.name for r in selectors.product_list(active=True).items], ["Broiler"])
        self.assertEqual([c.name for c in selectors.product_choices()], ["Broiler"])
        self.assertEqual([r.name for r in selectors.product_list("BR-1").items], ["Broiler"])

    def test_lists_are_paged(self):
        for n in range(55):
            services.create_product(f"P{n:02d}", self.manager)
        first = selectors.product_list("P")
        self.assertEqual((first.total, len(first.items), first.pages), (55, 50, 2))
        self.assertEqual(len(selectors.product_list("P", page=2).items), 5)


class PercentFilterTests(FarmTestCase):
    def test_a_fraction_becomes_a_percent(self):
        from decimal import Decimal

        self.assertEqual(percent(Decimal("0.0125")), "1.25%")
        self.assertEqual(percent(Decimal("0")), "0.00%")
        self.assertEqual(percent("abc"), "abc")
